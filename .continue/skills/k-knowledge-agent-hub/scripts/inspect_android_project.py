#!/usr/bin/env python3
"""
Inspect an Android project directory or archive and emit a concise review baseline.

Usage:
  python scripts/inspect_android_project.py /path/to/project-or-archive --out /mnt/data/audit

Outputs:
  android_project_audit.json
  android_project_audit.md

The script intentionally uses only Python standard libraries. It does not build the
project, modify source files, or print detected secret values.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import zipfile
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

ANDROID_NS = "http://schemas.android.com/apk/res/android"
SKIP_DIRS = {
    ".git", ".gradle", ".idea", ".kotlin", "build", "captures", "node_modules",
    ".externalNativeBuild", ".cxx", "out", "dist", "tmp", "temp"
}
TEXT_EXTS = {
    ".kt", ".kts", ".java", ".xml", ".gradle", ".properties", ".toml", ".pro",
    ".txt", ".md", ".json", ".yaml", ".yml", ".aidl", ".c", ".cpp", ".h", ".hpp"
}
MAX_TEXT_BYTES = 1_500_000
MAX_SCAN_FILES = 12000
MAX_EXTRACT_BYTES = 2 * 1024 * 1024 * 1024
MAX_EXTRACT_ENTRIES = 200_000
SECRET_PATTERNS = [
    re.compile(r"(?i)\b(api[_-]?key|secret|signkey|private[_-]?key|password|passwd|token)\b\s*[:=]"),
    re.compile(r"(?i)\b(merchant[_-]?id|terminal[_-]?id|tid|mid)\b\s*[:=]"),
    re.compile(r"(?i)-----BEGIN (RSA |EC |DSA |OPENSSH )?PRIVATE KEY-----"),
]
PAN_LIKE_PATTERN = re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)")


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def rel(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def is_safe_member(name: str) -> bool:
    # Prevent archive traversal: empty, absolute, drive-letter, UNC and parent paths.
    if not name or "\x00" in name:
        return False
    normalized = name.replace("\\", "/")
    if normalized.startswith("/"):
        return False
    if len(normalized) > 1 and normalized[0].isalpha() and normalized[1] == ":":
        return False
    return ".." not in normalized.split("/")


def _check_extract_budget(entries: int, total_bytes: int) -> None:
    if entries > MAX_EXTRACT_ENTRIES:
        raise RuntimeError(f"archive has too many entries: {entries}")
    if total_bytes > MAX_EXTRACT_BYTES:
        raise RuntimeError(f"archive expands to more than {MAX_EXTRACT_BYTES} bytes")


def _safe_target(extract_dir: Path, name: str) -> Path:
    base = extract_dir.resolve()
    target = (extract_dir / name).resolve()
    if target != base and base not in target.parents:
        raise RuntimeError(f"archive member escapes extraction directory: {name}")
    return target


def _verify_extracted_tree(extract_dir: Path) -> None:
    base = extract_dir.resolve()
    entries = 0
    total = 0
    for current, dirs, files in os.walk(base, followlinks=False):
        for name in list(dirs) + files:
            path = Path(current) / name
            entries += 1
            if entries > MAX_EXTRACT_ENTRIES:
                raise RuntimeError(f"archive has too many entries: {entries}")
            if path.is_symlink():
                raise RuntimeError(f"archive extraction produced a symbolic link: {path}")
            resolved = path.resolve()
            if resolved != base and base not in resolved.parents:
                raise RuntimeError(f"archive entry escapes extraction directory: {path}")
            if not path.is_dir():
                total += path.stat().st_size
                if total > MAX_EXTRACT_BYTES:
                    raise RuntimeError(f"archive expands to more than {MAX_EXTRACT_BYTES} bytes")


def _rar_entry_count(input_path: Path) -> Optional[int]:
    if shutil.which("bsdtar") is None:
        return None
    proc = subprocess.run(["bsdtar", "-tf", str(input_path)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    if proc.returncode != 0:
        return None
    return len(proc.stdout.splitlines())


def extract_archive(input_path: Path, out_dir: Path) -> Tuple[Path, Dict[str, Any]]:
    archive_info: Dict[str, Any] = {"input_type": "archive", "archive": input_path.name, "extracted": False}
    extract_dir = out_dir / "extracted_project"
    if extract_dir.exists():
        shutil.rmtree(extract_dir)
    extract_dir.mkdir(parents=True, exist_ok=True)

    lower = input_path.name.lower()
    if lower.endswith(".zip"):
        with zipfile.ZipFile(input_path) as zf:
            infos = zf.infolist()
            names = [zi.filename for zi in infos]
            archive_info["entries"] = len(infos)
            _check_extract_budget(len(infos), sum(zi.file_size for zi in infos))
            unsafe = [n for n in names if not is_safe_member(n)]
            if unsafe:
                raise RuntimeError(f"unsafe archive paths detected, example: {unsafe[0]}")
            # 0o170000 masks the file type and 0o120000 is the unix mode for a symbolic link.
            links = [zi.filename for zi in infos if ((zi.external_attr >> 16) & 0o170000) == 0o120000]
            if links:
                raise RuntimeError(f"unsafe archive member type detected, example: {links[0]}")
            written = 0
            for zi in infos:
                target = _safe_target(extract_dir, zi.filename)
                zf.extract(zi, extract_dir)
                if not zi.is_dir():
                    written += target.stat().st_size
                    if written > MAX_EXTRACT_BYTES:
                        raise RuntimeError(f"archive expands to more than {MAX_EXTRACT_BYTES} bytes")
            archive_info["extracted"] = True
        return extract_dir, archive_info

    if lower.endswith((".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz")):
        with tarfile.open(input_path) as tf:
            members = tf.getmembers()
            archive_info["entries"] = len(members)
            _check_extract_budget(len(members), sum(m.size for m in members))
            unsafe = [m.name for m in members if not is_safe_member(m.name)]
            if unsafe:
                raise RuntimeError(f"unsafe archive paths detected, example: {unsafe[0]}")
            special = [
                m.name for m in members
                if m.issym() or m.islnk() or m.isdev() or not (m.isfile() or m.isdir())
            ]
            if special:
                raise RuntimeError(f"unsafe archive member type detected, example: {special[0]}")
            # Extract member by member so the real written size stays inside the budget.
            use_data_filter = hasattr(tarfile, "data_filter")
            written = 0
            for member in members:
                target = _safe_target(extract_dir, member.name)
                if use_data_filter:
                    try:
                        tf.extract(member, extract_dir, filter="data")
                    except TypeError:
                        use_data_filter = False
                        tf.extract(member, extract_dir)
                else:
                    tf.extract(member, extract_dir)
                if member.isfile():
                    written += target.stat().st_size
                    if written > MAX_EXTRACT_BYTES:
                        raise RuntimeError(f"archive expands to more than {MAX_EXTRACT_BYTES} bytes")
            archive_info["extracted"] = True
        return extract_dir, archive_info

    if lower.endswith(".rar"):
        commands = [
            ["bsdtar", "-xf", str(input_path), "-C", str(extract_dir)],
            ["unar", "-q", "-o", str(extract_dir), str(input_path)],
            ["unrar", "x", "-o+", str(input_path), str(extract_dir)],
            ["7z", "x", f"-o{extract_dir}", str(input_path)],
        ]
        errors: List[str] = []
        entries = _rar_entry_count(input_path)
        if entries is not None:
            archive_info["entries"] = entries
            _check_extract_budget(entries, 0)
        for cmd in commands:
            if shutil.which(cmd[0]) is None:
                continue
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            if proc.returncode == 0:
                try:
                    _verify_extracted_tree(extract_dir)
                except RuntimeError:
                    shutil.rmtree(extract_dir, ignore_errors=True)
                    raise
                archive_info["extracted"] = True
                archive_info["extractor"] = cmd[0]
                return extract_dir, archive_info
            errors.append(f"{cmd[0]} exit {proc.returncode}: {proc.stdout[-500:]}")
        raise RuntimeError("rar archive provided but no working extractor was available. " + " | ".join(errors))

    raise RuntimeError(f"unsupported archive type: {input_path.name}")
