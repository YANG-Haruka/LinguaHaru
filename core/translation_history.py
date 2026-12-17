"""
Translation History (per-project records), SQLite-backed.

Each finished translation is one "project" row: input file, file type, languages,
model, status, timing, tokens, cost, and output path. SQLite (stdlib, no extra
dependency) makes the history robust (atomic, no torn JSON) and lets the UI
browse projects organized by FILE TYPE and sorted by TIME.

The public API (TranslationHistoryManager + create_translation_record +
format_duration/format_tokens) is unchanged, so existing callers keep working;
get_all_records() now also accepts file_type / sort filters, and there's a
file_types() helper for the browse UI. An existing translation_summary.json is
imported once on first use.
"""

import os
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import List, Optional, Dict, Any

from core.log_config import app_logger

# Columns stored per project (order matters for row<->dict mapping).
_FIELDS = [
    "id", "start_time", "end_time", "duration_seconds", "total_tokens",
    "src_lang", "src_lang_display", "dst_lang", "dst_lang_display",
    "model", "use_online", "input_file", "file_type",
    "output_file_path", "log_file_path", "status",
    "cost_amount", "cost_currency",
    # Translation-mode snapshot (for reproducibility / "why did this run differ").
    "translation_mode", "translation_tone", "translation_length", "translation_style",
    # Failure detail (status="failed"): short reason + category for a clear message.
    "error_reason", "error_category",
    # Resume payload (status="failed"/"stopped"): JSON of the params needed to
    # re-run this exact file in continue_mode. Empty for finished runs.
    "resume_info",
    # Batch grouping: every file from ONE run (the user clicked "translate" once
    # on N files) shares a batch_id; batch_size is N. The history UI folds a
    # batch into one expandable parent task. Single-file runs: batch_size=1.
    "batch_id", "batch_size",
]


def _file_type(input_file: str) -> str:
    """Lowercased extension without the dot, e.g. 'docx' (or '' if none)."""
    ext = os.path.splitext(input_file or "")[1].lower().lstrip(".")
    return ext


def _retention_limits():
    """(max_records, max_age_days) from config (0 = unlimited / no age limit)."""
    try:
        from core import backend
        cfg = backend.read_config()
        return (int(cfg.get("history_max_records", 1000) or 0),
                int(cfg.get("history_max_age_days", 0) or 0))
    except Exception:  # noqa: BLE001
        return (1000, 0)


