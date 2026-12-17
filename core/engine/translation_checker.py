import json
import os
import re
import time
import tempfile
import threading
from core.log_config import app_logger
from rich import box
from rich import markup
from rich.table import Table
from rich.console import Console


def _safe_console_print(console, renderable):
    """Print a cosmetic rich table — must NEVER break translation. On a legacy
    Windows (GBK) console, rich raises UnicodeEncodeError on characters outside
    GBK (•, em-dash, …); swallow any console error so validation/writeback of the
    segment is unaffected (the per-project utf-8 log still records everything)."""
    try:
        console.print(renderable)
    except Exception:  # noqa: BLE001 — a console render must not fail a translation
        pass


# --- crash-safe + buffered persistence ------------------------------------- #
# Writes go to a temp file + os.replace (atomic) so a crash / out-of-credit
# mid-write can never corrupt the file. The append-only RESULT file is also kept
# in memory and flushed at most every _FLUSH_INTERVAL s, which removes the
# per-segment full-file read+write (the old O(n^2) bottleneck under high
# concurrency). The FAILED list is buffered the same way, and translated_status
# marks for the source file are collected in memory and written by
# flush_results(): both were one read+rewrite of the whole file per batch, under
# the task lock — 0.83 s each at 100k segments (27.5 MiB source file).
_FLUSH_INTERVAL = 1.5
_result_cache = {}      # path -> list (append-only buffer; result and failed files)
_result_dirty = {}      # path -> bool
_result_last = {}       # path -> last flush time
_failed_seen = {}       # failed path -> count_splits already in its buffer
_status_pending = {}    # result path -> (source path, count_splits translated since last flush)
_result_lock = threading.RLock()


def _atomic_write_json(path, obj):
    """Write JSON via a temp file + atomic rename (no torn/partial files)."""
    folder = os.path.dirname(path) or "."
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=folder, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=4)
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def flush_results(path=None):
    """Force-write buffered RESULT data to disk. Call before anything reads the
    result file from disk (check/sort, restore) and on stop/finish so partial
    progress is always persisted (resumable). Returns True if every targeted path
    is now clean on disk, False if any write was deferred (left dirty to retry)."""
    ok = True
    with _result_lock:
        paths = [path] if path else list(_result_cache.keys())
        for p in paths:
            try:
                if _result_dirty.get(p):
                    _atomic_write_json(p, _result_cache[p])
                    _result_dirty[p] = False
                    _result_last[p] = time.time()
                elif path and not os.path.exists(p):
                    # Nothing succeeded -> the file was never created. Materialize an
                    # empty result so check_and_sort/restore can fall every segment
                    # back to source instead of hitting FileNotFoundError.
                    _atomic_write_json(p, _result_cache.get(p, []))
                # After the results, so the source file never claims an item
                # whose translation is not on disk.
                _flush_status(p)
            except Exception as e:  # noqa: BLE001 — e.g. Windows os.replace lock
                # Leave it dirty so the next flush retries; never let a transient
                # write error mask the caller's stop/finish handling.
                ok = False
                app_logger.warning(f"Result flush deferred (will retry): {e}")
    return ok


def flush_results_blocking(path, attempts=5):
    """Final-flush helper: retry flush_results with backoff so the on-disk result
    is current BEFORE check/sort + restore read it (otherwise they'd read stale
    data and silently drop the latest translations). Returns True on success."""
    for i in range(attempts):
        if flush_results(path):
            return True
        time.sleep(min(0.3 * (2 ** i), 3.0))
    return flush_results(path)


def invalidate_results(path):
    """Drop the in-memory result buffer for a path (call at the start of a fresh
    run so a re-translated doc doesn't inherit a stale buffer)."""
    with _result_lock:
        _result_cache.pop(path, None)
        _result_dirty.pop(path, None)
        _result_last.pop(path, None)
        _failed_seen.pop(path, None)
        _status_pending.pop(path, None)


