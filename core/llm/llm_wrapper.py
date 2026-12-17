from core.log_config import app_logger
from core.llm.online_translation import translate_online, HardApiError
from core.llm.offline_translation import translate_offline
from core.engine.placeholder_mask import mask as _mask, unmask as _unmask
import json
import re
import time

# Transport-layer retry budget per LLM call (transient network / 5xx / 429).
# Semantic failures are NOT retried here — the caller re-queues failed items.
_TRANSPORT_MAX_ATTEMPTS = 3


def _strip_json_fence(s):
    """Return the JSON body of a ```json ...``` block (or the string itself)."""
    s = (s or "").strip().lstrip("﻿")
    s = re.sub(r'^```json\s*\n?|\n?```$', '', s, flags=re.MULTILINE).strip()
    return s


def _cache_enabled():
    try:
        from core import backend
        return bool(backend.get_config("translation_cache", False))
    except Exception:  # noqa: BLE001
        return False


def _seg_items(segment):
    """Parse a ```json {count: text}``` segment string (or dict) into a dict, or
    None if it isn't that shape."""
    if isinstance(segment, dict):
        return {k: v for k, v in segment.items() if isinstance(v, str)}
    if not isinstance(segment, str):
        return None
    try:
        data = json.loads(_strip_json_fence(segment))
    except (json.JSONDecodeError, ValueError, TypeError):
        return None
    return {k: v for k, v in data.items() if isinstance(v, str)} if isinstance(data, dict) else None


def _cache_sig(model, system_prompt, user_prompt, previous_prompt, glossary_terms,
               options, previous_text="", context_map=None):
    """params_sig over EVERYTHING that determines this segment's output: model,
    the (language/style-encoding) prompts, matched glossary, sampling mode/temp,
    masking flag, AND the actual context fed into the prompt — the preceding-text
    context and the per-id type map. Without the context, the same source seen in
    two different contexts would wrongly share one cached translation."""
    from core.engine import translation_cache as tc
    import hashlib
    ctx = (str(previous_text or "")
           + "\x00" + (json.dumps(context_map, sort_keys=True, ensure_ascii=False)
                       if context_map else ""))
    prompt_h = hashlib.sha1(
        ("".join(str(p) for p in (system_prompt, user_prompt, previous_prompt)) + "\x00" + ctx)
        .encode("utf-8")).hexdigest()[:12]
    mode = ""
    temp = None
    top_p = None
    if options:
        params = options.get("params") or {}
        mode = options.get("mode", "") or ""
        temp = params.get("temperature")
        top_p = params.get("top_p")
    try:
        from core.engine.placeholder_mask import _mask_enabled
        mask = _mask_enabled()
    except Exception:  # noqa: BLE001
        mask = True
    # Fold top_p into the prompt_version hash too (params_sig has no top_p slot),
    # so a sampling change can't reuse a stale translation. ALSO fold the actual
    # interface config (base_url / real api model / thinking_type) so editing a
    # same-NAMED interface to point at a different backend doesn't reuse the old
    # cache (the model NAME alone is not enough — it's user-editable).
    iface_h = ""
    try:
        from core import backend
        cfg = backend.read_api_config(model) or {}
        iface_h = hashlib.sha1(
            json.dumps({k: cfg.get(k) for k in ("base_url", "model", "thinking_type")},
                       sort_keys=True).encode("utf-8")).hexdigest()[:10]
    except Exception:  # noqa: BLE001
        iface_h = ""
    pv = f"{prompt_h}|tp={top_p}|if={iface_h}"
    return tc.params_sig(model, "", "", mode=mode, temperature=temp,
                         glossary_hash=tc.glossary_hash(glossary_terms),
                         mask=mask, prompt_version=pv)


def cache_store_validated(segment, translated_results, model, system_prompt,
                          user_prompt, previous_prompt, glossary_terms, options,
                          previous_text="", context_map=None):
    """Write VALIDATED (source -> translation) pairs to the TM. Called by the
    translator only after process_translation_results has accepted the items, so
    only clean translations enter the cache. ``translated_results`` is the
    {count: translated} validated dict; sources come from ``segment``. No-op when
    the cache is disabled. Never raises."""
    if not _cache_enabled() or not translated_results:
        return
    try:
        items = _seg_items(segment) or {}
        pairs = [(items[k], translated_results[k]) for k in translated_results if k in items]
        if not pairs:
            return
        from core.engine import translation_cache as tc
        sig = _cache_sig(model, system_prompt, user_prompt, previous_prompt,
                         glossary_terms, options, previous_text, context_map)
        tc.put_many(pairs, sig)
    except Exception as e:  # noqa: BLE001 — cache must never break a translation
        app_logger.warning(f"TM store skipped: {e}")


