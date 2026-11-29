"""Which build of lag-doctor is running: the commit it was built from, beside the version (which stays one number
between builds, DESIGN "lag-doctor's own build").

- An install from the MSI holds `lag-doctor-build.json` at its root, beside `lagdoctor\\`: the commit CI built, which
  scripts/msi_build.py writes (`--commit`) and scripts/msi_check.py reads back through `lagdoctor --version`.
- A checkout has `.git` there: HEAD and the ref it names are read as files (no git process), through a worktree's
  `gitdir:` and `commondir` and the packed refs. Changes not committed are not looked at.
- Anything else (a wheel in a venv) names no commit.

Only the kind and the commit are kept: never a path (the folder can hold the Windows user name) or a branch name.
Every read is bounded, and an answer of another shape is no commit.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

STAMP_NAME = "lag-doctor-build.json"
MAX_STAMP_BYTES = 4096
MAX_REF_BYTES = 4096                    # HEAD, a loose ref, a gitdir: or commondir file
MAX_PACKED_REFS_BYTES = 4 << 20
COMMIT = re.compile(r"[0-9a-f]{40}")
KINDS = ("installer", "checkout", "other")
SHORT = 12                              # of a commit, as shown


def _root() -> Path:
    """The folder that holds lagdoctor\\: the install's, the checkout's, or site-packages."""
    return Path(__file__).resolve().parents[1]


def _read(path: Path, limit: int) -> str | None:
    try:
        with open(path, "rb") as f:
            data = f.read(limit + 1)
    except (OSError, ValueError):               # ValueError: a path holding a NUL (a gitdir: line written so)
        return None
    if len(data) > limit:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def stamp_commit(text: str | None) -> str | None:
    """The commit a stamp names: {"commit": "<40 lower-case hex digits>"}, else None."""
    if text is None:
        return None
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return None
    commit = data.get("commit") if isinstance(data, dict) else None
    return commit if isinstance(commit, str) and COMMIT.fullmatch(commit) else None


def _git_dir(root: Path) -> Path | None:
    """The repository's own folder for this checkout: `.git` itself, or the folder a worktree's `.git` file names."""
    dot = root / ".git"
    if dot.is_dir():
        return dot
    text = _read(dot, MAX_REF_BYTES)
    if text is None or not text.startswith("gitdir:"):
        return None
    where = Path(text[len("gitdir:"):].strip())
    return where if where.is_absolute() else root / where


def _ref_commit(git_dir: Path, ref: str) -> str | None:
    """The commit `ref` ("refs/heads/main") points at: a loose ref here or in the common folder, else a packed one.
    A loose ref that exists decides, as git reads it: one holding no commit (empty after a crash, a symbolic ref)
    names none, never the packed copy it replaced."""
    if not re.fullmatch(r"refs/[A-Za-z0-9._/-]{1,240}", ref) or ".." in ref:
        return None
    common = _read(git_dir / "commondir", MAX_REF_BYTES)
    folders = [git_dir]
    if common is not None and common.strip():
        shared = Path(common.strip())
        folders.append(shared if shared.is_absolute() else git_dir / shared)
    for folder in folders:
        if (folder / ref).is_file():
            loose = _read(folder / ref, MAX_REF_BYTES)
            return loose.strip() if loose is not None and COMMIT.fullmatch(loose.strip()) else None
    for folder in folders:
        packed = _read(folder / "packed-refs", MAX_PACKED_REFS_BYTES)
        for line in (packed or "").splitlines():
            parts = line.split(" ")
            if len(parts) == 2 and parts[1] == ref and COMMIT.fullmatch(parts[0]):
                return parts[0]
    return None


def checkout_commit(root: Path) -> str | None:
    """The commit a checkout's HEAD names (a branch's tip, or a detached commit), else None."""
    git_dir = _git_dir(root)
    head = _read(git_dir / "HEAD", MAX_REF_BYTES) if git_dir is not None else None
    if head is None:
        return None
    head = head.strip()
    if COMMIT.fullmatch(head):
        return head
    return _ref_commit(git_dir, head[len("ref:"):].strip()) if head.startswith("ref:") else None


def identity(root: Path | None = None) -> dict[str, Any]:
    """{"kind": "installer" | "checkout" | "other", "commit": 40 hex digits or None}. An install's stamp wins over a
    `.git` beside it; a stamp that cannot be read leaves the install's commit None."""
    root = _root() if root is None else root
    stamp = root / STAMP_NAME
    if stamp.exists():
        return {"kind": "installer", "commit": stamp_commit(_read(stamp, MAX_STAMP_BYTES))}
    if (root / ".git").exists():
        return {"kind": "checkout", "commit": checkout_commit(root)}
    return {"kind": "other", "commit": None}


def describe(kind: Any, commit: Any) -> str | None:
    """"built from commit 979ed5b8a1c2", "a checkout at commit 979ed5b8a1c2", or None when no commit is known."""
    if not isinstance(commit, str) or not COMMIT.fullmatch(commit):
        return None
    if kind == "installer":
        return f"built from commit {commit[:SHORT]}"
    if kind == "checkout":
        return f"a checkout at commit {commit[:SHORT]}"
    return f"commit {commit[:SHORT]}"
