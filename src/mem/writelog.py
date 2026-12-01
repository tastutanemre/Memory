"""Oturum yazim gunlugu (state_dir/writelog.jsonl, 30 gun) ve salt-okuma geri alma onizlemesi."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
import os
from pathlib import Path

from .lock import _fs_path, atomic_write_text, sha256_bytes

WRITELOG_FILENAME = "writelog.jsonl"
WRITELOG_RETENTION_DAYS = 30


def writelog_path(state_dir) -> Path:
    return Path(state_dir) / WRITELOG_FILENAME


def _parse_ts(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        return dt
    except ValueError:
        return None


def _is_within_retention(rec: dict, cutoff: datetime) -> bool:
    dt = _parse_ts(rec.get("ts"))
    return dt is None or dt >= cutoff


def load_writelog(
    state_dir,
    retention_days: int = WRITELOG_RETENTION_DAYS,
    now: datetime | None = None,
) -> list[dict]:
    """state_dir/writelog.jsonl dosyasini salt-okuma okur; bozuk satirlari sessizce atlar."""
    path = writelog_path(state_dir)
    fs_p = _fs_path(path)
    if not os.path.isfile(fs_p):
        return []
    cutoff = (now or datetime.now()) - timedelta(days=max(0, int(retention_days))) if retention_days > 0 else None
    out: list[dict] = []
    try:
        raw_text = Path(fs_p).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    for line in raw_text.splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            rec = json.loads(s)
        except ValueError:
            continue
        if not isinstance(rec, dict) or not isinstance(rec.get("doc_id"), str):
            continue
        if cutoff is not None and not _is_within_retention(rec, cutoff):
            continue
        out.append(rec)
    return out


def append_writelog(
    state_dir,
    entries: list[dict],
    retention_days: int = WRITELOG_RETENTION_DAYS,
    now: datetime | None = None,
) -> None:
    """Yazim kayitlarini state_dir/writelog.jsonl dosyasina ekler; 30 gunden eski satirlari temizler."""
    if not entries:
        return
    sdir = Path(state_dir)
    Path(_fs_path(sdir)).mkdir(parents=True, exist_ok=True)
    path = writelog_path(sdir)
    fs_p = _fs_path(path)
    cur_now = now or datetime.now()
    cutoff = cur_now - timedelta(days=max(0, int(retention_days))) if retention_days > 0 else None

    needs_prune = False
    if cutoff is not None and os.path.isfile(fs_p):
        try:
            with open(fs_p, "r", encoding="utf-8", errors="replace") as fh:
                for ln in fh:
                    s = ln.strip()
                    if not s:
                        continue
                    try:
                        first = json.loads(s)
                    except ValueError:
                        needs_prune = True
                        break
                    if not isinstance(first, dict) or not _is_within_retention(first, cutoff):
                        needs_prune = True
                    break
        except OSError:
            needs_prune = False

    if needs_prune:
        kept = load_writelog(sdir, retention_days=retention_days, now=cur_now)
        kept.extend(entries)
        payload = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in kept)
        atomic_write_text(path, payload, backup_dir=None)
        return

    chunk = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in entries)
    with open(fs_p, "a", encoding="utf-8") as fh:
        fh.write(chunk)
        fh.flush()


def find_backup_for_sha(state_dir: Path, backup_dir: Path, target_sha256: str | None) -> str | None:
    """target_sha256 ile bayt-birebir eslesen .bak yedeginin state_dir goreli yolunu dondurur."""
    if not target_sha256:
        return None
    fs_dir = _fs_path(backup_dir)
    if not os.path.isdir(fs_dir):
        return None
    target = target_sha256.lower()
    sdir_abs = Path(os.path.abspath(str(state_dir)))
    try:
        candidates = sorted(Path(fs_dir).glob("*.bak"), key=lambda p: p.name, reverse=True)
    except OSError:
        return None
    for cand in candidates:
        try:
            if os.path.islink(str(cand)) or not cand.is_file():
                continue
            raw = cand.read_bytes()
            if sha256_bytes(raw) == target:
                abs_c = Path(os.path.abspath(str(cand).removeprefix("\\\\?\\")))
                try:
                    return abs_c.relative_to(sdir_abs).as_posix()
                except ValueError:
                    return cand.name
        except OSError:
            continue
    return None