def _mark_translated(src_path, done):
    """Set translated_status on the source-file items whose count_split is in
    `done`; rewrites the file only if something changed."""
    with open(src_path, "r", encoding="utf-8") as f:
        src_data = json.load(f)
    updated_count = 0
    for item in src_data:
        try:
            if int(item.get("count_split")) in done and not item.get("translated_status"):
                item["translated_status"] = True
                updated_count += 1
        except (ValueError, TypeError, AttributeError):
            pass
    if updated_count:
        _atomic_write_json(src_path, src_data)
        app_logger.info(f"Updated translation status for {updated_count} items")


def _flush_status(result_path):
    """Write the translated_status marks collected since the last flush into the
    source file. Never raises (a status error was never fatal): the marks stay
    pending for the next flush, and restore_translated_status() re-derives them
    on resume."""
    pending = _status_pending.get(result_path)
    if not pending or not pending[1]:
        return
    try:
        _mark_translated(*pending)
        pending[1].clear()
    except Exception as e:  # noqa: BLE001
        app_logger.error(f"Error updating translation status: {e}")


def restore_translated_status(SRC_SPLIT_JSON_PATH, RESULT_SPLIT_JSON_PATH):
    """Resume after a hard kill: translated_status only reaches the source file
    on flush_results() (stop / failure / finish), while the result file is at
    most _FLUSH_INTERVAL s behind — so mark every item that already has a result.
    A result equal to its source is skipped: that is what
    check_and_sort_translations writes for a FAILED item, which a resume must
    still retry (re-translating a genuinely unchanged item only costs tokens)."""
    if not os.path.exists(RESULT_SPLIT_JSON_PATH):
        return
    try:
        with open(RESULT_SPLIT_JSON_PATH, "r", encoding="utf-8") as f:
            results = json.load(f)
        done = set()
        for item in results:
            if isinstance(item, dict) and item.get("translated") != item.get("original"):
                try:
                    done.add(int(item.get("count_split")))
                except (ValueError, TypeError):
                    pass
        if done:
            _mark_translated(SRC_SPLIT_JSON_PATH, done)
    except Exception as e:  # noqa: BLE001 — worst case the items are re-translated
        app_logger.warning(f"Could not restore translation status: {e}")


def detect_language_characters(text, lang_code):
    """
    Detect if text contains characters from specific language
    """
    patterns = {
        # East Asian
        "zh": r'[\u4e00-\u9fff]',  # Chinese simplified
        "zh-Hant": r'[\u4e00-\u9fff\u3400-\u4dbf]',  # Chinese traditional
        "ja": r'[\u3040-\u309f\u30a0-\u30ff\u4e00-\u9faf]',  # Japanese
        "ko": r'[\uac00-\ud7af\u1100-\u11ff]',  # Korean
        
        # Other scripts
        "ru": r'[\u0400-\u04FF]',  # Russian
        "th": r'[\u0e00-\u0e7f]',  # Thai
        "vi": r'[\u00C0-\u1EF9]',  # Vietnamese
    }
    
    # Latin languages
    latin_langs = ["en", "es", "fr", "de", "it", "pt"]
    
    if lang_code in patterns:
        pattern = re.compile(patterns[lang_code])
        status_lan = bool(pattern.search(text))
        return status_lan
    
    return False

def clean_json(text):
    """Clean JSON text"""
    if text is None:
        app_logger.warning("clean_json received None")
        return ""
    if not isinstance(text, str):
        app_logger.warning(f"Expected string, got {type(text)}")
        text = str(text)

    text = text.strip().lstrip("\ufeff")  # Remove BOM
    text = re.sub(r'^```json\n|\n```$', '', text, flags=re.MULTILINE)  # Remove markdown

    # Fix trailing commas
    text = re.sub(r',\s*}', '}', text)
    text = re.sub(r',\s*\]', ']', text)
    return text

def _loads_lenient(text):
    """Best-effort JSON parse for LLM output that wrapped the object in prose or
    a code fence: slice from the first '{' to the last '}', strip trailing commas,
    and retry. Returns the dict, or None if still unparseable. (BallonsTranslator-
    style shape recovery — avoids failing a whole batch over a stray sentence.)"""
    if not isinstance(text, str):
        return None
    s = clean_json(text)
    i, j = s.find("{"), s.rfind("}")
    if i == -1 or j == -1 or j <= i:
        return None
    body = re.sub(r",\s*}", "}", re.sub(r",\s*\]", "]", s[i:j + 1]))
    try:
        obj = json.loads(body)
        return obj if isinstance(obj, dict) else None
    except (json.JSONDecodeError, ValueError):
        return None