# A model can return every id of a batch with the texts moved up by one (it
# merged or skipped an item). Nothing in the texts gives that away when they are
# short labels: on a sheet of field names ("Material", "Net weight", ...) the
# content checks (_batch_misaligned) caught 2 of 1600 simulated slips, and the
# rest went into the wrong cells with nothing reported missing (issue #80). So
# every few items a code to be copied as it is goes along: after a slip it
# comes back under another id.
_CHECK_EVERY = 10


def _add_checks(segment):
    """(segment with check items, [(ids since the last check, check id, code)]);
    the segment itself and [] when it is no {id: text} batch of 3 items or more."""
    import zlib
    items = _seg_items(segment)
    if not items or len(items) < 3:
        return segment, []
    out, checks, ids = {}, [], []
    for n, (k, v) in enumerate(items.items(), 1):
        out[k] = v
        ids.append(k)
        if n % _CHECK_EVERY == 0 or n == len(items):
            # from the content: the same batch makes the same prompt (provider cache)
            code = f"{zlib.crc32(f'{n}|{k}|{v}'.encode('utf-8')):08X}"
            check_id = f"chk{len(checks) + 1}"
            out[check_id] = code
            checks.append((ids, check_id, code))
            ids = []
    return f"```json\n{json.dumps(out, ensure_ascii=False, indent=4)}\n```", checks


def _drop_unaligned(reply, checks):
    """Take the check items out of a reply, and with them every stretch whose
    checks did not come back in place: those ids are missing then, and the
    caller translates them again in a smaller batch. A stretch counts when the
    check before it and the one after it are right and none of its ids is
    missing or empty (its neighbours may hold that text). A model that copied no
    code at all proves nothing: its reply is judged by its content, as before."""
    if not checks or not isinstance(reply, str):
        return reply
    from core.engine.translation_checker import _loads_lenient
    data = _loads_lenient(reply)
    if data is None:
        return reply
    code_of = lambda v: re.sub(r"[^0-9A-Z]", "", v.upper()) if isinstance(v, str) else ""
    everything = "\n".join(code_of(v) for v in data.values())
    codes = [code for _ids, _cid, code in checks]
    got = {cid: code_of(data.pop(cid, None)) for _ids, cid, _code in checks}
    if not any(c in everything for c in codes):
        return json.dumps(data, ensure_ascii=False)
    dropped, before_ok = 0, True
    for ids, cid, code in checks:
        ok = got[cid] == code
        texts = [data.get(k) for k in ids]
        if not (before_ok and ok and all(isinstance(t, str) and t.strip() for t in texts)) \
                or any(c in code_of(t) for t in texts for c in codes):
            dropped += len(ids)
            for k in ids:
                data.pop(k, None)
        before_ok = ok
    if dropped:
        app_logger.warning(f"Batch out of step with its ids: {dropped} of "
                           f"{sum(len(ids) for ids, _c, _d in checks)} items will be translated again")
    return json.dumps(data, ensure_ascii=False)


def _mask_segment(segment):
    """Mask machine tokens in each value of a {count: text} segment.

    Returns (masked_segment_str, mapping) where mapping is {count: {idx: tok}}.
    The segment normally arrives as a ```json {...}``` block string; when it is
    not parseable as that, masking is skipped (mapping empty) and the original
    is sent through unchanged."""
    if not isinstance(segment, str):
        return segment, {}
    try:
        data = json.loads(_strip_json_fence(segment))
    except (json.JSONDecodeError, ValueError, TypeError):
        return segment, {}
    if not isinstance(data, dict):
        return segment, {}

    mapping = {}
    changed = False
    masked = {}
    for key, value in data.items():
        if isinstance(value, str):
            masked_value, m = _mask(value)
            masked[key] = masked_value
            if m:
                mapping[key] = m
                changed = True
        else:
            masked[key] = value
    if not changed:
        return segment, {}
    masked_str = f"```json\n{json.dumps(masked, ensure_ascii=False, indent=4)}\n```"
    return masked_str, mapping


