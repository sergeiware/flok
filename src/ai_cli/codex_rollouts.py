"""Find and read Codex rollout files, which Codex compresses to ``.jsonl.zst`` once idle."""

from __future__ import annotations

import io
import sys
from pathlib import Path
from typing import BinaryIO

if sys.version_info >= (3, 14):
    from compression import zstd
else:  # pragma: no cover
    from backports import zstd

SUFFIX = ".zst"
Error = zstd.ZstdError


def paths(sessions: Path, thread: str = "") -> list[Path]:
    """The rollouts under ``sessions``, of ``thread`` when given; a plain file hides its compressed twin."""
    pattern = f"rollout-*{thread}.jsonl"
    plain = list(sessions.rglob(pattern))
    twins = {path.name for path in plain}
    compressed = [path for path in sessions.rglob(pattern + SUFFIX) if path.name[: -len(SUFFIX)] not in twins]
    return sorted(plain + compressed)


def open_binary(path: Path) -> BinaryIO:
    """The rollout's lines, decompressed; reading a damaged archive raises :data:`Error`."""
    if path.suffix == SUFFIX:
        return io.BufferedReader(zstd.ZstdFile(path, "rb"))
    return path.open("rb")


def unpack(path: Path, data: bytes) -> bytes:
    return zstd.decompress(data) if path.suffix == SUFFIX else data


def pack(path: Path, data: bytes) -> bytes:
    return zstd.compress(data) if path.suffix == SUFFIX else data