# Structural placeholders that must survive translation untouched:
# {{FIELD...}} / {{FOOTNOTE_REF_n}} etc., [formula_n], and line markers
PLACEHOLDER_PATTERN = re.compile(r'\{\{[^}]+\}\}|\[formula_\d+\]|[␊␍]')


def _placeholders_preserved(original, translated):
    """The structural-placeholder multiset must be IDENTICAL (not just
    non-reduced): a dropped placeholder corrupts the document, and an EXTRA one
    the model invented is just as wrong on write-back."""
    from collections import Counter
    need = Counter(PLACEHOLDER_PATTERN.findall(original))
    if not need:
        return True
    have = Counter(PLACEHOLDER_PATTERN.findall(translated))
    return have == need


def _machine_tokens_preserved(original, translated):
    """The masked machine-token (%s, ${var}, {count}, …) multiset must be
    IDENTICAL — a dropped sentinel can't be restored, and an invented one renders
    a bogus placeholder. (placeholder_mask.unmask silently can't restore a dropped
    sentinel, so without this the loss is invisible until the string is broken.)"""
    from collections import Counter
    from core.engine.placeholder_mask import extract_tokens
    need = Counter(extract_tokens(original))
    have = Counter(extract_tokens(translated))
    return have == need


# Markdown inline-mask sentinels (md_translation_pipeline uses U+E002/U+E003 to
# protect inline code / links / URLs). They're still present at validation time
# (the MD writer unmasks only at write-back), so a dropped/duplicated one means
# inline code/URLs would be lost — treat as a structural break.
_MD_SENTINEL_RE = re.compile("\\d+")


def _md_sentinels_preserved(original, translated):
    from collections import Counter
    need = Counter(_MD_SENTINEL_RE.findall(original))
    if not need:
        return True
    return Counter(_MD_SENTINEL_RE.findall(translated)) == need


def _structural_intact(original, translated):
    """Hard structural integrity: placeholders + formula/field/line markers +
    machine tokens + Markdown inline-mask sentinels all match exactly. A failure
    here must NEVER be shipped (even as best-effort) — the document would be
    corrupted; fall back to source."""
    return _placeholders_preserved(original, translated) and \
        _machine_tokens_preserved(original, translated) and \
        _md_sentinels_preserved(original, translated)


def _is_repetition_degenerate(original, translated):
    """True if the translation looks like a runaway repetition loop: much longer
    than the source AND highly compressible (low entropy = repeated content).
    Conservative thresholds so legitimate CJK->Latin expansion isn't flagged."""
    t = (translated or "").strip()
    if len(t) < 40 or len(t) <= 2 * len(original or "") + 40:
        return False
    import zlib
    raw = t.encode("utf-8")
    ratio = len(raw) / max(len(zlib.compress(raw, 6)), 1)
    return ratio > 4.0   # normal prose ~2-3; >4 means heavy repetition


_NUM_RE = re.compile(r"\d+(?:[.,]\d+)*")


def _numbers(s):
    """Digit runs in s (grouping/decimal marks dropped), ignoring markers that
    carry indices ([formula_3], {{FIELD_2}}, MD sentinels)."""
    from collections import Counter
    s = _MD_SENTINEL_RE.sub("", PLACEHOLDER_PATTERN.sub("", s or ""))
    return Counter(re.sub(r"[.,]", "", n) for n in _NUM_RE.findall(s))