def _unmask_reply(reply, mapping):
    """Restore masked tokens in the model's reply using the per-key mapping.

    Best-effort: if the reply is not parseable JSON, restore sentinels found in
    the raw string against the union of all per-key maps (robust to dropped /
    duplicated sentinels). Returns the unmasked reply string."""
    if not mapping or not isinstance(reply, str):
        return reply
    try:
        data = json.loads(_strip_json_fence(reply))
    except (json.JSONDecodeError, ValueError, TypeError):
        data = None

    if isinstance(data, dict):
        for key, value in list(data.items()):
            if isinstance(value, str) and key in mapping:
                data[key] = _unmask(value, mapping[key])
        return json.dumps(data, ensure_ascii=False)

    # Fallback: unmask against the merged map (last index wins on collision,
    # which is fine since indices are per-key and identical tokens restore same).
    merged = {}
    for m in mapping.values():
        merged.update(m)
    return _unmask(reply, merged)


def translate_text(segments, previous_text, model, use_online, api_key, system_prompt, user_prompt, previous_prompt, glossary_prompt, glossary_terms=None, check_stop_callback=None, context_map=None, options=None):
    """
    Translate text segments with optional glossary support

    Returns:
        tuple: (translation_result, success_status, token_usage)
            - token_usage: dict with 'prompt_tokens', 'completion_tokens', 'total_tokens' or None
    """
    # TRANSPORT-LAYER retry only: a few bounded attempts for transient network /
    # 5xx / 429 failures (translate_online already does AIMD + cooldown per call).
    # Semantic failures (bad JSON / missing lines / failed checks) are NOT retried
    # here — the caller validates the result and re-queues failed items (so we
    # never re-bill a whole batch for one bad line). HardApiError (401/402/422)
    # aborts immediately. The old 1-hour in-call loop is gone.
    import random
    max_attempts = _TRANSPORT_MAX_ATTEMPTS

    # Persistent TM/cache (opt-in): if EVERY item in this segment is already
    # cached for the same params signature, return the assembled translation
    # without an LLM call (zero tokens). Mixed segments fall through and are
    # cached after a successful translation (whole-item reuse; v1 is all-or-none
    # per segment to stay correct without partial-merge fragility).
    _cache_items = None
    _cache_sig_val = None
    if _cache_enabled():
        _cache_items = _seg_items(segments)
        if _cache_items:
            try:
                from core.engine import translation_cache as tc
                _cache_sig_val = _cache_sig(model, system_prompt, user_prompt,
                                            previous_prompt, glossary_terms, options,
                                            previous_text, context_map)
                hits = tc.get_many(_cache_items.values(), _cache_sig_val)
                if hits and all(v in hits for v in _cache_items.values()):
                    merged = {k: hits[v] for k, v in _cache_items.items()}
                    app_logger.info(f"TM: whole-segment cache hit ({len(merged)} items)")
                    return (f"```json\n{json.dumps(merged, ensure_ascii=False, indent=4)}\n```",
                            True, None)
            except Exception as e:  # noqa: BLE001 — cache must never break a translation
                app_logger.warning(f"TM lookup skipped: {e}")

    # PRE-LLM placeholder masking: protect machine tokens (printf specifiers,
    # ${vars}, single-brace ICU placeholders) from being translated/altered.
    segments, _checks = _add_checks(segments)
    segments, _ph_mapping = _mask_segment(segments)

    # Build the prompt ONCE (identical across transport retries -> also helps the
    # provider's prefix cache hit).
    if isinstance(segments, dict):
        try:
            text_to_translate = json.dumps(segments, ensure_ascii=False)
        except Exception as e:  # noqa: BLE001
            app_logger.error(f"Error converting dict to string: {e}")
            text_to_translate = str(segments)
    elif isinstance(segments, list):
        text_to_translate = "\n".join(segments)
    else:
        text_to_translate = segments

    glossary_text = ""
    glossary_prompt_str = str(glossary_prompt) if glossary_prompt else ""
    if glossary_terms:
        glossary_lines = [f"{src} -> {dst}" for src, dst in glossary_terms]
        glossary_text = glossary_prompt_str + "\n".join(glossary_lines) + "\n\n"
        from core.llm.online_translation import debug_llm_io
        if debug_llm_io():
            app_logger.info("Glossary used: " +
                            " || ".join(f"{src} ==> {dst}" for src, dst in glossary_terms))
        else:
            app_logger.info(f"Glossary: {len(glossary_terms)} term(s) applied")

    previous_prompt_str = str(previous_prompt) if previous_prompt else ""
    previous_text_str = str(previous_text) if previous_text else ""
    user_prompt_str = str(user_prompt) if user_prompt else ""
    text_to_translate_str = str(text_to_translate) if text_to_translate else ""

    # Optional per-id type context (advisory only; opt-in).
    context_block = ""
    if context_map:
        try:
            if options is not None:
                with_ctx = bool(options.get("with_context"))
            else:
                from core import backend
                with_ctx = bool(backend.get_config("translate_with_context", False))
            if with_ctx:
                context_block = ("The following maps each id to its content type, "
                                 "for disambiguation only — do NOT translate it or "
                                 "include it in the output:\n"
                                 + json.dumps(context_map, ensure_ascii=False) + "\n")
        except Exception:  # noqa: BLE001
            context_block = ""

    full_user_prompt = f"{context_block}{previous_prompt_str}\n###{previous_text_str}###\n{user_prompt_str}###\n{text_to_translate_str}###\n{glossary_text}"
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": full_user_prompt},
    ]

    last_result = None
    for attempt in range(1, max_attempts + 1):
        if check_stop_callback:
            check_stop_callback()
        try:
            if not use_online:
                translation_result, api_success, token_usage = translate_offline(messages, model)
            else:
                translation_result, api_success, token_usage = translate_online(
                    api_key, messages, model,
                    mode_params=(options.get("params") if options else None),
                    json_mode=True)   # batch path outputs a JSON object

            if api_success:
                if attempt > 1:
                    app_logger.info(f"Translation succeeded on transport attempt {attempt}")
                if _ph_mapping:
                    translation_result = _unmask_reply(translation_result, _ph_mapping)
                translation_result = _drop_unaligned(translation_result, _checks)
                # NOTE: the TM is written by the CALLER *after* validation
                # (cache_store_validated), never here — an unvalidated reply (wrong
                # language / repetition / dropped placeholder) must not pollute it.
                return translation_result, True, token_usage

            last_result = translation_result
            # A non-retryable request error (400/404/422/413): retrying the same
            # input can't help — stop transport retries and defer to the caller
            # (which shrinks the batch / falls back).
            if token_usage and token_usage.get("noretry"):
                app_logger.warning("Non-retryable request error; not retrying transport.")
                return last_result, False, None
            app_logger.warning(f"API call failed (attempt {attempt}/{max_attempts}): {translation_result}")
        except HardApiError:
            raise   # 401/402/422 — retrying can't help, abort the task
        except Exception as e:  # noqa: BLE001
            last_result = f"Error: {e}"
            app_logger.error(f"Translation exception (attempt {attempt}/{max_attempts}): {e}")

        if attempt < max_attempts:   # bounded backoff + jitter, then give up to the caller
            wait_time = min(2 ** (attempt - 1), 10) + random.uniform(0, 0.5)
            interruptible_sleep(wait_time, check_stop_callback)

    app_logger.warning(f"Transport retries exhausted ({max_attempts}); deferring to caller's retry queue.")
    return last_result, False, None

