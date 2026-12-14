"""Saved downloads.

A downloaded file stays here until Telegram has confirmed the upload, so a failed or slow upload never costs a
second download. Nothing here is deleted automatically; use --clean-spool (or /cleanspool in the bot).
"""
import hashlib
import json
import os
import shutil
import time

from source.smartforward.progress import human_size, human_time

META = ".complete"


def root(media_dir: str) -> str:
    return os.path.join(media_dir, "spool")


def folder_for(media_dir: str, chat, msg_id) -> str:
    return os.path.join(root(media_dir), f"{chat}_{msg_id}")


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def mark_complete(folder: str, path: str) -> None:
    """Record that `path` was downloaded completely, with its size and checksum."""
    meta = {"name": os.path.basename(path), "size": os.path.getsize(path), "sha256": sha256_file(path),
            "saved": time.time()}
    with open(os.path.join(folder, META), "w") as f:
        json.dump(meta, f)


def find_complete(folder: str, verify: bool = False):
    """The saved file of a finished download, or None. With verify, the checksum must match too."""
    try:
        with open(os.path.join(folder, META)) as f:
            meta = json.load(f)
        path = os.path.join(folder, meta["name"])
        if os.path.getsize(path) != meta["size"]:
            return None
        if verify and sha256_file(path) != meta["sha256"]:
            return None
        return path
    except (OSError, ValueError, KeyError):
        return None


def remove(folder: str) -> None:
    shutil.rmtree(folder, ignore_errors=True)


def _size(folder: str) -> int:
    return sum(os.path.getsize(os.path.join(d, f)) for d, _, files in os.walk(folder) for f in files)


def entries(media_dir: str) -> list:
    out = []
    base = root(media_dir)
    for name in sorted(os.listdir(base)) if os.path.isdir(base) else []:
        folder = os.path.join(base, name)
        if not os.path.isdir(folder):
            continue
        meta = os.path.join(folder, META)
        out.append({"folder": folder, "name": name, "size": _size(folder), "complete": os.path.exists(meta),
                    "mtime": os.path.getmtime(meta if os.path.exists(meta) else folder)})
    return out


def partials(media_dir: str) -> list:
    base = os.path.join(media_dir, "partial")
    out = []
    for name in sorted(os.listdir(base)) if os.path.isdir(base) else []:
        path = os.path.join(base, name)
        if os.path.isfile(path):
            out.append({"path": path, "name": name, "size": os.path.getsize(path), "mtime": os.path.getmtime(path)})
    return out


def report(media_dir: str) -> str:
    saved, part = entries(media_dir), partials(media_dir)
    done = [e for e in saved if e["complete"]]
    if not saved and not part:
        return "Nothing saved. Downloads are kept here until Telegram confirms the upload."
    now = time.time()
    out = [f"Saved downloads (kept until Telegram confirms the upload): {len(done)} complete, "
           f"{len(saved) - len(done)} unfinished · {human_size(sum(e['size'] for e in saved))}"]
    for e in sorted(saved, key=lambda e: e["mtime"])[:10]:
        out.append(f"  {e['name']} · {human_size(e['size'])} · {human_time(now - e['mtime'])} ago"
                   + ("" if e["complete"] else " · unfinished"))
    if len(saved) > 10:
        out.append(f"  … and {len(saved) - 10} more")
    if part:
        out.append(f"Partly downloaded big files: {len(part)} · {human_size(sum(p['size'] for p in part))} "
                   "(they continue where they stopped)")
    out.append("Delete them yourself with: python run.py --clean-spool [--older-than DAYS] --yes")
    return "\n".join(out)


def clean(media_dir: str, older_than_days=None, dry_run: bool = True):
    """Delete saved and partial downloads (only those older than the limit, if given). Returns (files, bytes)."""
    cutoff = time.time() - older_than_days * 86400 if older_than_days is not None else None
    files = size = 0
    for e in entries(media_dir):
        if cutoff is None or e["mtime"] < cutoff:
            files, size = files + 1, size + e["size"]
            if not dry_run:
                remove(e["folder"])
    for p in partials(media_dir):
        if cutoff is None or p["mtime"] < cutoff:
            files, size = files + 1, size + p["size"]
            if not dry_run:
                for extra in (p["path"], p["path"] + ".done"):
                    try:
                        os.remove(extra)
                    except OSError:
                        pass
    return files, size