def _batch_misaligned(pairs):
    """True if a batch's translations look shifted by one id: the model merged
    id N+1 into id N (or skipped one) and every later id got its neighbour's text,
    while all ids are still present. Each item alone looks valid, so this is
    checked across the batch. Signals (cheap, no LLM call):
      * a translation has a number its source lacks and exactly a neighbour's
        source numbers;
      * two adjacent ids got the identical translation from different sources;
      * translated lengths fit the neighbours' source lengths far better than
        their own (needs varied lengths; similar-length batches never trigger).
    pairs = [(source, translation)] in id order."""
    import math
    import statistics as st
    n = len(pairs)
    if n < 2:
        return False
    src = [(s or "").strip() for s, _ in pairs]
    dst = [(t or "").strip() for _, t in pairs]
    for i in range(n):
        if not dst[i]:
            continue
        nt = _numbers(dst[i])
        if nt - _numbers(src[i]) and any(
                nt == _numbers(src[j]) for j in (i - 1, i + 1) if 0 <= j < n):
            return True
        if i and dst[i] == dst[i - 1] and src[i] != src[i - 1] \
                and min(len(src[i]), len(src[i - 1])) >= 20:
            return True

    def _mad(xs):
        m = st.median(xs)
        return st.median(abs(x - m) for x in xs)
    # ponytail: MAD-of-log-ratio heuristic; ~0.1% false positives on noisy
    # synthetic batches (cost: one smaller retry), misses similar-length batches.
    idx = [i for i in range(n) if len(src[i]) >= 8 and dst[i]]
    aligned = [math.log(len(dst[i]) / len(src[i])) for i in idx]
    if len(aligned) < 4:
        return False
    spread = _mad(aligned)
    if spread <= 0.3:
        return False
    for d in (1, -1):
        shifted = [math.log(len(dst[i]) / len(src[i + d]))
                   for i in idx if 0 <= i + d < n and len(src[i + d]) >= 8]
        if len(shifted) >= 4 and _mad(shifted) < spread / 3:
            return True
    return False


def is_translation_valid(original, translated, src_lang, dst_lang):
    """
    Check if translation is valid
    """
    # Basic checks
    if not translated or translated.strip() == "":
        return False
    original = original or ""   # guard: a None source must not crash validation

    # A translation that drops fields/formulas/line markers corrupts the
    # document on write-back - send it to retry instead
    if not _placeholders_preserved(original, translated):
        app_logger.warning("Translation dropped structural placeholders, marking invalid")
        return False

    # Machine tokens (%s / ${var} / {count}) were masked then restored; if the
    # model dropped one, the restore can't bring it back -> the rendered string
    # would be broken. Validate the multiset round-trips.
    if not _machine_tokens_preserved(original, translated):
        app_logger.warning("Translation dropped machine tokens (%s/${}/{}), marking invalid")
        return False

    # Runaway repetition loop (degenerate output) -> retry instead of shipping.
    if _is_repetition_degenerate(original, translated):
        app_logger.warning("Translation looks like a repetition loop, marking invalid")
        return False

    # Language validation
    non_latin_langs = ["zh", "zh-Hant", "ja", "ko", "ru", "th"]

    # P1-8: content that is correctly kept VERBATIM should not be echo-failed:
    #  (a) a source with no translatable letters at all (numbers / symbols, "100%");
    #  (b) a whole-string URL / email (has letters but is machine content).
    # Brand/acronym ambiguity ("GPT-4") is intentionally NOT covered — it stays
    # echo-failed -> needs_review (safe), since some targets do localize it.
    _o = (original or "").strip()
    if not re.search(r"[^\W\d_]", _o, re.UNICODE):
        return True
    if re.match(r"^(?:https?://|ftp://|mailto:|www\.)\S+$", _o, re.IGNORECASE) or \
       re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", _o):
        return True

    # P1-7: echo detection, NORMALIZED (collapse internal whitespace + casefold)
    # so trivial echoes (spacing/case) are caught for Latin targets too.
    def _norm(s):
        return re.sub(r"\s+", " ", (s or "").strip()).casefold()
    if _norm(translated) == _norm(original):
        if src_lang in non_latin_langs and detect_language_characters(translated, src_lang):
            return False            # non-latin source echoed back untranslated
        if src_lang in non_latin_langs:
            return True
        return False                # latin source echoed back untranslated

    # Check target language presence
    if dst_lang in non_latin_langs:
        if not detect_language_characters(translated, dst_lang):
            return False
    elif _mostly_cjk(translated):
        # Nothing checked a Latin-script target: "translations" into English that
        # were Chinese source text — other cells' text, slipped by a model
        # (issue #80) — passed as valid. The last round keeps such output as
        # needs_review, so a cell is never left empty.
        return False

    return True


_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff]")


