from __future__ import annotations

import ast
import base64
import hashlib
import inspect
import json
import os
import platform
import site
import sys
from collections.abc import Collection, Generator, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import cache
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from stat import S_ISREG

from rattle.cache.imports import CachedSourceImportEntry, SourceImportCache
from rattle.cache.models import CACHE_VERSION, ResultCacheEntry
from rattle.config.discovery import locate_configs
from rattle.config.models import Config, Options
from rattle.diagnostics import FileContent
from rattle.rule import LintRule

PathStatFingerprint = tuple[str, int, int, str | None]
_INSPECT_GETSOURCEFILE = inspect.getsourcefile
_STATEMENT_CONTAINER_ATTRS = ("body", "orelse", "finalbody", "handlers", "cases")


@cache
def _site_packages_prefixes() -> tuple[str, ...]:
    candidates: list[str] = list(site.getsitepackages())
    if user_site := site.getusersitepackages():
        candidates.append(user_site)
    resolved: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        try:
            prefix = f"{Path(candidate).resolve().as_posix().rstrip('/')}/"
        except OSError:
            continue
        if prefix not in seen:
            seen.add(prefix)
            resolved.append(prefix)
    return tuple(resolved)


def _is_site_packages_path(path: Path) -> bool:
    posix = path.as_posix()
    return any(posix.startswith(prefix) for prefix in _site_packages_prefixes())


@dataclass(frozen=True)
class _ParsedImports:
    absolute_modules: tuple[str, ...]
    relative_imports: tuple[tuple[int, str, tuple[str, ...]], ...]


_PARSED_IMPORTS_BY_HASH: dict[str, _ParsedImports] = {}


@dataclass
class _FingerprintSession:
    resolved_paths: dict[Path, Path] = field(default_factory=dict)
    path_stats: dict[Path, PathStatFingerprint] = field(default_factory=dict)
    path_stats_by_str: dict[str, PathStatFingerprint] = field(default_factory=dict)
    dir_py_files: dict[Path, tuple[Path, ...]] = field(default_factory=dict)
    module_source_paths: dict[str, Path | None] = field(default_factory=dict)
    module_paths: dict[str, frozenset[Path]] = field(default_factory=dict)
    relative_paths: dict[tuple[Path, str], frozenset[Path]] = field(default_factory=dict)
    source_imports: dict[Path, frozenset[Path]] = field(default_factory=dict)
    rule_source_fps: dict[tuple[type[LintRule], Path | None], tuple[PathStatFingerprint, ...]] = (
        field(default_factory=dict)
    )
    rule_fps: dict[tuple[type[LintRule], tuple[tuple[str, object], ...]], tuple[object, ...]] = (
        field(default_factory=dict)
    )
    rule_set_fps: dict[
        tuple[tuple[type[LintRule], tuple[tuple[str, object], ...]], ...],
        tuple[list[object], str | None],
    ] = field(default_factory=dict)
    config_paths_by_dir: dict[Path, list[Path]] = field(default_factory=dict)
    verified_rule_hashes: set[str] = field(default_factory=set)
    source_import_cache: SourceImportCache | None = None

    def bind_cache_root(self, cache_root: Path | None) -> None:
        if cache_root is not None and self.source_import_cache is None:
            self.source_import_cache = SourceImportCache(cache_root)

    def flush_source_import_cache(self) -> None:
        if self.source_import_cache is not None:
            self.source_import_cache.flush()

    def resolve_path(self, path: Path) -> Path:
        resolved = self.resolved_paths.get(path)
        if resolved is None:
            resolved = path.resolve()
            self.resolved_paths[path] = resolved
            self.resolved_paths[resolved] = resolved
        return resolved


_ACTIVE_FINGERPRINT_SESSION: ContextVar[_FingerprintSession | None] = ContextVar(
    "rattle_fingerprint_session",
    default=None,
)


@contextmanager
def _fingerprint_session(
    session: _FingerprintSession | None = None,
    *,
    cache_root: Path | None = None,
) -> Generator[_FingerprintSession]:
    owns_session = False
    if session is None:
        existing = _ACTIVE_FINGERPRINT_SESSION.get()
        if existing is not None:
            existing.bind_cache_root(cache_root)
            yield existing
            return
        session = _FingerprintSession()
        owns_session = True
    session.bind_cache_root(cache_root)
    token = _ACTIVE_FINGERPRINT_SESSION.set(session)
    try:
        yield session
    finally:
        _ACTIVE_FINGERPRINT_SESSION.reset(token)
        if owns_session:
            session.flush_source_import_cache()