def interruptible_sleep(duration, check_stop_callback=None):
    """Sleep that can be interrupted by checking stop callback"""
    interval = 0.1  # Check every 100ms
    elapsed = 0

    while elapsed < duration:
        if check_stop_callback:
            check_stop_callback()  # This will raise exception if stop is requested

        sleep_time = min(interval, duration - elapsed)
        time.sleep(sleep_time)
        elapsed += sleep_time


def _plain_translation(result):
    """Return clean translated text from a model reply.

    The translate_online/offline backends wrap output as JSON
    ({"translated_text": "..."} or {"1": "..."}); the real-time voice UI wants
    just the text, with no braces / key names. Falls back to the raw string."""
    s = (result or "").strip()
    if s.startswith("```"):  # strip code fences if any
        import re
        s = re.sub(r"^```[a-zA-Z]*\n?|\n?```$", "", s).strip()
    try:
        data = json.loads(s)
    except (json.JSONDecodeError, TypeError):
        return s
    if isinstance(data, dict) and data:
        for key in ("translated_text", "translation", "text", "1"):
            if isinstance(data.get(key), str):
                return data[key].strip()
        for v in data.values():  # any first string value
            if isinstance(v, str):
                return v.strip()
    return s


# Real-time voice: the source is live ASR output, not written text.
def _speech_system(dst_lang, vocabulary=""):
    """System prompt for LIVE captions: an interpreter, not a document translator.

    Measured on two real 60-min Japanese/English meetings (650 lines each, same
    recognition text, DeepSeek flash):
    - "Translate from en to zh" turned English lines into JAPANESE when the
      context was Japanese, and a Chinese line into English: 14 and 21 lines not
      in the target language -> 7 and 5 with this prompt. So the source language
      is not named at all; the target is, twice.
    - Fillers and stutters were translated literally ("so so so ah so yeah ah so"
      -> 所以所以所以啊，所以是的啊); a blind judge rated readability 3.5 -> 4.3 /10.
    - `vocabulary` (names and terms of the live glossary, backend.live_terms): the
      recognizer writes names as sound-alikes (ノベル for Novex, 回答 for Kaito);
      with the list 72% of the reference's 74 mentions came out right, 20% without.
      The "clearly the same word" wording matters: a looser one stuffed the listed
      words into garbled lines."""
    from core.load_prompt import _lang_name
    name = f"{_lang_name(dst_lang)} ({dst_lang})"
    prompt = (
        f"You are a simultaneous interpreter in a live meeting. Render what the speaker says into {name}.\n"
        "The input is automatic speech recognition of live speech: words may be mis-recognized, "
        "punctuation is unreliable, there are stutters, and it may stop mid-sentence.\n"
        f"1. Output only the {name} rendering: no explanations, no notes, no quotation marks around it.\n"
        f"2. Always answer in {name}, whatever language the input or the context is in. Speakers switch "
        "languages (for example Japanese and English), even inside one line: render all of it. "
        f"A part that is already in {name} stays as it is.\n"
        "3. Say what the speaker means, the way a good interpreter does: leave out fillers, stutters, "
        "repeated words and false starts; quietly correct obvious mis-recognitions (sound-alike words, "
        "mangled terms or names) from the context. Never add information that was not said. If the line "
        "is an unfinished sentence, render just that part. If it is nothing but a filler or an "
        "acknowledgement, give its shortest natural equivalent.\n"
        "4. Keep product names, acronyms and English technical terms as written, and keep every person, "
        "company and product name written the same way each time (follow the context). Do not leave "
        "words in another script untranslated: a name you cannot translate is written in Latin letters.")
    vocabulary = " ".join(str(vocabulary or "").split())
    if vocabulary:
        prompt += (
            f"\nNames and terms of this meeting, correctly spelled: {vocabulary}. The speech recognizer "
            "may have written one of them as a sound-alike (a katakana or misspelled form of the same "
            "word). Use the listed spelling only where the text clearly contains that same word; a word "
            "that is merely odd or garbled is not one of them — render it as it stands. Never add a "
            "listed word that was not said.")
    return prompt