def _mostly_cjk(text):
    """True when Chinese/Japanese/Korean characters make up at least half of the
    letters (a name or term kept in a translated sentence is fine)."""
    letters = [c for c in text or "" if c.isalpha()]
    return len(letters) >= 2 and 2 * len(_CJK_RE.findall(text)) >= len(letters)

def process_translation_results(original_text, translated_text, SRC_SPLIT_JSON_PATH, RESULT_SPLIT_JSON_PATH, FAILED_JSON_PATH, src_lang, dst_lang, last_try=False, needs_review_path=None):
    """
    Process translation results.

    Three terminal states for each item:
      * translated   — passed validation; written to the result normally.
      * needs_review — ONLY on the final round (last_try): a non-empty output that
                       still fails validation. We keep the best-effort text (so the
                       document has content, not a hole) but record it in
                       needs_review_path so coverage can report it honestly instead
                       of silently counting garbage as "translated".
      * failed       — empty/unparseable output; re-queued (or, after the last
                       round, left to fall back to the source text downstream).
    """
    CONSOLE = Console(highlight=True, tab_size=4)
    needs_review = []   # [{count_split, original, translated}] — last_try only
    
    if not translated_text:
        app_logger.warning("No translated text received")
        _mark_all_as_failed(original_text, FAILED_JSON_PATH)
        return {}

    successful_translations = []
    failed_translations = []
    result_dict = {}
    
    # Track successful count_splits
    successful_count_splits = []

    # Parse original
    try:
        original_json = json.loads(clean_json(original_text))
    except json.JSONDecodeError as e:
        app_logger.warning(f"Failed to parse original: {e}")
        _mark_all_as_failed(original_text, FAILED_JSON_PATH)
        return {}

    # Parse translated (LLM output -> lenient: tolerate prose around the JSON)
    try:
        translated_json = json.loads(clean_json(translated_text))
    except json.JSONDecodeError:
        translated_json = _loads_lenient(translated_text)
    if translated_json is None:
        app_logger.warning("Failed to parse translated (even leniently)")
        _mark_all_as_failed(original_text, FAILED_JSON_PATH)
        return {}

    # All ids present but content shifted by one -> every item would be accepted
    # with its neighbour's text. Fail the batch; retry rounds re-chunk smaller
    # and the last round goes one id per call (where this can't trigger).
    if isinstance(translated_json, dict) and _batch_misaligned(
            [(str(v), translated_json.get(k) if isinstance(translated_json.get(k), str) else "")
             for k, v in original_json.items()]):
        app_logger.warning(f"Batch looks shifted/merged across ids "
                           f"({len(original_json)} items); retrying smaller")
        _mark_all_as_failed(original_text, FAILED_JSON_PATH)
        return {}

    # Check if all identical (not last try)
    if not last_try:
        if translated_json == original_json:
            # Check if first try
            orig_counts = []
            for k in original_json.keys():
                try:
                    orig_counts.append(int(k))
                except:
                    orig_counts.append(k)
            try:
                with _result_lock:
                    is_first_try = not set(orig_counts).issubset(_failed_counts(FAILED_JSON_PATH))
            except Exception:
                is_first_try = True
            
            if is_first_try:
                app_logger.info("First attempt - displaying results")
                fail_table = Table(
                    box=box.ASCII2,
                    expand=True,
                    title="Failed Translations (First Attempt)",
                    highlight=True,
                    show_lines=True,
                    border_style="yellow",
                    collapse_padding=True,
                )
                fail_table.add_column("Split Count", style="cyan", no_wrap=True)
                fail_table.add_column("Original", style="white", overflow="fold")
                fail_table.add_column("Translated", style="yellow", overflow="fold")
                for key, value in original_json.items():
                    fail_table.add_row(str(key), markup.escape(str(value)), markup.escape(str(value)))
                _safe_console_print(Console(highlight=True, tab_size=4), fail_table)
                
                _mark_all_as_failed(original_text, FAILED_JSON_PATH)
                # Return failure (not the originals): returning source text here
                # would poison previous_content context and double-report success
                return {}
            else:
                app_logger.warning("All translations identical - marking as failed")
                fail_table = Table(
                    box=box.ASCII2,
                    expand=True,
                    title="Failed Translations",
                    highlight=True,
                    show_lines=True,
                    border_style="yellow",
                    collapse_padding=True,
                )
                fail_table.add_column("Split Count", style="cyan", no_wrap=True)
                fail_table.add_column("Original", style="white", overflow="fold")
                fail_table.add_column("Translated", style="yellow", overflow="fold")
                for key, value in original_json.items():
                    fail_table.add_row(str(key), markup.escape(str(value)), markup.escape(str(value)))
                _safe_console_print(Console(highlight=True, tab_size=4), fail_table)
                _mark_all_as_failed(original_text, FAILED_JSON_PATH)
                return {}

    # Process each item
    for key, value in original_json.items():
        # Get translated value. NOTE: .get(key, "") returns the stored value when
        # the key is present, so a JSON null -> None (not the "" default); calling
        # .strip() on it would raise and crash the ENTIRE batch (losing valid
        # sibling translations). Coerce any non-string (null / number / object) to
        # "" so only that one id is treated as missing -> failed, siblings accepted.
        if translated_json is not None:
            _tv = translated_json.get(key, "")
            translated_value = _tv.strip() if isinstance(_tv, str) else ""
        else:
            translated_value = ""
        
        # Last try mode: keep a non-empty output as best-effort ONLY if its
        # structure (placeholders / formula / field / line markers / machine
        # tokens) is intact — a structural break corrupts the document, so it must
        # fall back to source (FAILED), never be written even as needs_review.
        # Soft issues (language / length / repetition) are accepted as needs_review.
        if last_try:
            if translated_value and translated_value.strip() != "":
                if not _structural_intact(value, translated_value):
                    app_logger.warning(
                        f"Last-try output broke structure (id {key}); failing -> source")
                    failed_translations.append({"count_split": int(key), "value": value})
                else:
                    successful_translations.append({
                        "count_split": int(key),
                        "original": value,
                        "translated": translated_value
                    })
                    result_dict[key] = translated_value
                    try:
                        successful_count_splits.append(int(key))
                    except (ValueError, TypeError):
                        successful_count_splits.append(key)
                    if not is_translation_valid(value, translated_value, src_lang, dst_lang):
                        needs_review.append({
                            "count_split": int(key),
                            "original": value,
                            "translated": translated_value
                        })
            else:
                failed_translations.append({
                    "count_split": int(key),
                    "value": value
                })
        else:
            # Normal mode - validate translation
            if is_translation_valid(value, translated_value, src_lang, dst_lang):
                successful_translations.append({
                    "count_split": int(key),
                    "original": value,
                    "translated": translated_value
                })
                result_dict[key] = translated_value
                
                try:
                    successful_count_splits.append(int(key))
                except (ValueError, TypeError):
                    successful_count_splits.append(key)
            else:
                failed_translations.append({
                    "count_split": int(key), 
                    "value": value
                })

    # Display successful translations
    if successful_translations:
        success_table = Table(
            box=box.ASCII2,
            expand=True,
            title="Successful Translations",
            highlight=True,
            show_lines=True,
            border_style="green",
            collapse_padding=True,
        )
        success_table.add_column("Split Count", style="cyan", no_wrap=True)
        success_table.add_column("Original", style="white", overflow="fold")
        success_table.add_column("Translated", style="bright_green", overflow="fold")
        
        for item in successful_translations:
            success_table.add_row(
                str(item['count_split']),
                markup.escape(str(item['original'])),
                markup.escape(str(item['translated']))
            )
        
        _safe_console_print(CONSOLE, success_table)
    
    # Display failed translations
    if failed_translations:
        border_style = "red" if last_try else "yellow"
        result_style = "bright_red" if last_try else "yellow"
        
        failed_table = Table(
            box=box.ASCII2,
            expand=True,
            title="Failed Translations",
            highlight=True,
            show_lines=True,
            border_style=border_style,
            collapse_padding=True,
        )
        failed_table.add_column("Split Count", style="cyan", no_wrap=True)
        failed_table.add_column("Original", style="white", overflow="fold")
        failed_table.add_column("Result", style=result_style, overflow="fold")
        
        for item in failed_translations:
            _fv = translated_json.get(str(item['count_split']), "")
            if not (_fv.strip() if isinstance(_fv, str) else ""):
                failed_table.add_row(
                    str(item['count_split']),
                    markup.escape(str(item['value'])),
                    markup.escape('""')
                )
            else:
                failed_table.add_row(
                    str(item['count_split']),
                    markup.escape(str(item['value'])),
                    markup.escape(str(translated_json.get(str(item['count_split']), '')))
                )
        
        _safe_console_print(CONSOLE, failed_table)
 
    # Save successful translations
    save_json(RESULT_SPLIT_JSON_PATH, successful_translations)

    # Save failed translations
    if failed_translations:
        save_failed_json_without_duplicates(FAILED_JSON_PATH, failed_translations)

    # Record best-effort-but-invalid items (last_try only) so coverage can report
    # them. Appended (not overwritten) since one round calls this per batch.
    if needs_review and needs_review_path:
        _append_needs_review(needs_review_path, needs_review)
        app_logger.warning(f"{len(needs_review)} item(s) accepted as best-effort "
                           f"(needs review)")
    
    # Translation status for the source file: only recorded here, written by
    # flush_results(). Reading + rewriting the whole source file for every batch
    # cost 0.83 s each at 100k segments, with the task lock held.
    if successful_count_splits:
        with _result_lock:
            _status_pending.setdefault(
                RESULT_SPLIT_JSON_PATH, (SRC_SPLIT_JSON_PATH, set()))[1].update(successful_count_splits)

    return result_dict