def _jsonable_option_value(value: object) -> object:
    if isinstance(value, list):
        return tuple(value)
    return value


def _stat_path_with_bytes(
    path: Path,
    session: _FingerprintSession | None = None,
) -> tuple[PathStatFingerprint, bytes | None, _ParsedImports | None]:
    posix = path.as_posix()
    try:
        stat = path.stat()
        if S_ISREG(stat.st_mode):
            raw = path.read_bytes()
            digest = hashlib.sha256(raw).hexdigest()
            source_hash: str | None = digest
            import_cache = session.source_import_cache if session is not None else None
            if import_cache is not None:
                cached = import_cache.get(posix, stat.st_mtime_ns, stat.st_size, digest)
                if cached is not None:
                    parsed = _ParsedImports(
                        absolute_modules=cached.absolute_modules,
                        relative_imports=cached.relative_imports,
                    )
                    _PARSED_IMPORTS_BY_HASH.setdefault(digest, parsed)
                    return (
                        (posix, stat.st_mtime_ns, stat.st_size, digest),
                        raw,
                        parsed,
                    )
        else:
            raw = None
            source_hash = None
    except OSError:
        return (posix, -1, -1, None), None, None
    return (posix, stat.st_mtime_ns, stat.st_size, source_hash), raw, None


def _path_stat_fingerprint(path: Path | None) -> PathStatFingerprint | None:
    if path is None:
        return None

    session = _ACTIVE_FINGERPRINT_SESSION.get()
    if session is not None and (cached := session.path_stats.get(path)) is not None:
        return cached

    fingerprint, _, _ = _stat_path_with_bytes(path, session)
    if session is not None:
        session.path_stats[path] = fingerprint
        session.path_stats_by_str[fingerprint[0]] = fingerprint
    return fingerprint


@cache
def _package_version(package_name: str) -> str | None:
    try:
        return version(package_name)
    except PackageNotFoundError:
        return None


def _runtime_fingerprint() -> tuple[tuple[str, str | None], ...]:
    return (
        ("python", platform.python_version()),
        ("rattle-lint", _package_version("rattle-lint")),
        ("libcst", _package_version("libcst")),
    )


def _rule_source_path(rule_type: type[LintRule]) -> Path | None:
    try:
        source_path = inspect.getsourcefile(rule_type)
    except TypeError:
        source_path = None

    if source_path is None:
        for value in rule_type.__dict__.values():
            if inspect.isfunction(value):
                source_path = value.__code__.co_filename
                break

    if not source_path:
        return None
    raw_path = Path(source_path)
    session = _ACTIVE_FINGERPRINT_SESSION.get()
    return session.resolve_path(raw_path) if session is not None else raw_path.resolve()


def _rule_settings_key(rule: LintRule) -> tuple[tuple[str, object], ...]:
    if not rule.settings:
        return ()
    return tuple(
        sorted((name, _jsonable_option_value(value)) for name, value in rule.settings.items())
    )


def rule_cache_fingerprint(rule: LintRule) -> tuple[object, ...]:
    with _fingerprint_session() as session:
        rule_type = type(rule)
        settings_key = _rule_settings_key(rule)
        cache_key = (rule_type, settings_key)
        if (cached := session.rule_fps.get(cache_key)) is not None:
            return cached

        resolved_source_path = _rule_source_path(rule_type)
        fingerprint: tuple[object, ...] = (
            rule_type.__module__,
            rule_type.__qualname__,
            _path_stat_fingerprint(resolved_source_path),
            _path_stat_fingerprint(resolved_source_path.parent if resolved_source_path else None),
            _rule_source_fingerprints(rule_type, resolved_source_path),
            settings_key,
        )
        session.rule_fps[cache_key] = fingerprint
        return fingerprint


