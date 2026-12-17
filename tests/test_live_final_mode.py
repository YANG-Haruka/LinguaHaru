"""Real-time voice 'final' commit mode (slow autoregressive STT like Qwen3-ASR):
partials only preview; the COMPLETE utterance recognition is committed, split
only at sentence ends — no text from half-heard audio, no mid-word cuts."""
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from tests.test_live_stream_race import _page   # real methods, captured commits
from qt_app.live_page import LivePage


def _final_page():
    p, _lp = _page()
    p._final_mode = True
    p._split_sentences = LivePage._split_sentences
    p._split_clause_tail, p._line_end = LivePage._split_clause_tail, LivePage._line_end
    p._age_tr_hold = types.MethodType(LivePage._age_tr_hold, p)
    p._cell, p._SENT_MIN_CELLS = LivePage._cell, LivePage._SENT_MIN_CELLS
    p.interim = []
    p._set_caption_interim = lambda t: p.interim.append(t)
    return p


def test_partials_commit_nothing_final_commits_whole_utterance():
    p = _final_page()
    # Two agreeing partials would commit in stream mode; in final mode they don't.
    p._on_recognized_stream("あのいやえっと一応僕たち一が", "ja", False)
    p._on_recognized_stream("あのいやえっと一応僕たち一が最高って", "ja", False)
    assert p.commits == [] and p.interim[-1].endswith("最高って")
    # The complete recognition corrects it ("一月以降") and is what gets committed.
    p._on_recognized_stream("ああそうですか。あのいやえっと一応僕たち一月以降って言ってたので、"
                            "二層構成だと思いますね。", "ja", True)
    assert p.commits == ["ああそうですか。",
                         "あのいやえっと一応僕たち一月以降って言ってたので、二層構成だと思いますね。"]


def test_unpunctuated_run_is_not_cut_mid_word():
    p = _final_page()
    run = "でえっとやっぱり一つはえっと良くしていくみたいなで機能増やしていくみたいなでえっとそのえっとが画像を入れる"
    p._on_recognized_stream(run, "ja", True)
    assert p.commits == [run]          # stream mode hard-cut this at 88 cells


def test_split_sentences_keeps_decimals_and_latin_spacing():
    s = LivePage._split_sentences
    assert s("The price is 3.5 dollars. OK.") == ["The price is 3.5 dollars. OK."]
    assert s("はい。") == ["はい。"]