# Live captions: what a second speech recognizer heard in the same stretch of
# speech. The two make different mistakes (accented Japanese that one writes as
# 「ヤクワリ…セクニのオウか」 the other gets as 「役割…責任を負うか」), and the
# translator can tell which reading fits. Blind-rated against proofread subtitles
# of three meetings: fidelity +0.2 to +0.3 (0-10), better in 16 two-minute
# windows and worse in 1 — whichever recognizer was the main one.
_ALT_NOTE = (" <alt> holds the same stretch of speech as heard by another speech recognizer (it may"
             " cover a little more or less than <translate>, and it makes mistakes of its own). Where"
             " the two disagree on a word, go by the reading that makes sense in this meeting; never"
             " translate <alt> itself or add what only it contains beyond the line.")


def _simple_messages(text, src_lang, dst_lang, context="", speech=False, vocabulary="", alt=""):
    """Chat messages for a one-line translation. Context goes in its own
    <context> tag next to the <translate> tag: in the system prompt, models
    (DeepSeek in real sessions) often translated the CONTEXT instead of the
    line — 3 of 4 live-caption lines came out as the previous sentences.
    alt (speech only): see _ALT_NOTE."""
    ctx = str(context or "").strip()
    alt = " ".join(str(alt or "").split()) if speech else ""
    if alt == " ".join(str(text or "").split()):
        alt = ""                       # the same words twice tell the model nothing
    # The second recognizer is the preview model (SenseVoice), which knows these
    # languages only: of German or Thai speech its text is noise, not an opinion.
    if (src_lang or "auto") != "auto" and src_lang.split("-")[0] not in ("zh", "en", "ja", "ko", "yue"):
        alt = ""
    if speech:
        system_prompt = _speech_system(dst_lang, vocabulary)
    else:
        # Never "from auto": DeepSeek read "from auto to zh" as a free choice and
        # turned Japanese into ENGLISH. Unknown source -> only the target.
        if src_lang and src_lang != "auto":
            direction = f"from {src_lang} to {dst_lang}"
        else:
            from core.load_prompt import _lang_name
            direction = f"into {_lang_name(dst_lang)} ({dst_lang}), whatever language it is in"
        system_prompt = (f"You are a professional translator. Translate the following text "
                         f"{direction}. Output only the translation, nothing else.")
    if not ctx and not alt:
        return [{"role": "system", "content": system_prompt},
                {"role": "user", "content": text}]
    user = f"<translate>{text}</translate>"
    if alt:
        user = f"<alt>{alt}</alt>\n{user}"
    if ctx:
        system_prompt += (" The text to translate is inside <translate>. <context> holds"
                          " surrounding information ONLY to resolve meaning — never translate,"
                          " repeat or include it. Output only the translation of <translate>.")
        user = f"<context>{ctx}</context>\n{user}"
    else:
        system_prompt += " The text to translate is inside <translate>. Output only its translation."
    if alt:
        system_prompt += _ALT_NOTE
    return [{"role": "system", "content": system_prompt}, {"role": "user", "content": user}]