def _rule_fingerprints_and_hash(
    rules: Collection[LintRule],
) -> tuple[list[object], str | None]:
    with _fingerprint_session() as session:
        key = tuple((type(rule), _rule_settings_key(rule)) for rule in rules)
        if (cached := session.rule_set_fps.get(key)) is not None:
            return cached

        fingerprints: list[object] = [rule_cache_fingerprint(rule) for rule in rules]
        fingerprint_hash = _rule_fingerprint_hash(fingerprints)
        result = (fingerprints, fingerprint_hash)
        session.rule_set_fps[key] = result
        return result


def _module_source_path(module: object, session: _FingerprintSession) -> Path | None:
    if inspect.getsourcefile is _INSPECT_GETSOURCEFILE:
        raw_file = getattr(module, "__file__", None)
        if isinstance(raw_file, str) and raw_file.endswith(".py"):
            path = Path(raw_file)
            if path.exists():
                resolved = session.resolve_path(path)
                return None if _is_site_packages_path(resolved) else resolved
    try:
        source_path = inspect.getsourcefile(module)  # type: ignore[arg-type]
    except TypeError:
        return None
    if not source_path:
        return None
    resolved = session.resolve_path(Path(source_path))
    if inspect.getsourcefile is _INSPECT_GETSOURCEFILE and _is_site_packages_path(resolved):
        return None
    return resolved


def _imported_module_paths(module_name: str) -> frozenset[Path]:
    package_name = module_name.partition(".")[0]
    if not package_name or package_name in sys.stdlib_module_names or package_name == "libcst":
        return frozenset()

    session = _ACTIVE_FINGERPRINT_SESSION.get()
    if session is not None and (cached := session.module_paths.get(module_name)) is not None:
        return cached

    local_session = session or _FingerprintSession()
    paths: set[Path] = set()
    parts = module_name.split(".")
    use_module_cache = session is not None and inspect.getsourcefile is _INSPECT_GETSOURCEFILE
    for end in range(1, len(parts) + 1):
        prefix = ".".join(parts[:end])
        if use_module_cache and prefix in local_session.module_source_paths:
            resolved = local_session.module_source_paths[prefix]
        else:
            module = sys.modules.get(prefix)
            if module is None:
                continue
            resolved = _module_source_path(module, local_session)
            if use_module_cache:
                local_session.module_source_paths[prefix] = resolved
        if resolved is not None:
            paths.add(resolved)
    result = frozenset(paths)
    if session is not None:
        session.module_paths[module_name] = result
    return result


def _relative_import_paths(directory: Path, module_name: str) -> frozenset[Path]:
    session = _ACTIVE_FINGERPRINT_SESSION.get()
    cache_key = (directory, module_name)
    if session is not None and (cached := session.relative_paths.get(cache_key)) is not None:
        return cached

    local_session = session or _FingerprintSession()
    paths: set[Path] = set()
    package_path = directory / "__init__.py"
    if package_path.is_file():
        paths.add(local_session.resolve_path(package_path))
    current = directory
    for part in module_name.split(".") if module_name else ():
        current /= part
        package_path = current / "__init__.py"
        if package_path.is_file():
            paths.add(local_session.resolve_path(package_path))
    module_path = current.with_suffix(".py")
    if module_name and module_path.is_file():
        paths.add(local_session.resolve_path(module_path))
    result = frozenset(paths)
    if session is not None:
        session.relative_paths[cache_key] = result
    return result


