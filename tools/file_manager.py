"""File System Manager Tools across C:\\ and D:\\ for J.A.R.V.I.S."""

from __future__ import annotations

import fnmatch
import os

from command_runtime import checkpoint, CommandCancelled, CommandTimeout
import shutil
import zipfile
from pathlib import Path
from typing import Any, Optional

CATEGORY_MAP = {
    "Images": {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".svg", ".ico"},
    "Documents": {".pdf", ".docx", ".doc", ".txt", ".md", ".xlsx", ".xls", ".csv", ".pptx", ".ppt"},
    "Archives": {".zip", ".rar", ".7z", ".tar", ".gz", ".bz2"},
    "Installers": {".exe", ".msi", ".msix"},
    "Media": {".mp3", ".wav", ".ogg", ".flac", ".mp4", ".mkv", ".mov", ".avi"},
    "Code": {".py", ".js", ".ts", ".html", ".css", ".json", ".yaml", ".yml", ".xml", ".sql"},
}


def _resolve_path(raw: str) -> Path:
    expanded = os.path.expandvars(os.path.expanduser((raw or "").strip()))
    return Path(expanded).resolve()


def read_file_text(path: str, max_chars: int = 4000, start_char: int = 0) -> dict[str, Any]:
    """Read text chunk; continue at next_start_char."""
    try:
        p = _resolve_path(path)
        if not p.exists() or not p.is_file():
            return {"ok": False, "error": f"File not found: {p}"}
        limit = max(1, min(int(max_chars), 4000))
        offset = max(0, int(start_char))
        with p.open(encoding="utf-8", errors="replace") as fh:
            # Character offsets work with UTF-8; bounded chunks avoid loading
            # large project files into memory just to read a short excerpt.
            left = offset
            while left:
                checkpoint()
                chunk = fh.read(min(left, 65536))
                if not chunk:
                    break
                left -= len(chunk)
            text = fh.read(limit)
            more = bool(fh.read(1))
        return {"ok": True, "path": str(p), "size_bytes": p.stat().st_size, "content": text,
                "start_char": offset, "next_start_char": offset + len(text) if more else None, "truncated": more}
    except (CommandCancelled, CommandTimeout):
        raise
    except Exception as exc:
        return {"ok": False, "error": f"Read failed: {exc}"}


def write_file_text(path: str, content: str, append: bool = False) -> dict[str, Any]:
    """Write text file."""
    try:
        p = _resolve_path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        mode = "a" if append else "w"
        with p.open(mode, encoding="utf-8") as fh:
            fh.write(content or "")
        return {"ok": True, "path": str(p), "bytes_written": len((content or "").encode("utf-8"))}
    except Exception as exc:
        return {"ok": False, "error": f"Write failed: {exc}"}


def rename_or_move_file(src: str, dst: str) -> dict[str, Any]:
    """Move or rename path."""
    try:
        s = _resolve_path(src)
        d = _resolve_path(dst)
        if not s.exists():
            return {"ok": False, "error": f"Source path does not exist: {s}"}
        d.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(s), str(d))
        return {"ok": True, "from": str(s), "to": str(d)}
    except Exception as exc:
        return {"ok": False, "error": f"Move/rename failed: {exc}"}


def delete_file_or_folder(path: str) -> dict[str, Any]:
    """Delete file or folder (Tier-2)."""
    try:
        p = _resolve_path(path)
        if not p.exists():
            return {"ok": False, "error": f"Path does not exist: {p}"}
        if p.is_dir():
            shutil.rmtree(p)
        else:
            p.unlink()
        return {"ok": True, "deleted": str(p)}
    except Exception as exc:
        return {"ok": False, "error": f"Deletion failed: {exc}"}


def search_files(root_dir: str, pattern: str, max_results: int = 30) -> dict[str, Any]:
    """Find files by pattern."""
    try:
        root = _resolve_path(root_dir or "C:\\")
        if not root.exists():
            return {"ok": False, "error": f"Root directory does not exist: {root}"}
        pat = (pattern or "*").strip().lower()
        if "*" not in pat and "?" not in pat:
            pat = f"*{pat}*"

        matches: list[str] = []
        for dirpath, dirnames, filenames in os.walk(root):
            checkpoint()
            # Skip protected noisy system dirs on broad searches
            dirnames[:] = [
                d for d in dirnames
                if d.lower() not in ("$recycle.bin", "system volume information", "windows", "node_modules", ".git")
            ]
            for fn in filenames:
                if fnmatch.fnmatch(fn.lower(), pat):
                    matches.append(os.path.join(dirpath, fn))
                    if len(matches) >= max_results:
                        return {"ok": True, "root": str(root), "matches": matches, "truncated": True}
        return {"ok": True, "root": str(root), "matches": matches, "truncated": False}
    except Exception as exc:
        return {"ok": False, "error": f"Search failed: {exc}"}


def organize_folder(folder_path: str) -> dict[str, Any]:
    """Sort folder files by type."""
    try:
        folder = _resolve_path(folder_path or str(Path.home() / "Downloads"))
        if not folder.is_dir():
            return {"ok": False, "error": f"Not a valid directory: {folder}"}

        moved: dict[str, int] = {}
        for item in folder.iterdir():
            checkpoint()
            if not item.is_file() or item.name.startswith("."):
                continue
            ext = item.suffix.lower()
            category = "Other"
            for cat, exts in CATEGORY_MAP.items():
                if ext in exts:
                    category = cat
                    break
            dest_dir = folder / category
            dest_dir.mkdir(exist_ok=True)
            dest_file = dest_dir / item.name
            if dest_file.exists():
                stem = item.stem
                counter = 1
                while dest_file.exists():
                    dest_file = dest_dir / f"{stem}_{counter}{ext}"
                    counter += 1
            shutil.move(str(item), str(dest_file))
            moved[category] = moved.get(category, 0) + 1

        return {"ok": True, "folder": str(folder), "moved_counts": moved, "total_moved": sum(moved.values())}
    except Exception as exc:
        return {"ok": False, "error": f"Folder organization failed: {exc}"}


def zip_or_unzip(action: str, source_path: str, target_path: Optional[str] = None) -> dict[str, Any]:
    """Create or extract .zip."""
    act = (action or "").strip().lower()
    try:
        src = _resolve_path(source_path)
        if not src.exists():
            return {"ok": False, "error": f"Source path not found: {src}"}

        if act == "zip":
            out = _resolve_path(target_path) if target_path else src.with_suffix(".zip")
            out.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
                if src.is_dir():
                    for file in src.rglob("*"):
                        checkpoint()
                        if file.is_file():
                            zf.write(file, arcname=file.relative_to(src))
                else:
                    zf.write(src, arcname=src.name)
            return {"ok": True, "action": "zip", "archive": str(out)}

        if act == "unzip":
            out_dir = _resolve_path(target_path) if target_path else src.parent / src.stem
            out_dir.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(src, "r") as zf:
                zf.extractall(out_dir)
            return {"ok": True, "action": "unzip", "extracted_to": str(out_dir)}

        return {"ok": False, "error": "Action must be 'zip' or 'unzip'."}
    except Exception as exc:
        return {"ok": False, "error": f"Archive operation failed: {exc}"}