def translate_text_simple(text, src_lang, dst_lang, model, use_online, api_key, context="",
                          speech=False, vocabulary="", alt=""):
    """
    Simple text translation without complex prompt templates.
    Used by BabelDOC integration for direct text translation.

    Args:
        text: Text to translate
        src_lang: Source language code
        dst_lang: Target language code
        model: Model name to use
        use_online: Whether to use online API
        api_key: API key for online translation
        context: Optional disambiguation hint (e.g. "button label, File menu").
            Used to pick the right meaning of short ambiguous text; never
            translated or echoed.

    Returns:
        tuple: (translation_result, success_status, token_usage)
    """
    if not text or not text.strip():
        return text, True, None

    messages = _simple_messages(text, src_lang, dst_lang, context, speech, vocabulary, alt)

    try:
        if not use_online:
            translation_result, api_success, token_usage = translate_offline(messages, model)
        else:
            translation_result, api_success, token_usage = translate_online(api_key, messages, model)

        if api_success and translation_result:
            return _plain_translation(translation_result), True, token_usage
        else:
            app_logger.warning(f"Simple translation failed: {translation_result}")
            return text, False, token_usage

    except Exception as e:
        app_logger.error(f"Simple translation error: {e}")
        return text, False, None


def summarize_transcript(transcript, out_lang, model, use_online, api_key):
    """Summarize a real-time voice transcript in ``out_lang``.
    Returns (summary, success, token_usage)."""
    # ponytail: 30k characters, as its start, middle and end; chunked map-reduce
    # if more is needed. (The FIRST 30k are the first 40 minutes: the summary of
    # a day's meeting said nothing of the rest.)
    text = (transcript or "").strip()
    if len(text) > 30000:
        mid = (len(text) - 10000) // 2
        text = "\n[...]\n".join((text[:10000], text[mid:mid + 10000], text[-10000:]))
    if not text:
        return "", False, None
    messages = [
        {"role": "system", "content": (
            f"You summarize meeting / talk transcripts. Write the summary in {out_lang}. "
            "Start with one sentence on what it was about, then 3-8 bullet points with "
            "the key points, decisions and action items. Output only the summary.")},
        {"role": "user", "content": text},
    ]
    try:
        if use_online:
            result, ok, usage = translate_online(api_key, messages, model)
        else:
            result, ok, usage = translate_offline(messages, model)
        return (_plain_translation(result) if ok else ""), bool(ok and result), usage
    except Exception as e:  # noqa: BLE001
        app_logger.error(f"Transcript summary error: {e}")
        return "", False, None