class TranslationHistoryManager:
    """Per-project translation history, stored in SQLite."""

    MAX_RECORDS = 1000  # default prune cap (overridden by config)

    def __init__(self, log_dir: str = "log"):
        self.log_dir = log_dir
        self.db_path = os.path.join(log_dir, "translation_history.db")
        # Kept for one-time migration from the old JSON history.
        self.summary_file = os.path.join(log_dir, "translation_summary.json")
        os.makedirs(self.log_dir, exist_ok=True)
        self._init_db()
        self._migrate_json_once()

    @contextmanager
    def _connect(self):
        # sqlite3.Connection's own `with` only commits/rolls back — it does NOT
        # close. On Windows that leaves the .db file locked (WinError 32) and
        # WAL -wal/-shm files lingering. This wrapper commits on success, rolls
        # back on error, and ALWAYS closes, so `with self._connect() as conn:`
        # call sites are unchanged.
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")        # safe concurrent reads
        conn.execute("PRAGMA busy_timeout=30000")      # Qt + Web share one local DB
        conn.execute("PRAGMA synchronous=NORMAL")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self):
        try:
            with self._connect() as conn:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS records (
                        id TEXT PRIMARY KEY,
                        start_time TEXT, end_time TEXT,
                        duration_seconds INTEGER, total_tokens INTEGER,
                        src_lang TEXT, src_lang_display TEXT,
                        dst_lang TEXT, dst_lang_display TEXT,
                        model TEXT, use_online INTEGER,
                        input_file TEXT, file_type TEXT,
                        output_file_path TEXT, log_file_path TEXT,
                        status TEXT, cost_amount REAL, cost_currency TEXT,
                        translation_mode TEXT, translation_tone TEXT,
                        translation_length TEXT, translation_style TEXT
                    )""")
                # Add any columns missing from an older DB (additive migration) —
                # BEFORE creating indexes, which may reference those columns.
                have = {r[1] for r in conn.execute("PRAGMA table_info(records)").fetchall()}
                for col in _FIELDS:
                    if col not in have:
                        try:
                            conn.execute(f"ALTER TABLE records ADD COLUMN {col} TEXT")
                        except sqlite3.OperationalError as e:
                            # Concurrent tasks may init the same DB at once: another
                            # connection can add the column between our PRAGMA read
                            # and this ALTER ("duplicate column name"). Harmless.
                            if "duplicate column" not in str(e).lower():
                                raise
                conn.execute("CREATE INDEX IF NOT EXISTS idx_start ON records(start_time)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_ftype ON records(file_type)")
        except Exception as e:  # noqa: BLE001
            app_logger.error(f"Error initializing history DB: {e}")

    def _migrate_json_once(self):
        """Import the legacy translation_summary.json once, then leave it."""
        if not os.path.exists(self.summary_file):
            return
        try:
            with self._connect() as conn:
                if conn.execute("SELECT COUNT(*) FROM records").fetchone()[0] > 0:
                    return  # already have data; don't re-import
            with open(self.summary_file, "r", encoding="utf-8") as f:
                old = json.load(f)
            for rec in (old if isinstance(old, list) else []):
                self.add_record(rec)
            app_logger.info(f"Imported {len(old)} legacy history records into SQLite")
        except Exception as e:  # noqa: BLE001
            app_logger.warning(f"Legacy history import skipped: {e}")

    def _row_to_dict(self, row) -> Dict[str, Any]:
        d = {k: row[k] for k in row.keys()}
        d["use_online"] = bool(d.get("use_online"))
        return d

    def add_record(self, record: Dict[str, Any]) -> bool:
        """Insert or update a project record (keyed by id)."""
        try:
            rec = dict(record)
            if not rec.get("file_type"):
                rec["file_type"] = _file_type(rec.get("input_file", ""))
            values = [rec.get(f) for f in _FIELDS]
            placeholders = ",".join("?" * len(_FIELDS))
            cols = ",".join(_FIELDS)
            with self._connect() as conn:
                conn.execute(f"INSERT OR REPLACE INTO records ({cols}) VALUES ({placeholders})", values)
                self._prune(conn)
            return True
        except Exception as e:  # noqa: BLE001
            app_logger.error(f"Error adding translation record: {e}")
            return False

    def _prune(self, conn):
        """Apply retention: drop records older than max_age_days and beyond
        max_records (both from config; 0 = unlimited)."""
        max_records, max_age_days = _retention_limits()
        if max_age_days and max_age_days > 0:
            cutoff = (datetime.now() - timedelta(days=max_age_days)).isoformat()
            conn.execute("DELETE FROM records WHERE start_time < ?", (cutoff,))
        if max_records and max_records > 0:
            # Only run the O(n)-sort DELETE when actually over the cap — doing it
            # on every insert needlessly widens the write window (lock contention
            # on the Qt+Web shared local DB).
            n = conn.execute("SELECT COUNT(*) FROM records").fetchone()[0]
            if n > max_records:
                conn.execute(
                    "DELETE FROM records WHERE id NOT IN "
                    "(SELECT id FROM records ORDER BY start_time DESC LIMIT ?)",
                    (max_records,))

    def prune_now(self) -> bool:
        """Apply retention immediately (e.g. after the user changes the limits)."""
        try:
            with self._connect() as conn:
                self._prune(conn)
            return True
        except Exception as e:  # noqa: BLE001
            app_logger.warning(f"History prune failed: {e}")
            return False

    def get_all_records(self, limit: Optional[int] = None, file_type: Optional[str] = None,
                        sort_by: str = "start_time", descending: bool = True,
                        status: Optional[str] = None) -> List[Dict[str, Any]]:
        """Records for the browse UI, optionally filtered by file_type and/or
        status, and sorted (by start_time / input_file / file_type /
        total_tokens / status)."""
        sort_col = sort_by if sort_by in {
            "start_time", "input_file", "file_type", "total_tokens", "status",
            "duration_seconds"} else "start_time"
        order = "DESC" if descending else "ASC"
        sql = "SELECT * FROM records"
        params: list = []
        where = []
        if file_type:
            where.append("file_type = ?")
            params.append(file_type.lower().lstrip("."))
        if status:
            where.append("status = ?")
            params.append(status)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += f" ORDER BY {sort_col} {order}"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        try:
            with self._connect() as conn:
                rows = conn.execute(sql, params).fetchall()
            return [self._row_to_dict(r) for r in rows]
        except Exception as e:  # noqa: BLE001
            app_logger.warning(f"Error reading translation history: {e}")
            return []

    def file_types(self) -> List[str]:
        """Distinct file types present (for the browse filter)."""
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT DISTINCT file_type FROM records WHERE file_type != '' "
                    "ORDER BY file_type").fetchall()
            return [r["file_type"] for r in rows]
        except Exception:  # noqa: BLE001
            return []

    def get_record_by_id(self, record_id: str) -> Optional[Dict[str, Any]]:
        try:
            with self._connect() as conn:
                row = conn.execute("SELECT * FROM records WHERE id = ?", (record_id,)).fetchone()
            return self._row_to_dict(row) if row else None
        except Exception:  # noqa: BLE001
            return None

    def set_status(self, record_id: str, status: str) -> bool:
        """Update just the status of one record (live status tracking, e.g.
        running -> paused -> running). No-op if the row doesn't exist yet."""
        try:
            with self._connect() as conn:
                conn.execute("UPDATE records SET status=? WHERE id=?", (status, record_id))
            return True
        except Exception as e:  # noqa: BLE001
            app_logger.warning(f"Could not update record status: {e}")
            return False

    def mark_running_as_interrupted(self) -> int:
        """Recovery sweep: any record still 'running' or 'paused' belongs to a
        previous process that died without finishing (crash / force-quit), so
        flip it to 'interrupted' (resumable). Call once at app startup, before
        new runs. Returns how many rows were recovered."""
        try:
            with self._connect() as conn:
                cur = conn.execute(
                    "UPDATE records SET status='interrupted' "
                    "WHERE status IN ('running', 'paused', 'queued')")
                return cur.rowcount or 0
        except Exception as e:  # noqa: BLE001
            app_logger.warning(f"History recovery sweep failed: {e}")
            return 0

    # --- proofread data (lives OUTSIDE the DB) -------------------------------
    # A finished translation leaves a proofread folder in the temp tree
    # (dst_translated.json + manifest.json), which the Proofread tab lists by
    # walking that tree — it never consults this database. Deleting a record
    # therefore used to leave its proofread entry behind forever. The manifest
    # carries the record's translation_id, so the two can be matched exactly.
    #
    # Cleanup lives HERE, inside the manager, rather than in the delete handlers:
    # both frontends call delete_record/clear_all_records from six places, and a
    # guard in the shared method covers all of them (and any future caller).

    def delete_record(self, record_id: str) -> bool:
        try:
            with self._connect() as conn:
                conn.execute("DELETE FROM records WHERE id = ?", (record_id,))
            delete_proofread_data({record_id})
            return True
        except Exception as e:  # noqa: BLE001
            app_logger.error(f"Error deleting translation record: {e}")
            return False

    def clear_all_records(self) -> bool:
        try:
            ids = {r.get("id") for r in self.get_all_records() if r.get("id")}
            with self._connect() as conn:
                conn.execute("DELETE FROM records")
            delete_proofread_data(ids)
            return True
        except Exception as e:  # noqa: BLE001
            app_logger.error(f"Error clearing translation records: {e}")
            return False

    def clear_all_records_and_files(self) -> Dict[str, int]:
        """Delete the OUTPUT and LOG files this history produced, then clear the
        records. Returns {"records", "files_deleted"}. Only removes files we
        generated (output_file_path / log_file_path) — never the user's original
        input_file — and only real existing files (no dir/recursive deletes)."""
        deleted = 0
        try:
            records = self.get_all_records()
        except Exception:  # noqa: BLE001
            records = []
        for rec in records:
            for key in ("output_file_path", "log_file_path"):
                p = rec.get(key)
                if p and os.path.isfile(p):
                    try:
                        os.remove(p)
                        deleted += 1
                    except OSError as e:
                        app_logger.warning(f"Could not delete history file {p}: {e}")
        ok = self.clear_all_records()
        return {"records": len(records) if ok else 0, "files_deleted": deleted}


