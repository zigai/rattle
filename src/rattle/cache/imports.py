from __future__ import annotations

import logging
import os
import platform
import uuid
from pathlib import Path
from typing import Literal

from msgspec import DecodeError, Struct
from msgspec.json import Decoder as JsonDecoder
from msgspec.json import encode as encode_json

LOG = logging.getLogger(__name__)
SOURCE_IMPORT_CACHE_VERSION: Literal["rule-imports-v1"] = "rule-imports-v1"
SOURCE_IMPORT_CACHE_FILENAME = "rule-imports-v1.json"
SOURCE_IMPORT_CACHE_MAX_ENTRIES = 2048
SOURCE_IMPORT_CACHE_PRUNE_TARGET = 1536

RelativeImportSpec = tuple[int, str, tuple[str, ...]]


class CachedSourceImportEntry(Struct, frozen=True):
    mtime_ns: int
    size: int
    source_hash: str
    absolute_modules: tuple[str, ...]
    relative_imports: tuple[RelativeImportSpec, ...]


class SourceImportCachePayload(Struct, frozen=True):
    version: Literal["rule-imports-v1"]
    python_version: str
    entries: dict[str, CachedSourceImportEntry]


SOURCE_IMPORT_CACHE_DECODER = JsonDecoder(SourceImportCachePayload, strict=True)


def _prune_entries(
    entries: dict[str, CachedSourceImportEntry],
    *,
    max_entries: int,
    prune_target: int,
) -> dict[str, CachedSourceImportEntry]:
    if len(entries) <= max_entries:
        return entries

    live: dict[str, CachedSourceImportEntry] = {}
    for path_key, entry in entries.items():
        try:
            stat = Path(path_key).stat()
        except OSError:
            continue
        if stat.st_mtime_ns == entry.mtime_ns and stat.st_size == entry.size:
            live[path_key] = entry

    if len(live) <= prune_target:
        return live

    excess = len(live) - prune_target
    return dict(list(live.items())[excess:])


class SourceImportCache:
    def __init__(
        self,
        root: Path,
        *,
        max_entries: int = SOURCE_IMPORT_CACHE_MAX_ENTRIES,
        prune_target: int = SOURCE_IMPORT_CACHE_PRUNE_TARGET,
    ) -> None:
        self.path = root / SOURCE_IMPORT_CACHE_FILENAME
        self.max_entries = max_entries
        self.prune_target = prune_target
        self._python_version = platform.python_version()
        self._entries: dict[str, CachedSourceImportEntry] = {}
        self._updated: dict[str, CachedSourceImportEntry] = {}
        self._removed: set[str] = set()
        self._loaded = False

    def get(
        self,
        path_key: str,
        mtime_ns: int,
        size: int,
        source_hash: str,
    ) -> CachedSourceImportEntry | None:
        self._ensure_loaded()
        entry = self._entries.get(path_key)
        if entry is None:
            return None
        if entry.mtime_ns != mtime_ns or entry.size != size or entry.source_hash != source_hash:
            return None
        return entry

    def put(self, path_key: str, entry: CachedSourceImportEntry) -> None:
        self._ensure_loaded()
        if self._entries.get(path_key) == entry:
            return
        self._entries.pop(path_key, None)
        self._entries[path_key] = entry
        self._updated[path_key] = entry
        self._removed.discard(path_key)

    def remove(self, path_key: str) -> None:
        self._ensure_loaded()
        if path_key in self._entries:
            del self._entries[path_key]
            self._updated.pop(path_key, None)
            self._removed.add(path_key)

    def flush(self) -> None:
        if not self._updated and not self._removed:
            return

        merged = self._read_entries()
        for path_key in self._removed:
            merged.pop(path_key, None)
        for path_key, entry in self._updated.items():
            merged.pop(path_key, None)
            merged[path_key] = entry

        merged = _prune_entries(
            merged,
            max_entries=self.max_entries,
            prune_target=self.prune_target,
        )
        payload = SourceImportCachePayload(
            version=SOURCE_IMPORT_CACHE_VERSION,
            python_version=self._python_version,
            entries=merged,
        )
        tmp_path: Path | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.path.with_name(f"{self.path.name}.{os.getpid()}.{uuid.uuid4()}.tmp")
            tmp_path.write_bytes(encode_json(payload))
            tmp_path.replace(self.path)
        except OSError:
            LOG.debug("Failed to write rule import cache", exc_info=True)
            if tmp_path is not None:
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            return

        self._entries = merged
        self._updated.clear()
        self._removed.clear()

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        self._entries = self._read_entries()

    def _read_entries(self) -> dict[str, CachedSourceImportEntry]:
        try:
            raw = self.path.read_bytes()
            payload = SOURCE_IMPORT_CACHE_DECODER.decode(raw)
        except (OSError, DecodeError):
            return {}
        if payload.python_version != self._python_version:
            return {}
        return dict(payload.entries)


__all__ = [
    "SOURCE_IMPORT_CACHE_FILENAME",
    "SOURCE_IMPORT_CACHE_MAX_ENTRIES",
    "SOURCE_IMPORT_CACHE_PRUNE_TARGET",
    "SOURCE_IMPORT_CACHE_VERSION",
    "CachedSourceImportEntry",
    "SourceImportCache",
]