def _live_recording(tmp_path, seconds=20):
    """A saved live session whose recording is a WAV (a 440 Hz tone)."""
    import math, wave
    from datetime import datetime
    from core.translation_history import save_live_session
    wav = tmp_path / "rec.wav"
    with wave.open(str(wav), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
        w.writeframes(b"".join(int(8000 * math.sin(i / 16000 * 2 * math.pi * 440)).to_bytes(2, "little", signed=True)
                               for i in range(16000 * seconds)))
    return save_live_session(["[12:00:00] こんにちは"], ["[12:00:00] 你好"], "Auto", "中文", "m", True,
                             str(tmp_path), str(tmp_path), start_time=datetime.now(), audio_path=str(wav))


def test_recording_compressed_and_history_repointed(tmp_path):
    """A live session's WAV becomes a much smaller .ogg; history follows it."""
    from core.optional_modules import ffmpeg_exe
    if not ffmpeg_exe():
        import pytest; pytest.skip("ffmpeg not installed")
    from core.translation_history import compress_live_recording, TranslationHistoryManager
    rec = _live_recording(tmp_path)
    old = rec["log_file_path"]
    wav_size = os.path.getsize(old)                # ~640 KB
    new = compress_live_recording(rec["id"], str(tmp_path))
    assert new and new.endswith(".ogg") and not os.path.exists(old)
    assert os.path.getsize(new) < wav_size / 5
    assert TranslationHistoryManager(log_dir=str(tmp_path)).get_record_by_id(rec["id"])["log_file_path"] == new


def test_leftover_recording_compressed_at_next_start(tmp_path):
    """The app was closed while ffmpeg compressed a recording: ffmpeg finished on
    its own, but the thread that renames its .part and repoints history died
    with the app — WAV + stale .part stay. The next start finishes the job."""
    import glob
    from core.optional_modules import ffmpeg_exe
    if not ffmpeg_exe():
        import pytest; pytest.skip("ffmpeg not installed")
    from core.translation_history import compress_leftover_recordings, TranslationHistoryManager
    rec = _live_recording(tmp_path)
    wav = rec["log_file_path"]
    wav_size = os.path.getsize(wav)
    with open(wav[:-4] + ".ogg.part", "wb") as f:          # the closed app's leftover
        f.write(b"OggS" + b"\0" * 1000)
    compress_leftover_recordings(str(tmp_path))
    new = TranslationHistoryManager(log_dir=str(tmp_path)).get_record_by_id(rec["id"])["log_file_path"]
    assert new == wav[:-4] + ".ogg" and os.path.getsize(new) < wav_size / 5
    assert not os.path.exists(wav) and not glob.glob(str(tmp_path / "*.part"))


def test_failed_compression_never_deletes_a_finished_recording(tmp_path, monkeypatch):
    """Two attempts on one recording (a restart while the closed app's ffmpeg
    still runs, or Qt and its LAN web server both healing): one that fails must
    not delete the .ogg the other finished, once that one removed the WAV."""
    import glob, subprocess
    from core import optional_modules
    from core.translation_history import compress_live_recording, TranslationHistoryManager
    rec = _live_recording(tmp_path, seconds=1)
    wav = rec["log_file_path"]
    ogg = wav[:-4] + ".ogg"
    mgr = TranslationHistoryManager(log_dir=str(tmp_path))

    def other_attempt_wins(cmd, **kw):
        with open(cmd[-1], "wb") as f:                   # our partial output
            f.write(b"OggS")
        with open(ogg, "wb") as f:                       # the other attempt: done,
            f.write(b"finished")
        mgr.add_record({**rec, "log_file_path": ogg})    # history repointed,
        os.remove(wav)                                   # WAV deleted
        raise subprocess.CalledProcessError(1, cmd)      # -> ours fails
    monkeypatch.setattr(optional_modules, "ffmpeg_exe", lambda: "ffmpeg")
    monkeypatch.setattr(subprocess, "run", other_attempt_wins)
    assert compress_live_recording(rec["id"], str(tmp_path)) is None
    assert os.path.exists(ogg) and mgr.get_record_by_id(rec["id"])["log_file_path"] == ogg
    assert not glob.glob(str(tmp_path / "*.part"))


def test_translation_waits_for_a_complete_sentence():
    """Stream mode shows each line at once but translates per COMPLETE sentence:
    a line cut mid-sentence is held and translated with its continuation."""
    import types
    P = LivePage
    page = types.SimpleNamespace(_HOLD_MAX_CHARS=P._HOLD_MAX_CHARS, _line_end=P._line_end,
                                 _join_held=P._join_held, _tr_hold=[], _tr_hold_seen=0,
                                 rows={}, sent=[])
    page._set_out_row = lambda k, t: page.rows.__setitem__(k, t)
    page._start_line_translation = lambda k, s: page.sent.append((k, s))
    for name in ("_queue_translation", "_flush_tr_hold", "_prov_superseded"):
        setattr(page, name, types.MethodType(getattr(P, name), page))
    page._queue_translation("k1", "今回作ったモデルをいろんなシーンに")
    assert page.sent == [] and page.rows["k1"] == "…"
    page._queue_translation("k2", "対応させていくのかっていう方法もありますし。")
    assert page.sent == [("k2", "今回作ったモデルをいろんなシーンに対応させていくのかっていう方法もありますし。")]
    assert page.rows["k1"] == "↓"
    page._queue_translation("k3", "the meeting starts")
    page._queue_translation("k4", "at nine")
    page._flush_tr_hold()                         # the silence reached the full hang
    assert page.sent[-1] == ("k4", "the meeting starts at nine")
    page._queue_translation("k5", "最後の話")
    page._flush_tr_hold()                                          # stop
    assert page.sent[-1] == ("k5", "最後の話")
    # The STT ends ITS audio with "。" even mid-sentence (real meeting cuts):
    # a particle / te-form / filler ending is still unfinished -> held.
    page.sent.clear()
    page._queue_translation("k6", "ちなみにそこってあの。")
    page._queue_translation("k7", "前にいただいた資料の中で。")
    assert page.sent == [] and page.rows["k7"] == "…"
    page._queue_translation("k8", "十月十日って書いてありました。")
    assert page.sent == [("k8", "ちなみにそこってあの。前にいただいた資料の中で。十月十日って書いてありました。")]
    for k, s in (("k9", "それで大丈夫です。"), ("k10", "わかりました。"), ("k11", "どうしますか？"),
                 ("k12", "これは決まっていない。"), ("k13", "那我们明天再聊吧。")):
        page._queue_translation(k, s)              # real sentence ends translate alone
        assert page.sent[-1] == (k, s), s
    # A trailing filler is a fast speaker running on, not an unfinished line
    # (the top cause of 20 s+ holds in a real meeting): judge what precedes it.
    page._queue_translation("k14", "要件はもう決まっていますけど、えっと。")
    assert page.sent[-1] == ("k14", "要件はもう決まっていますけど、えっと。")
    page._queue_translation("k15", "山川自動車からのえっと。")   # "からの" still dangles
    assert page.sent[-1][0] == "k14" and page.rows["k15"] == "…"
    # Stream mode has no segments: a held line waits for at most two more lines.
    page._queue_translation("k16", "その秘密保持のレベルと")
    assert page.sent[-1][0] == "k14"
    page._queue_translation("k17", "ノースリンクスとの")
    assert page.sent[-1] == ("k17", "山川自動車からのえっと。その秘密保持のレベルとノースリンクスとの")
    # Final mode waits for the next SEGMENT instead (_age_tr_hold), not a line count.
    page._final_mode = True
    for k, s in (("k18", "その秘密保持のレベルと"), ("k19", "ノースリンクスとの"), ("k20", "山川自動車からの")):
        page._queue_translation(k, s)
    assert page.sent[-1][0] == "k17" and len(page._tr_hold) == 3


def test_translate_prompt_never_says_from_auto():
    """A provisional caption went out as "from auto to zh" and DeepSeek turned
    Japanese into ENGLISH: an unknown source names only the target."""
    from core.llm.llm_wrapper import _simple_messages
    auto = _simple_messages("確かにちょっと今ふわっとしてる", "auto", "zh")[0]["content"]
    assert "from auto" not in auto and "into 中文 (zh)" in auto
    assert "from ja to zh" in _simple_messages("こんにちは", "ja", "zh")[0]["content"]


def test_line_end_reads_the_last_words_not_the_stt_full_stop():
    """The STT ends every segment with "。" — even mid-sentence — so how a line
    ends is read from its last words (twin of web lineEnd, tests/web_live_hold.mjs)."""
    cases = {
        "それで大丈夫です。": "S", "どうしますか？": "S", "わかりました。": "S",
        "要件はもう決まっていますけど、えっと。": "C",     # the trailing filler is dropped
        "そちらで対応していただいて。": "C",                 # te-form: a whole clause
        "今日追加でいきなり来たんですが。": "C",
        "前にいただいた資料の中で。": "M",                   # particle: mid-phrase
        "山川自動車からのえっと。": "M",
        "ちなみにそこって。": "M",                          # topic って, not te-form
        "今後のビックピクチャーをあのちゃんとこう。": "M",     # こう = "like this", the verb is next
        "じゃあそれをどう。": "M",
        "じゃあ行こう。": "S",                              # 行こう (let's go) is a sentence
        "一応ご留意。": "N",                                # bare noun: cut off
        "the meeting starts at the.": "M", "We can decide it later.": "S",
        "那我们明天再聊吧。": "S", "我觉得这个方案": "M",
        "えっとあの。": "F",
    }
    for s, want in cases.items():
        assert LivePage._line_end(s) == want, (s, LivePage._line_end(s), want)


def test_split_clause_tail_translates_up_to_the_last_clause_end():
    s = LivePage._split_clause_tail
    assert s(["はい。", "お知らせがあるかもしれないですけど、えっと山川自動車からの。"]) == \
        ["はい。", "お知らせがあるかもしれないですけど、", "えっと山川自動車からの。"]
    assert s(["決まっています、はい。"]) == ["決まっています、はい。"]            # finished: as is
    assert s(["山川自動車からコピーに対しての、"]) == ["山川自動車からコピーに対しての、"]  # no clause end


def _translating_page():
    """Final-mode page with the REAL commit -> hold -> translate path; records
    what would be sent to the LLM."""
    import types
    P = LivePage
    p = _final_page()
    for name in ("_commit_stream_sentence", "_queue_translation", "_age_tr_hold", "_flush_tr_hold",
                 "_request_provisional", "_on_provisional", "_final_replaces_provisional",
                 "_on_translated_stream", "_pending_text", "_show_provisional", "_prov_superseded"):
        setattr(p, name, types.MethodType(getattr(P, name), p))
    for name in ("_split_clause_tail", "_line_end", "_join_held", "_HOLD_MAX_CHARS",
                 "_TAIL_ENDINGS", "_BACKCHANNELS", "_SENT_END", "_PROV_MIN_GROWTH"):
        setattr(p, name, getattr(P, name))
    p._ctx_history, p._held, p._out_rows, p._tr_hold, p._tr_hold_seen = [], "", [], [], 0
    p._prov_seq, p._prov_text, p._prov_busy, p._prov_dirty = 0, "", False, False
    p._prov_flush, p._prov_shown_seq, p._last_lang = None, 0, "auto"
    p._session_tokens = 0
    p.input_text = None
    p._append_line = lambda pane, line: None
    p._draw_out_row = lambda i: None
    p.rows, p.sent, p.prov_asked, p.live_dst = {}, [], [], []
    p._set_out_row = lambda k, t: p.rows.__setitem__(k, t)
    p._start_line_translation = lambda k, s: (p.sent.append(s), p._ctx_history.append(s))
    p._start_provisional = lambda seq, s: p.prov_asked.append((seq, s))
    p._caption_bar = types.SimpleNamespace(
        set_source=lambda s, k=None: None, set_translated=lambda t, k=None: None,
        set_interim_translation=lambda t: p.live_dst.append(t))
    return p


def test_live_preview_keeps_moving_and_stays_until_its_final():
    """Final mode: previews run in their own lane (one shared queue froze the dim
    line for every final's ~3 s decode); a cut segment's preview stays on screen
    until its final recognition replaces it; a late preview of a segment that was
    already cut is not shown as the new one."""
    p, lp = _page()
    p._final_mode, p._preview_model = True, "sensevoice-small"
    shown = []
    p._set_caption_interim = lambda t: shown.append(t)
    p._request_provisional = lambda: None
    p._split_sentences = LivePage._split_sentences
    p._split_clause_tail, p._line_end = LivePage._split_clause_tail, LivePage._line_end
    p._age_tr_hold = lambda: None
    started = []
    class _W:                                         # records which lane each request took
        def __init__(self, pcm, rate, is_final, **kw):
            started.append((pcm, is_final, kw.get("model_id")))
            self.done = types.SimpleNamespace(connect=lambda f: None)
            self.finished = types.SimpleNamespace(connect=lambda f: None)
        def start(self):
            pass
    lp.LiveRecognizeWorker = _W
    p._dispatch_recognize(b"seg1-partial", False)
    p._on_preview(0, "えっと今日の議題は")
    assert shown[-1] == "えっと今日の議題は"
    p._dispatch_recognize(b"seg1", True)              # segment 1 cut -> its final is out,
    # and the preview model hears it once more, whole (the translator's second opinion)
    assert started[-2:] == [(b"seg1", False, "sensevoice-small"), (b"seg1", True, None)] and p._recog_busy
    p._dispatch_recognize(b"seg2-partial", False)     # the next preview is next in its own lane ...
    p._on_preview(0, "えっと今日の議題は三つ")          # seg 1 heard whole: replaces its last partial
    assert started[-1] == (b"seg2-partial", False, "sensevoice-small")   # ... beside the final
    p._on_preview(1, "まず")
    assert shown[-1] == "えっと今日の議題は三つまず"      # seg 1's preview stays until its final
    p._dispatch_recognize(b"seg2", True)              # cut while seg 1's final is out: queued
    p._on_preview(2, "それから")
    p._on_recognized_stream("えっと今日の議題は三つあります。", "ja", True)
    assert p.commits == ["えっと今日の議題は三つあります。"] and shown[-1] == "まずそれから"
    # The queued final then starts — counted once, when the VAD cut it (counting
    # it again piled stale previews into the live line).
    assert started[-1] == (b"seg2", True, None)
    assert p._seg_seq == 2 and p._pending_preview == ["まず"] and p._preview_text == "それから"


def test_one_live_translation_of_everything_pending():
    """Held lines + what is still being said get ONE provisional translation,
    refreshed as speech goes on (one request at a time, after a few new chars);
    the whole sentence's translation replaces it; a provisional result that
    comes back after that is stale. Never asked from "auto"."""
    p = _translating_page()
    p._preview_model = "sensevoice-small"
    p._seg_seq, p._pending_preview, p._preview_text = 1, ["山川自動車からコピーに対しての"], "機密保持"
    p._on_recognized_stream("山川自動車からコピーに対してのその秘密保持のレベルと、えっとノースリンクスとの", "ja", True)
    assert p.sent == [] and p._last_lang == "ja"
    seq, text = p.prov_asked[-1]
    assert text == "山川自動車からコピーに対してのその秘密保持のレベルと、えっとノースリンクスとの機密保持"
    p._preview_text = "機密保持NDA"                    # +3 chars, and one request is out anyway
    p._request_provisional()
    assert len(p.prov_asked) == 1
    p._preview_text = "機密保持NDAを巻き直しています"    # more speech while it's out -> asked again later
    p._request_provisional()
    assert len(p.prov_asked) == 1 and p._prov_dirty
    p._on_provisional(seq, "来自山川汽车……与NorthLinx的保密", 30)
    assert p.live_dst[-1] == "来自山川汽车……与NorthLinx的保密" and len(p.prov_asked) == 2
    seq2 = p.prov_asked[-1][0]
    # The next segment completes the sentence: one whole translation; the request
    # still out covered those lines -> stale; the shown one stays until the final.
    p._pending_preview, p._preview_text = ["機密保持NDAを巻き直しています"], ""
    p._on_recognized_stream("機密保持NDAを巻き直しています。", "ja", True)
    assert len(p.sent) == 1 and p.live_dst[-1] == "来自山川汽车……与NorthLinx的保密"
    p._on_provisional(seq2, "late", 5)
    assert p.live_dst[-1] == "来自山川汽车……与NorthLinx的保密"
    key2 = p._out_rows[1][0]
    p._on_translated_stream(key2, "整句译文", 50)
    assert p.live_dst[-1] == ""                           # nothing else pending: line cleared
    assert p._session_tokens == 85                        # provisional calls cost too


def test_held_line_waits_for_the_next_segment_not_a_clock():
    """A sentence longer than one segment (a fast speaker, 10 s+ without a pause)
    is translated whole: its first part waits for the next segment however long
    that takes. Two segments without any sentence/clause end -> sent anyway; a
    segment cut after a clause end sends the clause at once, only the tail waits."""
    p = _translating_page()
    p._on_recognized_stream("山川自動車からコピーに対してのその秘密保持のレベルと、えっとノースリンクスとの", "ja", True)
    assert p.sent == []
    p._on_recognized_stream("機密保持NDAを巻き直しています。", "ja", True)
    assert p.sent == ["山川自動車からコピーに対してのその秘密保持のレベルと、えっとノースリンクスとの"
                      "機密保持NDAを巻き直しています。"]
    p.sent.clear()
    p._on_recognized_stream("その秘密保持のレベルと", "ja", True)
    assert p.sent == []
    p._on_recognized_stream("ノースリンクスとの", "ja", True)
    assert p.sent == ["その秘密保持のレベルとノースリンクスとの"]
    p.sent.clear()
    p._on_recognized_stream("お知らせがあるかもしれないですけど、えっと山川自動車からのえっと。", "ja", True)
    assert p.sent == ["お知らせがあるかもしれないですけど、"]
    p._on_recognized_stream("案件である。", "ja", True)
    assert p.sent[-1] == "えっと山川自動車からのえっと。案件である。"


def test_live_default_model_follows_hardware_without_surprise_downloads(monkeypatch):
    """Never-picked real-time model: Qwen3-ASR 1.7B where it keeps up (MLX, or an
    NVIDIA GPU >= 8 GB with CUDA torch), else SenseVoice — and an install that
    already has SenseVoice but not Qwen keeps SenseVoice (no 4.7 GB download)."""
    from core import model_store
    from core.pipelines import video_translation_pipeline as v
    monkeypatch.setattr(v, "_mlx_qwen_ok", lambda: False)
    disk = {}
    monkeypatch.setattr(model_store, "find_model_dirs", lambda subs: dict(disk))

    def pick(hw, on_disk):
        v._live_default.update(t=-1e9, id=None, hw=hw)
        disk.clear(); disk.update({k: ["x"] for k in on_disk})
        return v.live_stt_default()
    assert pick(True, []) == "qwen3-asr-1.7b"                       # fresh install
    assert pick(True, ["qwen3-asr-1.7b", "sensevoicesmall"]) == "qwen3-asr-1.7b"
    assert pick(True, ["sensevoicesmall"]) == "sensevoice-small"     # keep, no download
    assert pick(False, []) == "sensevoice-small"                     # CPU / small GPU
    from core import sysmon
    import importlib.metadata
    monkeypatch.setattr(importlib.metadata, "version", lambda _p: "2.7.0+cu126")
    monkeypatch.setattr(sysmon, "_gpu_mem", lambda: (100, 8188))
    assert v._live_qwen_hw_ok()
    monkeypatch.setattr(sysmon, "_gpu_mem", lambda: (100, 6144))
    assert not v._live_qwen_hw_ok()                                  # 6 GB card
    monkeypatch.setattr(sysmon, "_gpu_mem", lambda: (100, 24564))
    monkeypatch.setattr(importlib.metadata, "version", lambda _p: "2.7.0+cpu")
    assert not v._live_qwen_hw_ok()                                  # CPU torch build
    v._live_default.update(t=-1e9, id=None, hw=None)


def test_a_sentence_sent_at_once_drops_the_provisional_request_still_out():
    """The preview of a segment had a provisional request out; its final came as
    a complete sentence (nothing held) and went straight to translation. The
    late provisional reply used to be shown — a second, dim translation under
    the final one for the whole pause."""
    p = _translating_page()
    p._preview_model = "sensevoice-small"
    p._seg_seq, p._preview_text = 0, "それで大丈夫です"
    p._request_provisional()
    seq, _ = p.prov_asked[-1]
    p._pending_preview, p._preview_text, p._seg_seq = ["それで大丈夫です"], "", 1      # the VAD cut it
    p._on_recognized_stream("それで大丈夫です。", "ja", True)
    assert p.sent == ["それで大丈夫です。"] and not p._pending_text()
    p._on_provisional(seq, "这样就可以了", 9)                # comes back late
    assert p.live_dst[-1:] != ["这样就可以了"] and not p._prov_busy
    # ... and one that was already on screen goes when that translation lands
    p = _translating_page()
    p._preview_model = "sensevoice-small"
    p._seg_seq, p._preview_text = 0, "それで大丈夫です"
    p._request_provisional()
    p._on_provisional(p.prov_asked[-1][0], "这样就可以了", 9)
    assert p.live_dst[-1] == "这样就可以了"
    p._pending_preview, p._preview_text, p._seg_seq = ["それで大丈夫です"], "", 1
    p._on_recognized_stream("それで大丈夫です。", "ja", True)
    assert p.live_dst[-1] == "这样就可以了"                   # no blank gap while the final is out
    p._on_translated_stream(p._out_rows[-1][0], "这样没问题。", 20)
    assert p.live_dst[-1] == ""


def test_provisional_of_a_finished_sentence_does_not_outlive_an_older_flush():
    """Held lines were sent whole (their translation still out); the speaker went
    on, that preview got a provisional translation, and then came back as a
    complete sentence. Its provisional translation stayed on screen until the
    next speech: the older flush kept it alive and then would not clear it."""
    p = _translating_page()
    p._preview_model = "sensevoice-small"
    p._on_recognized_stream("その秘密保持のレベルと", "ja", True)                    # held
    p._on_recognized_stream("ノースリンクスとの機密保持を巻き直しています。", "ja", True)   # completes it: flush
    key1 = p._out_rows[-1][0]
    p._preview_text = "来週の会議で決めましょう"                                  # goes on speaking
    p._request_provisional()
    p._on_provisional(p.prov_asked[-1][0], "下周的会议上决定吧", 9)
    assert p.live_dst[-1] == "下周的会议上决定吧"
    p._pending_preview, p._preview_text, p._seg_seq = ["来週の会議で決めましょう"], "", p._seg_seq + 1
    p._on_recognized_stream("来週の会議で決めましょう。", "ja", True)              # sent at once
    key2 = p._out_rows[-1][0]
    p._on_translated_stream(key1, "正在重新签订保密协议。", 30)
    p._on_translated_stream(key2, "下周的会议上决定吧。", 20)
    assert p.live_dst[-1] == "" and not p._pending_text()


def test_an_empty_segment_takes_its_provisional_translation_with_it():
    """A preview that led to nothing (noise, a dropped hallucination): the request
    still out is for text that is gone, and so is what is on screen."""
    p = _translating_page()
    p._preview_model = "sensevoice-small"
    p._seg_seq, p._preview_text = 0, "ご視聴ありがとうございました"
    p._request_provisional()
    seq, _ = p.prov_asked[-1]
    p._pending_preview, p._preview_text, p._seg_seq = ["ご視聴ありがとうございました"], "", 1
    p._on_recognized_stream("", "ja", True)
    p._on_provisional(seq, "感谢收看", 9)
    assert "感谢收看" not in p.live_dst and not p._prov_busy


def test_the_page_shows_the_live_lines_without_the_caption_bar():
    """The provisional translation (about 2300 requests an hour) was only drawn
    in the floating caption bar: with the bar closed it was paid for and shown
    nowhere. The page has its own two dim lines (twin of the web page)."""
    import types
    P = LivePage
    p = types.SimpleNamespace(_caption_bar=None)
    texts = {}
    for name in ("interim_label", "prov_label"):
        setattr(p, name, types.SimpleNamespace(setText=lambda t, n=name: texts.__setitem__(n, t)))
    P._show_provisional(p, "下周的会议上决定吧", 3)
    P._set_caption_interim(p, "来週の会議で決めましょう")
    assert texts == {"prov_label": "下周的会议上决定吧", "interim_label": "来週の会議で決めましょう"}
    assert p._prov_shown_seq == 3
    P._show_provisional(p, "")
    assert texts["prov_label"] == "" and p._prov_shown_seq == 0


def test_the_preview_models_text_goes_with_the_lines_of_its_segment():
    """Final mode with a preview model: what the preview model heard in a segment
    is the second opinion for every line of that segment; a sentence put together
    from two segments gets both, once each; nothing in stream mode."""
    p = _translating_page()
    p._preview_model = "sensevoice-small"
    sent = []
    p._start_line_translation = lambda k, s: sent.append((s, p._line_alt.pop(k, "")))
    p._seg_seq, p._pending_preview = 1, ["それで大丈夫です 資料は昨日送りました"]
    p._on_recognized_stream("それで大丈夫です。資料は昨日送りました。", "ja", True)
    assert sent == [("それで大丈夫です。", "それで大丈夫です 資料は昨日送りました"),
                    ("資料は昨日送りました。", "それで大丈夫です 資料は昨日送りました")]
    sent.clear()
    p._seg_seq, p._pending_preview = 2, ["その秘密保持のレベルと"]
    p._on_recognized_stream("その秘密ほじのレベルと", "ja", True)                 # held
    p._seg_seq, p._pending_preview = 3, ["ノースリンクスとの機密保持を巻き直しています"]
    p._on_recognized_stream("ノースリンクスとの機密保持を巻き直しています。", "ja", True)
    assert sent == [("その秘密ほじのレベルとノースリンクスとの機密保持を巻き直しています。",
                     "その秘密保持のレベルとノースリンクスとの機密保持を巻き直しています")]
    assert p._line_alt == {} and p._seg_alt == ""
    # stream mode / no preview model: the line is all there is
    p = _translating_page()
    sent = []
    p._start_line_translation = lambda k, s: sent.append((s, p.__dict__.get("_line_alt", {}).pop(k, "")))
    p._pending_preview = ["x"]
    p._on_recognized_stream("それで大丈夫です。", "ja", True)
    assert sent == [("それで大丈夫です。", "")]


def test_a_cut_segment_is_heard_once_more_whole():
    """At the cut the preview model gets the whole segment: its text replaces the
    segment's last partial preview (on screen, and as the second opinion) even
    though the next segment has started; a result for a segment whose final has
    already been processed is dropped."""
    p, lp = _page()
    p._final_mode, p._preview_model = True, "sensevoice-small"
    shown = []
    p._set_caption_interim = lambda t: shown.append(t)
    p._request_provisional = lambda: None
    previews = []
    p._dispatch_preview = lambda pcm, seg: previews.append((len(pcm), seg))
    p._preview_text = "資料は昨日"
    LivePage._dispatch_recognize(p, bytes(64000), True)            # the VAD cut segment 0
    assert previews == [(64000, 0)] and p._pending_preview == ["資料は昨日"] and p._seg_seq == 1
    p._preview_text = "来週"
    LivePage._on_preview(p, 0, "資料は昨日送りました")                # segment 0, heard whole
    assert p._pending_preview == ["資料は昨日送りました"] and p._preview_text == "来週"
    assert shown[-1] == "資料は昨日送りました来週"
    p._pending_preview.pop(0)                                      # its final was processed
    LivePage._on_preview(p, 0, "late")
    assert p._pending_preview == [] and p._preview_text == "来週"


# --- a session is saved while it runs, not only when it stops ---------------------------
def _records(tmp_path):
    from core.translation_history import TranslationHistoryManager
    return TranslationHistoryManager(log_dir=str(tmp_path)).get_all_records(file_type="realtime")


def test_a_running_session_is_saved_into_one_record_and_one_file(tmp_path, monkeypatch):
    """Saved only at its stop, a three-hour meeting was gone with an app that
    died. Every save of a session rewrites the same file and the same record."""
    from datetime import datetime
    from core.translation_history import save_live_session, TranslationHistoryManager
    d, start = str(tmp_path), datetime(2026, 11, 12, 17, 31, 39)
    save = lambda src, dst, sid="0123456789ab", **k: save_live_session(
        src, dst, "Auto", "中文", "m", True, d, d, start_time=start, session_id=sid, **k)
    r1 = save(["[17:32:00] こんにちは"], ["[17:32:00] 你好"])
    r2 = save(["[17:32:00] こんにちは", "[17:33:00] 早瀬です"], ["[17:32:00] 你好", "[17:33:00] 我是早濑"], total_tokens=9)
    assert r1["id"] == r2["id"] == "0123456789ab" and len(_records(tmp_path)) == 1
    sess = os.path.join(d, "2026-11-12", "realtime_20261112_173139")     # one folder per day, one per session
    assert sorted(f for f in os.listdir(sess) if f.endswith((".txt", ".tmp"))) == ["realtime_20261112_173139.txt"]
    text = open(r2["output_file_path"], encoding="utf-8").read()
    assert "早瀬です" in text and "我是早濑" in text and _records(tmp_path)[0]["total_tokens"] == 9
    # the stop: the recording, named after the start too, joins the same record
    wav = os.path.join(sess, "realtime_20261112_173139.wav")
    open(wav, "wb").write(b"RIFF")
    r3 = save(["[17:32:00] こんにちは"], ["[17:32:00] 你好"], audio_path=wav)
    assert r3["id"] == r1["id"] and r3["log_file_path"] == wav and len(_records(tmp_path)) == 1
    # an id that is not a live session's own is not taken: never another record overwritten
    mgr = TranslationHistoryManager(log_dir=d)
    other = dict(r1, id="aaaaaaaaaaaa", file_type="docx", input_file="a.docx")
    mgr.add_record(other)
    for bad in ("aaaaaaaaaaaa", "../../x", "XYZ"):
        assert save(["[17:40:00] x"], [], sid=bad)["id"] != bad
    # the start is the first save's, whatever a later one says (the web page gives none):
    # still the one file
    later = save_live_session(["[17:41:00] x"], [], "Auto", "中文", "m", True, d, d, session_id="0123456789ab")
    assert later["id"] == "0123456789ab" and later["output_file_path"].endswith("realtime_20261112_173139.txt")
    assert later["start_time"] == start.isoformat() and later["duration_seconds"] > 0
    # a file another program holds open cannot be swapped on Windows: the record keeps the last good save
    import core.translation_history as th
    real = os.replace
    monkeypatch.setattr(th.os, "replace", lambda a, b: (_ for _ in ()).throw(PermissionError(5, "in use")))
    held = save(["[17:42:00] y"], [])
    monkeypatch.setattr(th.os, "replace", real)
    assert held["output_file_path"] == later["output_file_path"] and os.path.isfile(held["output_file_path"])
    assert not [f for f in os.listdir(sess) if f.endswith(".tmp")]
    assert mgr.get_record_by_id("aaaaaaaaaaaa")["file_type"] == "docx"


def test_a_recording_left_by_a_dead_session_joins_its_record(tmp_path, monkeypatch):
    """The app died: the record is the last save made while the session ran
    (no recording yet), the WAV lies beside the transcript."""
    from datetime import datetime
    import core.translation_history as th
    d, start = str(tmp_path), datetime(2026, 11, 12, 17, 31, 39)
    rec = th.save_live_session(["[17:32:00] こんにちは"], ["[17:32:00] 你好"], "Auto", "中文", "m", True, d, d,
                               start_time=start, session_id="0123456789ab")
    wav = tmp_path / "2026-11-12" / "realtime_20261112_173139" / "realtime_20261112_173139.wav"
    wav.write_bytes(b"RIFF")
    seen = []
    monkeypatch.setattr(th, "compress_live_recording", lambda rid, log: seen.append(rid))
    th.compress_leftover_recordings(d)                 # written just now: a session that is running
    assert seen == [] and not _records(tmp_path)[0]["log_file_path"]
    os.utime(wav, (0, 0))
    th.compress_leftover_recordings(d)
    assert seen == [rec["id"]] and _records(tmp_path)[0]["log_file_path"] == str(wav)


def test_qt_saves_every_minute_and_once_more_at_the_stop(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    import qt_app.live_page as lp
    import qt_app.thanks as thanks
    d = str(tmp_path)
    monkeypatch.setattr(lp.backend, "get_custom_paths", lambda *a, **k: (d, d, d))
    monkeypatch.setattr(lp.backend, "history_dir", lambda *a, **k: d)
    shown = []
    monkeypatch.setattr(thanks, "show_thanks", lambda *a, **k: shown.append(1))
    page = lp.LivePage(lang="zh")
    page.save_rec_cb.setChecked(False)
    page._start_recording()                            # a session starts
    assert page._autosave_timer.isActive() and page._autosave_timer.interval() == 60000
    page._source = object()                            # listening
    page._autosave()
    assert _records(tmp_path) == []                    # nothing said yet
    page.input_text.setPlainText("[17:32:00] こんにちは")
    page.output_text.setPlainText("[17:32:00] 你好")
    page._autosave()
    rec = _records(tmp_path)[0]
    assert "こんにちは" in open(rec["output_file_path"], encoding="utf-8").read() and shown == []
    stamp = os.path.getmtime(rec["output_file_path"])
    os.utime(rec["output_file_path"], (stamp - 100, stamp - 100))
    page._autosave()                                   # nothing new: not written again
    assert os.path.getmtime(rec["output_file_path"]) == stamp - 100
    page.input_text.setPlainText("[17:32:00] こんにちは" + chr(10) + "[17:33:00] 早瀬です")
    page._save_live_history("")                        # the stop
    recs = _records(tmp_path)
    assert len(recs) == 1 and recs[0]["id"] == rec["id"] and shown == [1]
    assert "早瀬です" in open(recs[0]["output_file_path"], encoding="utf-8").read()
    assert len([f for _r, _d, fs in os.walk(d) for f in fs if f.endswith(".txt")]) == 1
    page._source = None
    first = page._session_id
    page._start_recording()                            # the next session is another record
    assert page._session_id != first
    page._autosave_timer.stop()


def test_web_saves_a_running_session_into_one_record(tmp_path, monkeypatch):
    import time
    import pytest
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    from webapp import server
    d = str(tmp_path)
    monkeypatch.setattr(server.sessions, "session_paths", lambda sid: (d, d, d))
    monkeypatch.setattr(server, "history_log_dir", lambda sid: d)
    monkeypatch.setattr(server, "server_mode_on", lambda: False)
    monkeypatch.setattr(server, "_feature_hidden", lambda name: False)
    client = TestClient(server.app)
    body = {"source_lines": ["[17:32:00] hello"], "translated_lines": ["[17:32:00] 你好"], "dst_display": "中文",
            "session": "0123456789ab", "started": int(time.time() * 1000) + 3 * 86400000}   # its clock is not asked
    assert client.post("/api/live-save-history", json=body).json()["saved"]
    body["source_lines"].append("[17:33:00] this is Hayase")
    assert client.post("/api/live-save-history", json=body).json()["saved"]
    recs = _records(tmp_path)
    assert len(recs) == 1 and recs[0]["id"] == "0123456789ab"
    assert "Hayase" in open(recs[0]["output_file_path"], encoding="utf-8").read()
    assert recs[0]["duration_seconds"] >= 0
    # no id, or not a string: a record of its own, as before
    for odd in (None, ["0123456789ab"], 7):
        assert client.post("/api/live-save-history", json=dict(body, session=odd)).json()["saved"]
    assert len(_records(tmp_path)) == 4


def test_qt_the_stop_waits_for_the_last_translation(tmp_path, monkeypatch):
    """A line held for its sentence's end is sent when the session stops; its
    translation comes back as a queued call to the thread that is busy stopping,
    so it used to arrive after the save: the transcript had the line without it."""
    import time
    from PySide6.QtCore import QThread, Signal
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    import qt_app.live_page as lp
    import qt_app.thanks as thanks
    d = str(tmp_path)
    monkeypatch.setattr(lp.backend, "get_custom_paths", lambda *a, **k: (d, d, d))
    monkeypatch.setattr(lp.backend, "history_dir", lambda *a, **k: d)
    monkeypatch.setattr(lp.backend, "set_config", lambda *a, **k: None)
    real = lp.backend.get_config
    monkeypatch.setattr(lp.backend, "get_config",
                        lambda key, default=None: False if key == "live_stream_translation" else real(key, default))
    monkeypatch.setattr(thanks, "show_thanks", lambda *a, **k: None)

    class SlowTr(QThread):
        done = Signal(str, str, int)

        def __init__(self, key, source, *a, **k):
            super().__init__()
            self._key, self._source = key, source

        def run(self):
            time.sleep(0.4)
            self.done.emit(self._key, "译：" + self._source, 5)
    monkeypatch.setattr(lp, "LiveTranslateWorker", SlowTr)
    page = lp.LivePage(lang="zh")
    monkeypatch.setattr(page, "_llm_target", lambda: (True, "m", "key", "zh"))
    page.save_rec_cb.setChecked(False)
    page.extract_cb.setChecked(False)
    page._session_tokens, page._stream_text, page._out_rows = 0, {}, []
    page._reset_vad()
    page._start_recording()
    page._source = type("Mic", (), {"stop": lambda self: None})()       # listening
    page._commit_stream_sentence("来週の水曜日までに資料を")   # mid-sentence: held
    assert page._tr_hold and page._out_rows[-1][1] == "…"
    fed = []
    monkeypatch.setattr(page, "_vad_step", lambda *a: fed.append(1))
    page._stopping = True
    page._vad_feed(bytes(lp._VAD_FRAME * 2))            # audio that arrives during a stop is not taken
    page._stopping = False
    assert fed == []
    page.on_stop()
    rec = _records(tmp_path)[0]
    text = open(rec["output_file_path"], encoding="utf-8").read()
    assert "来週の水曜日までに資料を" in text and "译：来週の水曜日までに資料を" in text, text
    assert rec["total_tokens"] == 5 and not page._stopping and not page._is_listening()
    assert not [w for w in page._local_workers if w.isRunning()]