def delete_proofread_data(record_ids) -> int:
    """Remove the proofread folders belonging to `record_ids`. Returns the count.

    Matches on manifest.json's ``translation_id``. Folders written before that
    field existed carry no id and are left alone — the alternative (matching on
    filename) would delete a DIFFERENT run of the same document.

    Best-effort: a failure here must never prevent the record itself from being
    deleted, so everything is wrapped and only logged.
    """
    ids = {str(i) for i in (record_ids or set()) if i}
    if not ids:
        return 0
    removed = 0
    try:
        from core.backend import get_custom_paths
        temp_dir = get_custom_paths()[0]
        base = os.path.realpath(temp_dir)
        if not os.path.isdir(base):
            return 0
        import shutil
        for folder, dirnames, filenames in os.walk(base, topdown=False):
            if "manifest.json" not in filenames:
                continue
            try:
                with open(os.path.join(folder, "manifest.json"), encoding="utf-8") as f:
                    tid = str(json.load(f).get("translation_id") or "")
            except Exception:  # noqa: BLE001 — unreadable manifest: leave it
                continue
            if tid not in ids:
                continue
            if not os.path.realpath(folder).startswith(base + os.sep):
                continue          # never step outside the temp tree
            try:
                shutil.rmtree(folder)
                removed += 1
                _prune_empty_parents(os.path.dirname(folder), base)
            except OSError as e:
                app_logger.warning(f"Could not delete proofread folder {folder}: {e}")
    except Exception as e:  # noqa: BLE001
        app_logger.error(f"Error deleting proofread data: {e}")
    return removed