def _mark_all_as_failed(original_text, FAILED_JSON_PATH):
    """Mark all segments as failed"""
    failed_segments = []

    try:
        original_json = json.loads(clean_json(original_text))
        for key, value in original_json.items():
            failed_segments.append({
                "count_split": int(key),
                "value": str(value).strip()    # value may be non-str on a malformed reply
            })
    except json.JSONDecodeError as e:
        app_logger.warning(f"Error parsing original: {e}")
        return

    save_failed_json_without_duplicates(FAILED_JSON_PATH, failed_segments)
    app_logger.warning("All segments marked as failed")

def save_json(filepath, data):
    """Append translated items to the RESULT file via an in-memory buffer.

    The buffer is loaded from disk once, then appended to in memory and flushed
    atomically at most every _FLUSH_INTERVAL s — instead of re-reading and
    re-writing the whole (growing) file on every segment. flush_results() forces
    a write; it is called before any disk read of the result file."""
    with _result_lock:
        _buffer(filepath).extend(data)
        _mark_dirty(filepath)


def _buffer(filepath):
    """The in-memory list for an append-only JSON file, loaded from disk once.
    Caller holds _result_lock."""
    if filepath not in _result_cache:
        existing = []
        if os.path.exists(filepath):
            try:
                with open(filepath, "r", encoding="utf-8") as f:
                    existing = json.load(f)
                if not isinstance(existing, list):
                    existing = []
            except (json.JSONDecodeError, OSError):
                existing = []
        _result_cache[filepath] = existing
        _result_last[filepath] = 0.0
    return _result_cache[filepath]