def _iter_import_nodes(tree: ast.Module) -> Iterator[ast.Import | ast.ImportFrom]:
    stack: list[ast.AST] = list(tree.body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            yield node
            continue
        for attr in _STATEMENT_CONTAINER_ATTRS:
            children = getattr(node, attr, None)
            if isinstance(children, list):
                stack.extend(children)


def _is_tracked_module_name(name: str) -> bool:
    package = name.partition(".")[0]
    return bool(package) and package not in sys.stdlib_module_names and package != "libcst"


def _parse_source_imports(source_hash: str, source: bytes) -> _ParsedImports:
    cached = _PARSED_IMPORTS_BY_HASH.get(source_hash)
    if cached is not None:
        return cached

    abs_modules: dict[str, None] = {}
    rel_imports: list[tuple[int, str, tuple[str, ...]]] = []

    for node in _iter_import_nodes(ast.parse(source)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _is_tracked_module_name(alias.name):
                    abs_modules[alias.name] = None
        elif not node.level:
            if node.module and _is_tracked_module_name(node.module):
                abs_modules[node.module] = None
            for alias in node.names:
                candidate = f"{node.module}.{alias.name}"
                if _is_tracked_module_name(candidate):
                    abs_modules[candidate] = None
        else:
            rel_imports.append(
                (node.level, node.module or "", tuple(alias.name for alias in node.names))
            )

    parsed = _ParsedImports(
        absolute_modules=tuple(abs_modules),
        relative_imports=tuple(rel_imports),
    )
    _PARSED_IMPORTS_BY_HASH[source_hash] = parsed
    return parsed


def _record_source_import_entry(
    session: _FingerprintSession | None,
    fingerprint: PathStatFingerprint | None,
    source_hash: str | None,
    parsed: _ParsedImports,
) -> None:
    if (
        session is None
        or session.source_import_cache is None
        or fingerprint is None
        or fingerprint[1] < 0
        or fingerprint[2] < 0
        or source_hash is None
    ):
        return
    session.source_import_cache.put(
        fingerprint[0],
        CachedSourceImportEntry(
            mtime_ns=fingerprint[1],
            size=fingerprint[2],
            source_hash=source_hash,
            absolute_modules=parsed.absolute_modules,
            relative_imports=parsed.relative_imports,
        ),
    )


def _load_parsed_imports(
    source_path: Path,
    *,
    source_hash: str | None,
    source_bytes: bytes | None,
    parsed_imports: _ParsedImports | None,
) -> tuple[_ParsedImports, str]:
    if parsed_imports is not None:
        return parsed_imports, source_hash or ""
    if source_hash is not None and source_hash in _PARSED_IMPORTS_BY_HASH:
        return _PARSED_IMPORTS_BY_HASH[source_hash], source_hash
    raw = source_bytes if source_bytes is not None else source_path.read_bytes()
    digest = source_hash or hashlib.sha256(raw).hexdigest()
    return _parse_source_imports(digest, raw), digest


def _source_import_paths(
    source_path: Path,
    *,
    fingerprint: PathStatFingerprint | None = None,
    source_hash: str | None = None,
    source_bytes: bytes | None = None,
    parsed_imports: _ParsedImports | None = None,
) -> frozenset[Path]:
    session = _ACTIVE_FINGERPRINT_SESSION.get()
    if session is not None and (cached := session.source_imports.get(source_path)) is not None:
        return cached

    effective_hash = (
        source_hash if source_hash is not None else (fingerprint[3] if fingerprint else None)
    )
    try:
        parsed, digest = _load_parsed_imports(
            source_path,
            source_hash=effective_hash,
            source_bytes=source_bytes,
            parsed_imports=parsed_imports,
        )
    except (OSError, SyntaxError):
        if session is not None and session.source_import_cache is not None:
            session.source_import_cache.remove(source_path.as_posix())
        return frozenset()

    if parsed_imports is None:
        _record_source_import_entry(session, fingerprint, digest or effective_hash, parsed)

    paths: set[Path] = set()
    for module_name in parsed.absolute_modules:
        paths.update(_imported_module_paths(module_name))

    for level, module_name, alias_names in parsed.relative_imports:
        directory = source_path.parent
        for _level in range(level - 1):
            directory = directory.parent
        paths.update(_relative_import_paths(directory, module_name))
        for alias_name in alias_names:
            imported_name = f"{module_name}.{alias_name}" if module_name else alias_name
            paths.update(_relative_import_paths(directory, imported_name))

    result = frozenset(paths)
    if session is not None:
        session.source_imports[source_path] = result
    return result


def _dir_python_files(directory: Path, session: _FingerprintSession) -> tuple[Path, ...]:
    cached = session.dir_py_files.get(directory)
    if cached is not None:
        return cached
    try:
        files = tuple(session.resolve_path(path) for path in directory.glob("*.py"))
    except OSError:
        files = ()
    session.dir_py_files[directory] = files
    return files


def _rule_source_fingerprints(
    rule_type: type[LintRule],
    source_path: Path | None,
) -> tuple[PathStatFingerprint, ...]:
    with _fingerprint_session() as session:
        cache_key = (rule_type, source_path)
        if (cached := session.rule_source_fps.get(cache_key)) is not None:
            return cached

        paths: set[Path] = (
            set(_dir_python_files(source_path.parent, session)) if source_path else set()
        )
        for base_type in rule_type.__mro__:
            if issubclass(base_type, LintRule) and (base_path := _rule_source_path(base_type)):
                paths.add(base_path)

        fingerprints: dict[Path, PathStatFingerprint] = {}
        while paths:
            path = session.resolve_path(paths.pop())
            if path in fingerprints:
                continue
            cached_fp = session.path_stats.get(path)
            if cached_fp is not None:
                fingerprint = cached_fp
                raw_bytes: bytes | None = None
                parsed_imports: _ParsedImports | None = None
            else:
                fingerprint, raw_bytes, parsed_imports = _stat_path_with_bytes(path, session)
                session.path_stats[path] = fingerprint
                session.path_stats_by_str[fingerprint[0]] = fingerprint
            fingerprints[path] = fingerprint
            imported = _source_import_paths(
                path,
                fingerprint=fingerprint,
                source_bytes=raw_bytes,
                parsed_imports=parsed_imports,
            )
            paths.update(imported - fingerprints.keys())

        result = tuple(fingerprints[path] for path in sorted(fingerprints))
        session.rule_source_fps[cache_key] = result
        return result


def _clean_cache_key(
    path: Path,
    stat: os.stat_result,
    config: Config,
    *,
    include_diff: bool,
) -> str:
    payload: dict[str, object] = {
        "version": CACHE_VERSION,
        "runtime": _runtime_fingerprint(),
        "path": path.as_posix(),
        "mtime_ns": stat.st_mtime_ns,
        "size": stat.st_size,
        "source_hash": hashlib.sha256(path.read_bytes()).hexdigest(),
        "include_diff": include_diff,
        "root": config.root.as_posix(),
        "enable_root_import": config.enable_root_import.as_posix()
        if isinstance(config.enable_root_import, Path)
        else config.enable_root_import,
        "rule_imports": [str(selector) for selector in config.rule_imports],
        "enable": [str(selector) for selector in config.enable],
        "disable": [str(selector) for selector in config.disable],
        "options": [
            (
                rule_name,
                sorted(
                    (option_name, _jsonable_option_value(value))
                    for option_name, value in options.items()
                ),
            )
            for rule_name, options in sorted(config.options.items())
        ],
        "tags": [config.tags.include, config.tags.exclude],
        "python_version": str(config.python_version) if config.python_version is not None else None,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    return hashlib.sha256(encoded).hexdigest()


def _option_selectors_for_cache(options: Options | None) -> tuple[object, ...]:
    if options is None:
        return ()
    return (
        options.config_file.resolve().as_posix() if options.config_file else None,
        tuple(options.exclude),
        tuple(options.extend_exclude),
        str(options.tags) if options.tags else None,
        tuple(str(rule) for rule in options.rules),
        options.output_format.value if options.output_format else None,
        options.output_template,
    )


def _config_path_fingerprints(
    path: Path,
    *,
    options: Options | None,
) -> tuple[PathStatFingerprint, ...]:
    if options and options.config_file:
        config_paths: list[Path] = [options.config_file]
    else:
        session = _ACTIVE_FINGERPRINT_SESSION.get()
        if session is not None:
            directory = path if path.is_dir() else path.parent
            cached_configs = session.config_paths_by_dir.get(directory)
            if cached_configs is None:
                cached_configs = locate_configs(directory)
                session.config_paths_by_dir[directory] = cached_configs
            config_paths = cached_configs
        else:
            config_paths = locate_configs(path)
    return tuple(
        fingerprint
        for config_path in config_paths
        if (fingerprint := _path_stat_fingerprint(config_path)) is not None
    )


def _clean_status_cache_key(
    path: Path,
    stat: os.stat_result,
    *,
    options: Options | None,
    explicit_path: bool,
    include_diff: bool,
    config_fingerprints: tuple[PathStatFingerprint, ...],
) -> str:
    payload: dict[str, object] = {
        "version": CACHE_VERSION,
        "kind": "clean-status",
        "runtime": _runtime_fingerprint(),
        "path": path.as_posix(),
        "mtime_ns": stat.st_mtime_ns,
        "size": stat.st_size,
        "source_hash": hashlib.sha256(path.read_bytes()).hexdigest(),
        "include_diff": include_diff,
        "explicit_path": explicit_path,
        "options": _option_selectors_for_cache(options),
        "config_fingerprints": config_fingerprints,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    return hashlib.sha256(encoded).hexdigest()


def _fingerprint_matches(raw_fingerprint: object) -> bool:
    if not isinstance(raw_fingerprint, list | tuple) or len(raw_fingerprint) < 4:
        return False

    for raw_path_stat in (raw_fingerprint[2], raw_fingerprint[3]):
        if not _path_stat_fingerprint_matches(raw_path_stat):
            return False

    if len(raw_fingerprint) >= 6:
        raw_sibling_stats = raw_fingerprint[4]
        if not isinstance(raw_sibling_stats, list | tuple):
            return False
        for raw_path_stat in raw_sibling_stats:
            if not _path_stat_fingerprint_matches(raw_path_stat):
                return False

    return True


def _path_stat_fingerprint_matches(raw_path_stat: object) -> bool:
    if (
        not isinstance(raw_path_stat, list | tuple)
        or len(raw_path_stat) != 4
        or not isinstance(raw_path_stat[0], str)
    ):
        return False
    raw_path = raw_path_stat[0]
    session = _ACTIVE_FINGERPRINT_SESSION.get()
    if session is not None and (cached := session.path_stats_by_str.get(raw_path)) is not None:
        return (
            cached[0] == raw_path
            and cached[1] == raw_path_stat[1]
            and cached[2] == raw_path_stat[2]
            and cached[3] == raw_path_stat[3]
        )
    current = _path_stat_fingerprint(Path(raw_path))
    if current is None:
        return False
    if session is not None:
        session.path_stats_by_str[raw_path] = current
    return (
        current[0] == raw_path
        and current[1] == raw_path_stat[1]
        and current[2] == raw_path_stat[2]
        and current[3] == raw_path_stat[3]
    )


def _rule_fingerprints_match(raw_fingerprints: object) -> bool:
    if not isinstance(raw_fingerprints, list):
        return False
    with _fingerprint_session():
        return all(_fingerprint_matches(raw_fingerprint) for raw_fingerprint in raw_fingerprints)


def _rule_fingerprint_hash(raw_fingerprints: object) -> str | None:
    if not isinstance(raw_fingerprints, list):
        return None
    try:
        encoded = json.dumps(raw_fingerprints, sort_keys=True, separators=(",", ":")).encode()
    except TypeError:
        return None
    return hashlib.sha256(encoded).hexdigest()


def _cached_result_entry_matches_current_rules(
    entry: ResultCacheEntry,
    rules: Collection[LintRule],
) -> bool:
    with _fingerprint_session() as session:
        if not _cached_rule_set_matches_current(entry, rules):
            return False
        if (
            entry.rule_fingerprint_hash
            and entry.rule_fingerprint_hash in session.verified_rule_hashes
        ):
            return True
        if not _rule_fingerprints_match(entry.rule_fingerprints):
            return False
        if entry.rule_fingerprint_hash:
            session.verified_rule_hashes.add(entry.rule_fingerprint_hash)
        return True


def _cached_rule_set_matches_current(
    entry: ResultCacheEntry,
    rules: Collection[LintRule],
) -> bool:
    _, current_rule_fingerprint_hash = _rule_fingerprints_and_hash(rules)
    entry_rule_fingerprint_hash = entry.rule_fingerprint_hash
    if entry_rule_fingerprint_hash is None:
        entry_rule_fingerprint_hash = _rule_fingerprint_hash(entry.rule_fingerprints)
    return (
        current_rule_fingerprint_hash is not None
        and entry_rule_fingerprint_hash == current_rule_fingerprint_hash
    )


def _decode_cached_source(entry: ResultCacheEntry) -> FileContent | None:
    if entry.source is None:
        return None

    try:
        return base64.b64decode(entry.source, validate=True)
    except ValueError:
        return None


__all__ = ["rule_cache_fingerprint"]