def _prune_empty_parents(folder, base):
    """Drop now-empty task folders left behind, stopping at the temp root."""
    while os.path.realpath(folder).startswith(base + os.sep):
        try:
            if os.listdir(folder):
                return
            os.rmdir(folder)
        except OSError:
            return
        folder = os.path.dirname(folder)


def create_translation_record(
    translation_id: str,
    start_time: datetime,
    end_time: datetime,
    total_tokens: int,
    src_lang: str,
    src_lang_display: str,
    dst_lang: str,
    dst_lang_display: str,
    model: str,
    use_online: bool,
    input_file: str,
    output_file_path: str,
    log_file_path: str,
    status: str,
    cost_amount: Optional[float] = None,
    cost_currency: Optional[str] = None,
    translation_options: Optional[Dict[str, Any]] = None,
    error_reason: Optional[str] = None,
    error_category: Optional[str] = None,
    resume_info: Optional[Dict[str, Any]] = None,
    batch_id: Optional[str] = None,
    batch_size: Optional[int] = None,
) -> Dict[str, Any]:
    """Create a translation/project record dictionary."""
    duration_seconds = int((end_time - start_time).total_seconds())
    opts = translation_options or {}
    return {
        "id": translation_id,
        "start_time": start_time.isoformat(),
        "end_time": end_time.isoformat(),
        "duration_seconds": duration_seconds,
        "total_tokens": total_tokens,
        "src_lang": src_lang,
        "src_lang_display": src_lang_display,
        "dst_lang": dst_lang,
        "dst_lang_display": dst_lang_display,
        "model": model,
        "use_online": use_online,
        "input_file": input_file,
        "file_type": _file_type(input_file),
        "output_file_path": output_file_path,
        "log_file_path": log_file_path,
        "status": status,
        "cost_amount": cost_amount,
        "cost_currency": cost_currency,
        "translation_mode": opts.get("mode", ""),
        "translation_tone": opts.get("tone", ""),
        "translation_length": opts.get("length", ""),
        "translation_style": opts.get("style", ""),
        "error_reason": (error_reason or "")[:500],
        "error_category": error_category or "",
        "resume_info": json.dumps(resume_info, ensure_ascii=False) if resume_info else "",
        "batch_id": batch_id or "",
        "batch_size": int(batch_size) if batch_size else 1,
    }