def _mark_dirty(filepath):
    """Flag a buffer as changed and write it out if _FLUSH_INTERVAL has passed.
    Caller holds _result_lock."""
    _result_dirty[filepath] = True

    now = time.time()
    if now - _result_last.get(filepath, 0.0) >= _FLUSH_INTERVAL:
        try:
            _atomic_write_json(filepath, _result_cache[filepath])
            _result_dirty[filepath] = False
            _result_last[filepath] = now
        except Exception as e:  # noqa: BLE001 — transient write lock (Windows)
            # Stay dirty + retry on the next save/flush; do NOT let a flush
            # error surface as a per-segment failure (would re-bill the batch).
            app_logger.warning(f"Buffered result flush deferred: {e}")


def _count_key(item):
    count_split = item.get("count_split")
    try:
        return int(count_split)
    except (ValueError, TypeError):
        return count_split


def _failed_counts(filepath):
    """count_splits already in the FAILED list. Caller holds _result_lock."""
    if filepath not in _failed_seen:
        _failed_seen[filepath] = {_count_key(item) for item in _buffer(filepath)} - {None}
    return _failed_seen[filepath]


def append_failed(filepath, data, dedupe=False):
    """Add items to the FAILED list through the same timed in-memory buffer as
    the result file (was: whole-file read + rewrite for every failed batch).
    flush_results(filepath) forces a write; call it before reading the file."""
    with _result_lock:
        buffer = _buffer(filepath)
        seen = _failed_counts(filepath)
        for item in data:
            key = _count_key(item)
            if key is not None and not (dedupe and key in seen):
                buffer.append(item)
                seen.add(key)
        _mark_dirty(filepath)


