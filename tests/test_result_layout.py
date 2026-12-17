"""result/ holds one folder per day and one per run inside it, the picked
glossary's name first ("MMC-…"); everything used to pile up in result/ itself."""
import os
import sys
import time
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import backend, retention

START = datetime(2026, 12, 17, 16, 1, 18)


def _glossaries(monkeypatch):
    monkeypatch.setattr(backend, "get_glossary_files", lambda: ["Default", "MMC"])


def test_run_folder_by_day_then_run_with_the_glossary_first(monkeypatch):
    _glossaries(monkeypatch)
    j = os.path.join
    assert backend.run_folder("MMC", start=START) == j("2026-12-17", "MMC-16-01-18")
    assert backend.run_folder("MMC", "1a2b3c", START) == j("2026-12-17", "MMC-16-01-18_1a2b3c")
    # the default glossary adds nothing; a name not in the list never reaches a path
    for g in ("Default", None, "", "../x", "Other"):
        assert backend.run_folder(g, start=START) == j("2026-12-17", "16-01-18")


def test_live_session_gets_its_own_folder_named_after_the_glossary(tmp_path, monkeypatch):
    _glossaries(monkeypatch)
    from core.translation_history import save_live_session
    d = str(tmp_path)
    save = lambda src, glossary, **k: save_live_session(
        src, [], "Auto", "中文", "m", True, d, d, start_time=START,
        session_id="0123456789ab", glossary=glossary, **k)
    rec = save(["[16:02:00] こんにちは"], "MMC")
    stem = os.path.join(d, "2026-12-17", "MMC-realtime_20261217_160118", "MMC-realtime_20261217_160118")
    assert rec["output_file_path"] == stem + ".txt" and os.path.isfile(stem + ".txt")
    # a later save stays in the same file, even with another glossary picked since
    wav = stem + ".wav"
    open(wav, "wb").write(b"RIFF")
    rec = save(["[16:02:00] こんにちは", "[16:03:00] x"], "Default", audio_path=wav)
    assert rec["output_file_path"] == stem + ".txt" and rec["log_file_path"] == wav
    assert os.listdir(d) == ["2026-12-17"] or set(os.listdir(d)) <= {"2026-12-17", "translation_history.db"}


def _old(path, mb=1, age_h=48):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(b"\0" * int(mb * 1024 * 1024))
    t = time.time() - age_h * 3600
    os.utime(path, (t, t))
    os.utime(os.path.dirname(path), (t, t))


def test_size_cap_removes_old_runs_inside_day_folders_only(tmp_path):
    d = str(tmp_path)
    j = os.path.join
    for name in ("09-00-00", "MMC-10-00-00", "11-00-00_1a2b3c"):
        _old(j(d, "2026-12-01", name, "out.docx"), 2, age_h=400)
    _old(j(d, "2026-12-01", "MMC-realtime_20261201_080000", "MMC-realtime_20261201_080000.ogg"), 2, age_h=400)
    _old(j(d, "notes-12-00-00", "mine.txt"), 2, age_h=400)               # the user's own folder at the top: never a run
    for name in ("12-00-00", "13-00-00", "14-00-00"):
        _old(j(d, "2026-12-16", name, "out.docx"), 0.1, age_h=30)
    retention.prune_results(d, max_size_mb=1, keep_newest=3)
    left = sorted(os.path.relpath(j(r, f), d).replace(os.sep, "/") for r, _ds, fs in os.walk(d) for f in fs)
    assert "2026-12-01/MMC-realtime_20261201_080000/MMC-realtime_20261201_080000.ogg" in left
    assert "notes-12-00-00/mine.txt" in left
    assert not [p for p in left if p.startswith("2026-12-01/") and p.endswith("out.docx")]
    assert [p for p in left if p.startswith("2026-12-16/")] == [
        "2026-12-16/12-00-00/out.docx", "2026-12-16/13-00-00/out.docx", "2026-12-16/14-00-00/out.docx"]


def test_empty_day_folder_goes_with_its_last_run(tmp_path):
    d = str(tmp_path)
    _old(os.path.join(d, "2026-12-01", "09-00-00", "out.docx"), 2, age_h=400)
    for name in ("12-00-00", "13-00-00", "14-00-00"):
        _old(os.path.join(d, "2026-12-16", name, "out.docx"), 0.1, age_h=30)
    retention.prune_results(d, max_size_mb=1, keep_newest=3)
    assert sorted(os.listdir(d)) == ["2026-12-16"]


def test_temp_sweep_looks_inside_day_folders(tmp_path):
    d = str(tmp_path)
    j = os.path.join
    _old(j(d, "2026-12-01", "09-00-00", "a.bin"), 2, age_h=400)
    _old(j(d, "2026-12-01", "10-00-00", "b.bin"), 2, age_h=400)
    keep = j(d, "2026-12-01", "10-00-00")
    retention.prune_temp(d, max_size_mb=1, keep_newest=0, protect=[retention._norm(keep)])
    # one run removed, the protected run in the same day folder kept (not the whole day at once)
    assert sorted(os.listdir(j(d, "2026-12-01"))) == ["10-00-00"]


def test_batch_zip_goes_into_the_runs_folder(tmp_path):
    run = tmp_path / "2026-12-17" / "16-01-18"
    outs = []
    for sub in ("0", "1"):                       # same-named files of one run are nested one deeper
        (run / sub).mkdir(parents=True)
        p = run / sub / "a_en2zh.docx"
        p.write_bytes(b"x")
        outs.append(str(p))
    z = backend.zip_results(outs, [("a.docx", "success", ""), ("a.docx", "success", "")])
    assert z == str(run / "translated_files.zip")