def live_session_stem(result_dir, start_time, glossary=None):
    """Where a live session's transcript and recording go, without the extension:
    result/<day>/MMC-realtime_20261217_160118/MMC-realtime_20261217_160118 (the
    glossary's name first when one is picked; see backend.glossary_prefix)."""
    from core.backend import glossary_prefix
    stem = f"{glossary_prefix(glossary)}realtime_{start_time.strftime('%Y%m%d_%H%M%S')}"
    return os.path.join(result_dir, start_time.strftime("%Y-%m-%d"), stem, stem)


def save_live_session(
    source_lines: List[str],
    translated_lines: List[str],
    src_display: str,
    dst_display: str,
    model: str,
    use_online: bool,
    result_dir: str,
    log_dir: str,
    start_time: Optional[datetime] = None,
    end_time: Optional[datetime] = None,
    total_tokens: int = 0,
    cost_amount: Optional[float] = None,
    cost_currency: Optional[str] = None,
    audio_path: str = "",
    session_id: Optional[str] = None,
    glossary: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Persist a real-time-voice session: write a bilingual transcript file and
    add a history record (file_type 'realtime'). Source/translated lines are the
    timestamped lines shown in the two live panes; they're paired by their
    ``[HH:MM:SS]`` prefix. Returns the record, or None if there's nothing to save.
    ``audio_path`` (the session's recording, optional) is kept in the record's
    log_file_path slot — realtime records have no log, and deleting the record
    then deletes the recording too.

    ``session_id``: the session is saved WHILE it runs, every minute, and once
    more when it stops — each call rewrites the same transcript file (named
    after the start, like the recording) and the same history record. A session
    used to be saved only when it was stopped: an app that died in a three-hour
    meeting took all of it along. The start is the first save's ``start_time``
    (now, when none is given: the web page's clock is not ours).
    """
    import re
    import uuid

    src = [ln.strip() for ln in (source_lines or []) if ln and ln.strip()]
    dst = [ln.strip() for ln in (translated_lines or []) if ln and ln.strip()]
    if not src and not dst and not audio_path:
        return None   # nothing heard and nothing recorded
    end_time = end_time or datetime.now()
    mgr, old = TranslationHistoryManager(log_dir=log_dir), None
    if session_id:      # an id from the page: only ever a live session's own record
        old = mgr.get_record_by_id(session_id)
        if not re.fullmatch(r"[0-9a-f]{12}", session_id) or (old and old.get("file_type") != "realtime"):
            session_id = old = None
    if old:             # the start, and with it the file's name, is the first save's
        try:
            start_time = datetime.fromisoformat(old["start_time"])
        except (TypeError, ValueError):
            pass
    start_time = start_time or end_time

    def _ts(line: str) -> Optional[str]:
        m = re.match(r"^\[(\d{2}:\d{2}:\d{2})\]", line)
        return m.group(1) if m else None

    # Pair translations to their source by the shared timestamp (handles
    # out-of-order LLM replies); leftover translations are appended at the end.
    out_by_ts: Dict[str, list] = {}
    for ln in dst:
        t = _ts(ln)
        if t:
            out_by_ts.setdefault(t, []).append(ln)
    body = [f"# Real-Time Voice {end_time.strftime('%Y-%m-%d %H:%M:%S')}",
            f"# {src_display} -> {dst_display} | {model}", ""]
    for sl in src:
        body.append(sl)
        t = _ts(sl)
        if t and out_by_ts.get(t):
            body.append(out_by_ts[t].pop(0))
        body.append("")
    leftover = [ln for rem in out_by_ts.values() for ln in rem]
    body.extend(leftover)

    # A later save keeps the first save's file, even if the glossary changed since.
    out_path = (old or {}).get("output_file_path") or (
        live_session_stem(result_dir, start_time if session_id else end_time, glossary) + ".txt")
    name = os.path.basename(out_path)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    tmp = f"{out_path}.{uuid.uuid4().hex[:8]}.tmp"     # of its own: two saves may overlap
    try:
        # Whole or not at all: this file is rewritten every minute of a meeting.
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(body).rstrip() + "\n")
        os.replace(tmp, out_path)
    except Exception as e:  # noqa: BLE001
        app_logger.warning(f"Could not write live transcript: {e}")
        try:
            os.remove(tmp)
        except OSError:
            pass
        # Another program holds the file open (Windows refuses the swap): the
        # record keeps pointing at the last save that went through.
        out_path = (old or {}).get("output_file_path") or ""

    # Give the recording the transcript's name so the pair sits together.
    if audio_path and out_path and os.path.isfile(audio_path):
        paired = os.path.splitext(out_path)[0] + ".wav"
        try:
            os.replace(audio_path, paired)
            audio_path = paired
        except OSError:
            pass

    rec = create_translation_record(
        translation_id=session_id or uuid.uuid4().hex[:12],
        start_time=start_time, end_time=end_time, total_tokens=total_tokens,
        src_lang="", src_lang_display=src_display,
        dst_lang="", dst_lang_display=dst_display,
        model=model, use_online=use_online,
        input_file=name, output_file_path=out_path, log_file_path=audio_path or "",
        status="success", cost_amount=cost_amount, cost_currency=cost_currency,
    )
    rec["file_type"] = "realtime"     # group under its own type in the browse UI
    mgr.add_record(rec)
    return rec


# Opus at this bitrate (mono speech): ~20 MB for 2 h, vs ~230 MB as 16 kHz WAV.
# Measured on a real 10-min Japanese meeting re-transcribed with Qwen3-ASR 1.7B
# (kana CER vs the WAV's own transcript; 64k = run-to-run floor 10.7%):
# 16k 21.1%, 24k 16.8%, 32k 18.8% — 16k visibly hurts re-transcription.
_REC_OPUS_BITRATE = "24k"


def compress_live_recording(record_id: str, log_dir: str) -> Optional[str]:
    """Re-encode a finished live session's WAV recording to Opus (.ogg) and point
    the history record at it; the WAV is deleted only after the .ogg is written
    and the record updated. Slow for long sessions (~1.5 min for 2 h) -> call it
    off the UI thread. Returns the new path, or None (WAV kept as-is) when ffmpeg
    is unavailable or anything fails."""
    import glob
    import subprocess
    import uuid
    mgr = TranslationHistoryManager(log_dir=log_dir)
    rec = mgr.get_record_by_id(record_id) or {}
    wav = rec.get("log_file_path") or ""
    if not wav.lower().endswith(".wav") or not os.path.isfile(wav):
        return None
    from core.optional_modules import ffmpeg_exe
    ff = ffmpeg_exe()
    if not ff:
        return None
    ogg = os.path.splitext(wav)[0] + ".ogg"
    # A temp of our own: ffmpeg outlives an app closed mid-run (child processes
    # aren't killed with it), so an earlier attempt may still be writing its
    # .part — two writers on one file could yield a broken .ogg.
    tmp = f"{ogg}.{uuid.uuid4().hex[:8]}.part"
    try:
        subprocess.run([ff, "-y", "-loglevel", "error", "-i", wav, "-ac", "1",
                        "-c:a", "libopus", "-b:a", _REC_OPUS_BITRATE,
                        "-application", "voip", "-f", "ogg", tmp],
                       check=True, capture_output=True,
                       # an hour was not enough for a day-long recording on a slow
                       # machine, and every start tried again in vain: by its length
                       timeout=3600 + os.path.getsize(wav) / 32000 / 4,
                       creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0))
        os.replace(tmp, ogg)
        rec["log_file_path"] = ogg
        if not mgr.add_record(rec):
            raise RuntimeError("history update failed")
    except Exception as e:  # noqa: BLE001 — keep the WAV; never lose a recording
        app_logger.warning(f"Recording compression skipped ({os.path.basename(wav)}): {e}")
        # Only our temp, never ``ogg``: another attempt may already have
        # finished it, pointed the record at it and deleted the WAV.
        try:
            os.remove(tmp)
        except OSError:
            pass
        return None
    # The WAV, plus any .part an interrupted earlier attempt left behind.
    for p in [wav] + glob.glob(glob.escape(ogg) + "*.part"):
        try:
            os.remove(p)
        except OSError:
            pass
    app_logger.info(f"Recording compressed: {os.path.basename(ogg)} "
                    f"({os.path.getsize(ogg) / 1e6:.1f} MB)")
    return ogg


def compress_leftover_recordings(log_dir: str) -> None:
    """Startup self-heal: compress the recordings an earlier run left as WAV.
    Closing the app while ffmpeg compressed one kills the thread that would
    have renamed the output and repointed history (the WAV and a stale .part
    stay, and nothing retried). Sequential and slow: run it off the UI thread."""
    import time
    mgr = TranslationHistoryManager(log_dir=log_dir)
    for rec in mgr.get_all_records(file_type="realtime"):
        if not rec.get("log_file_path"):
            # A session that never got to its stop (the app died): its record is
            # the last save made while it ran, and its recording still lies
            # beside the transcript. One written to in the last minute belongs
            # to a session that is running now (the desktop app's, when its LAN
            # server starts): left alone.
            wav = os.path.splitext(rec.get("output_file_path") or "")[0] + ".wav"
            try:
                if not rec.get("output_file_path") or time.time() - os.path.getmtime(wav) < 60:
                    continue
            except OSError:
                continue
            if not mgr.get_record_by_id(rec["id"]):
                continue        # deleted while the recordings before it were compressed
            rec["log_file_path"] = wav
            mgr.add_record(rec)
        if (rec.get("log_file_path") or "").lower().endswith(".wav"):
            compress_live_recording(rec["id"], log_dir)


SUMMARY_MARK = "# Summary"


_SUMMARY_SEP = "\n" + "=" * 40 + "\n"


def read_transcript_body(path: str) -> str:
    """A live transcript file's text without its summary header (if any)."""
    with open(path, encoding="utf-8") as f:
        body = f.read()
    if body.startswith(SUMMARY_MARK) and _SUMMARY_SEP in body:
        body = body.split(_SUMMARY_SEP, 1)[1]
    return body


def add_transcript_summary(path: str, summary: str) -> None:
    """Put ``summary`` at the top of a live transcript file (replacing an older
    one), so opening the transcript shows the gist first."""
    body = read_transcript_body(path)
    with open(path, "w", encoding="utf-8") as f:
        f.write(f"{SUMMARY_MARK}\n{summary.strip()}{_SUMMARY_SEP}{body}")


def format_duration(seconds: int) -> str:
    """Format a duration in seconds, e.g. '5m 23s' or '1h 30m 45s'."""
    if seconds < 60:
        return f"{seconds}s"
    minutes = seconds // 60
    remaining_seconds = seconds % 60
    if minutes < 60:
        return f"{minutes}m {remaining_seconds}s" if remaining_seconds else f"{minutes}m"
    hours = minutes // 60
    remaining_minutes = minutes % 60
    parts = [f"{hours}h"]
    if remaining_minutes:
        parts.append(f"{remaining_minutes}m")
    if remaining_seconds:
        parts.append(f"{remaining_seconds}s")
    return " ".join(parts)


def format_tokens(tokens: int) -> str:
    """Format a token count with a K suffix, e.g. '12.5K' or '500'."""
    if tokens and tokens >= 1000:
        return f"{tokens / 1000:.1f}K"
    return str(tokens or 0)