def extract_meeting_terms(pairs, dst_lang, model, use_online, api_key):
    """Names and terms worth a glossary, from a finished live session.
    pairs: [(recognized source line, its translation)]. Returns
    ([(heard, written)], total_tokens); nothing when the model's reply is no
    list. Raises when no call got an answer (wrong key, rate limit, timeout):
    that is not "no new terms". The caller checks the result against the text
    (backend.live_new_terms)."""
    import json
    import re
    from core.load_prompt import _lang_name
    name = f"{_lang_name(dst_lang)} ({dst_lang})"
    system = (
        "You read the transcript of a meeting: each line is automatic speech recognition of what was "
        f"said, then (on most lines) ⇒ and its translation into {name}. List what is worth keeping in a glossary for "
        "this group's next meetings: the names of people, companies, products and projects, acronyms, "
        "and technical terms particular to this group.\n"
        "For each one give \"heard\": the form exactly as it is written BEFORE the ⇒ (copy it letter for "
        "letter — speech recognition often writes a name as a sound-alike, and that spelling is what "
        f"must be matched next time), and \"written\": how it should be written in {name} (a name in its "
        "usual spelling, Latin letters for foreign names and brands; a term in its standard translation).\n"
        "Leave out ordinary words, greetings, fillers, numbers and dates, and anything you are not "
        "confident is a name or a term. If the same name was recognized in several spellings, list each "
        "spelling with the same \"written\". At most 30 entries, the most important first.\n"
        "Reply with a JSON array and nothing else: [{\"heard\": \"...\", \"written\": \"...\"}]")
    # A line held for its sentence's end ("↓" on the desktop, nothing on the web
    # page) was translated with the next one: it goes before that one's ⇒. (About
    # a third of a Japanese meeting's lines; leaving them out lost their names.)
    lines, held = [], []
    for s, t in pairs:
        held.append(s)
        if t and t != "↓":
            lines.append(f"{' '.join(held)} ⇒ {t}")
            held = []
    lines += held
    # ponytail: 4 x 24k characters (about an hour of speech each), spread over the
    # whole session — the FIRST three were the first three hours, 6% of a two-day
    # meeting. More calls if the stretches between them matter.
    chunks, cur = [], ""
    for ln in lines:
        if len(cur) + len(ln) > 24000:
            chunks.append(cur)
            cur = ""
        cur += ln + "\n"
    chunks.append(cur)
    if len(chunks) > 4:
        chunks = [chunks[round(i * (len(chunks) - 1) / 3)] for i in range(4)]
    found, tokens, answered, error = [], 0, 0, "no reply"
    for text in chunks:
        messages = [{"role": "system", "content": system}, {"role": "user", "content": text}]
        try:
            if use_online:
                result, ok, usage = translate_online(api_key, messages, model)
            else:
                result, ok, usage = translate_offline(messages, model)
        except Exception as e:  # noqa: BLE001
            result, ok, usage = str(e), False, None
        if not ok:
            error = str(result)
            app_logger.error(f"Meeting terms error: {error}")
            continue
        answered += 1
        tokens += int((usage or {}).get("total_tokens", 0) or 0)
        raw = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
        m = re.search(r"\[.*\]", raw or "", re.S)
        try:
            items = json.loads(m.group(0)) if m else []
        except ValueError:
            items = []
        for it in items if isinstance(items, list) else []:
            if isinstance(it, dict) and it.get("heard") and it.get("written"):
                found.append((str(it["heard"]), str(it["written"])))
    if not answered:
        raise RuntimeError(error)
    return found, tokens


def translate_text_simple_stream(text, src_lang, dst_lang, model, use_online, api_key,
                                 usage_sink=None, context="", speech=False, vocabulary="", alt=""):
    """Like translate_text_simple but a GENERATOR yielding the translation
    progressively (cumulative string), for live captions' optional stream mode.

    Online only streams; offline or any failure yields the final result once.
    Isolated from the batch document path (which stays stream=False).

    If `usage_sink` (a dict) is given, the total token count is written to
    usage_sink["total_tokens"] once available (streamed via stream_options, or
    from the fallback call) so the caller can bill streamed live captions."""
    def _sink(u):
        if usage_sink is not None and u:
            usage_sink["total_tokens"] = int(u.get("total_tokens", 0) or 0)

    if not text or not text.strip():
        yield text
        return
    if not use_online:
        result, _ok, u = translate_text_simple(text, src_lang, dst_lang, model, use_online, api_key,
                                                   context=context, speech=speech,
                                                   vocabulary=vocabulary, alt=alt)
        _sink(u)
        yield result
        return
    messages = _simple_messages(text, src_lang, dst_lang, context, speech, vocabulary, alt)
    try:
        from core.llm.online_translation import load_model_config
        from openai import OpenAI
        cfg = load_model_config(model) or {}
        base_url, api_model = cfg.get("base_url"), cfg.get("model")
        if not (base_url and api_model and api_key):
            result, _ok, u = translate_text_simple(text, src_lang, dst_lang, model, use_online, api_key,
                                                   context=context, speech=speech,
                                                   vocabulary=vocabulary, alt=alt)
            _sink(u)
            yield result
            return
        # include_usage -> the final stream chunk carries a usage object.
        params = {"model": api_model, "messages": messages, "stream": True,
                  "stream_options": {"include_usage": True}}
        # Apply the active mode's sampling (+ provider capability gate) like the
        # batch path — so e.g. precise pins temperature low for live captions too.
        try:
            from core.translation_modes import resolve_sampling
            _temp, _top_p = resolve_sampling(cfg, cfg.get("temperature"), cfg.get("top_p"))
        except Exception:  # noqa: BLE001
            _temp, _top_p = cfg.get("temperature"), cfg.get("top_p")
        if _temp is not None:
            params["temperature"] = _temp
        if _top_p is not None:
            params["top_p"] = _top_p
        # Thinking OFF like the non-stream path: without it DeepSeek reasoned
        # before the first token — streamed lines took ~1.8 s to start vs
        # ~0.85 s for a whole non-streamed reply.
        from core.llm.online_translation import _thinking_off_params, _create_completion
        p_upd, eb = _thinking_off_params(base_url)
        params.update(p_upd)
        if eb:
            params["extra_body"] = eb
        from core.llm.online_translation import _shared_client
        client = _shared_client(OpenAI, api_key, base_url)
        acc = ""
        for chunk in _create_completion(client, params):
            usage = getattr(chunk, "usage", None)
            if usage is not None:   # final chunk: usage present, choices empty
                _sink({"total_tokens": getattr(usage, "total_tokens", 0) or 0})
            choices = getattr(chunk, "choices", None)
            delta = choices[0].delta.content if choices else None
            if delta:
                acc += delta
                yield _plain_translation(acc)
        if not acc:        # nothing streamed -> fall back to a normal call
            result, _ok, u = translate_text_simple(text, src_lang, dst_lang, model, use_online, api_key,
                                                   context=context, speech=speech,
                                                   vocabulary=vocabulary, alt=alt)
            _sink(u)
            yield result
    except Exception as e:  # noqa: BLE001
        app_logger.warning(f"Stream translate failed ({e}); falling back.")
        result, _ok, u = translate_text_simple(text, src_lang, dst_lang, model, use_online, api_key,
                                                   context=context, speech=speech,
                                                   vocabulary=vocabulary, alt=alt)
        _sink(u)
        yield result