def save_failed_json_without_duplicates(filepath, data):
    """Save failed JSON without duplicates"""
    append_failed(filepath, data, dedupe=True)


def _append_needs_review(filepath, items):
    """Append best-effort-but-invalid items to the needs-review list, deduped by
    count_split. Atomic; never raises (review tracking must not break a run)."""
    try:
        existing = []
        if os.path.exists(filepath):
            with open(filepath, "r", encoding="utf-8") as f:
                existing = json.load(f)
            if not isinstance(existing, list):
                existing = []
        seen = {int(it["count_split"]) for it in existing if "count_split" in it}
        for it in items:
            if int(it["count_split"]) not in seen:
                existing.append(it)
                seen.add(int(it["count_split"]))
        _atomic_write_json(filepath, existing)
    except Exception as e:  # noqa: BLE001
        app_logger.warning(f"Could not record needs-review items: {e}")


def check_and_sort_translations(SRC_SPLIT_JSON_PATH, RESULT_SPLIT_JSON_PATH):
    """
    Check missing translations and sort results
    """
    missing_count_splits = set()

    if not os.path.exists(SRC_SPLIT_JSON_PATH) or not os.path.exists(RESULT_SPLIT_JSON_PATH):
        app_logger.error("Source or result file not found")
        return missing_count_splits

    with open(SRC_SPLIT_JSON_PATH, "r", encoding="utf-8") as src_file:
        try:
            src_data = json.load(src_file)
        except json.JSONDecodeError:
            app_logger.error("Failed to load source JSON")
            return missing_count_splits

    with open(RESULT_SPLIT_JSON_PATH, "r", encoding="utf-8") as result_file:
        try:
            translated_data = json.load(result_file)
        except json.JSONDecodeError:
            app_logger.error("Failed to load translated JSON")
            return missing_count_splits

    # Get all source count_splits
    src_count_splits = set()
    src_dict = {}
    
    for item in src_data:
        if isinstance(item, dict):
            count_split = item.get("count_split")
            if count_split is not None:
                try:
                    count_split_int = int(count_split)
                    src_count_splits.add(count_split_int)
                    src_dict[count_split_int] = item
                except (ValueError, TypeError):
                    pass
    
    # Get translated count_splits
    translated_dict = {}
    for item in translated_data:
        if isinstance(item, dict):
            count_split = item.get("count_split")
            if count_split is not None:
                try:
                    count_split_int = int(count_split)
                    translated_dict[count_split_int] = item
                except (ValueError, TypeError):
                    pass
    
    # Find missing
    missing_count_splits = src_count_splits - set(translated_dict.keys())

    # Add missing translations
    if missing_count_splits:
        app_logger.warning(f"Missing translations for count_splits: {missing_count_splits}")
        
        for count_split in missing_count_splits:
            if count_split in src_dict:
                original_text = src_dict[count_split].get("value", "")
                
                # Create new entry
                new_entry = {
                    "count_split": count_split,
                    "original": original_text,
                    "translated": original_text  # Use original as translated
                }
                translated_data.append(new_entry)
    else:
        app_logger.info("No missing translations")

    # Sort by count_split
    def _ck(x):
        try:
            return int(x.get("count_split", 0))
        except (TypeError, ValueError):
            return 0   # a non-numeric count_split must not crash post-processing
    sorted_data = sorted(translated_data, key=_ck)

    # This is the post-run rewrite of the result file; the in-memory buffer is
    # now stale, so drop it (nothing reads via the buffer after this point).
    _atomic_write_json(RESULT_SPLIT_JSON_PATH, sorted_data)
    invalidate_results(RESULT_SPLIT_JSON_PATH)

    app_logger.info("Translation results sorted")
    return missing_count_splits