def polish_translation(translated_json, dst_lang, model, use_online, api_key, check_stop=None, options=None):
    """Second pass for the 'polish' mode: improve the fluency / word choice of an
    already-translated JSON object's values, in the TARGET language, without
    changing meaning, keys, or non-text tokens.

    Returns (text, token_usage). SAFE: returns the ORIGINAL first-pass JSON
    unchanged (with the polish call's token usage, if any) unless the polish
    output is valid JSON with EXACTLY the same keys AND the same placeholders per
    value — so a bad second pass never corrupts/drops a translation or mangles a
    %s / ${var} / {name}."""
    import json as _json
    import re as _re
    if not translated_json or not str(translated_json).strip():
        return translated_json, None
    try:
        orig = _json.loads(translated_json)
        if not isinstance(orig, dict):
            return translated_json, None
    except (ValueError, TypeError):
        return translated_json, None   # not a JSON object we can validate -> skip

    from core.load_prompt import _lang_name
    dst = _lang_name(dst_lang)
    system_prompt = (
        f"You are a professional {dst} copy editor. The input is a JSON object whose "
        f"values are already written in {dst}. Improve their fluency, naturalness, and "
        f"word choice WITHOUT changing the meaning. Return exactly ONE JSON object with "
        f"the SAME keys (do not add, remove, or rename keys), no Markdown code fences. "
        f"Keep every placeholder, variable, tag, escape sequence, URL, number, and code "
        f"fragment EXACTLY as it is.")
    to_polish, checks = _add_checks(translated_json)     # this pass can slip by one as well
    messages = [{"role": "system", "content": system_prompt},
                {"role": "user", "content": "Polish the values and output only the JSON:\n" + to_polish}]
    if callable(check_stop):
        check_stop()
    try:
        if use_online:
            from core.llm.online_translation import translate_online
            raw, ok, usage = translate_online(
                api_key, messages, model,
                mode_params=(options.get("params") if options else None))
        else:
            from core.llm.offline_translation import translate_offline
            raw, ok, usage = translate_offline(messages, model)
    except Exception as e:  # noqa: BLE001
        app_logger.warning(f"Polish pass failed ({e}); keeping first-pass translation.")
        return translated_json, None
    if not ok or not raw:
        return translated_json, usage
    m = _re.search(r"\{.*\}", raw, _re.DOTALL)
    if not m:
        return translated_json, usage
    try:
        polished = _json.loads(_drop_unaligned(m.group(0), checks))
    except ValueError:
        return translated_json, usage
    if not isinstance(polished, dict) or set(polished.keys()) != set(orig.keys()):
        return translated_json, usage   # key drift -> keep the safe first pass
    # Placeholder integrity: the polish must not add/drop/alter any placeholder
    # in any value (it runs after unmasking, so %s/${var}/{name} are live text).
    from core.engine.translation_qa import _placeholders
    for k in orig:
        if _placeholders(orig[k]) != _placeholders(polished.get(k, "")):
            app_logger.warning("Polish pass changed placeholders; keeping first-pass translation.")
            return translated_json, usage
    return _json.dumps(polished, ensure_ascii=False), usage