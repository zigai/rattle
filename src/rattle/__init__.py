# Copyright (c) Meta Platforms, Inc. and affiliates.
#
# This source code is licensed under the MIT license found in the
# LICENSE file in the root directory of this source tree.

"""Linting framework built on LibCST, with automatic fixes."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from rattle.__version__ import __version__
    from rattle.api import print_result, rattle_bytes, rattle_file, rattle_paths
    from rattle.ast import AstContext, AstParseError, AstProvider
    from rattle.config.models import Config, Options
    from rattle.diagnostics import CodePosition, CodeRange, FileContent, LintViolation, Result
    from rattle.formatting import Formatter
    from rattle.rule import Invalid, LintRule, RuleReference, RuleSetting, Valid
    from rattle.selectors import QualifiedRule, RuleNameSelector, Tags

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "AstContext": ("rattle.ast", "AstContext"),
    "AstParseError": ("rattle.ast", "AstParseError"),
    "AstProvider": ("rattle.ast", "AstProvider"),
    "CodePosition": ("rattle.diagnostics", "CodePosition"),
    "CodeRange": ("rattle.diagnostics", "CodeRange"),
    "Config": ("rattle.config.models", "Config"),
    "FileContent": ("rattle.diagnostics", "FileContent"),
    "Formatter": ("rattle.formatting", "Formatter"),
    "Invalid": ("rattle.rule", "Invalid"),
    "LintRule": ("rattle.rule", "LintRule"),
    "LintViolation": ("rattle.diagnostics", "LintViolation"),
    "Options": ("rattle.config.models", "Options"),
    "QualifiedRule": ("rattle.selectors", "QualifiedRule"),
    "Result": ("rattle.diagnostics", "Result"),
    "RuleNameSelector": ("rattle.selectors", "RuleNameSelector"),
    "RuleReference": ("rattle.rule", "RuleReference"),
    "RuleSetting": ("rattle.rule", "RuleSetting"),
    "Tags": ("rattle.selectors", "Tags"),
    "Valid": ("rattle.rule", "Valid"),
    "__version__": ("rattle.__version__", "__version__"),
    "print_result": ("rattle.api", "print_result"),
    "rattle_bytes": ("rattle.api", "rattle_bytes"),
    "rattle_file": ("rattle.api", "rattle_file"),
    "rattle_paths": ("rattle.api", "rattle_paths"),
}


def __getattr__(name: str) -> object:
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    value = getattr(import_module(module_name), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__})


__all__ = [
    "AstContext",
    "AstParseError",
    "AstProvider",
    "CodePosition",
    "CodeRange",
    "Config",
    "FileContent",
    "Formatter",
    "Invalid",
    "LintRule",
    "LintViolation",
    "Options",
    "QualifiedRule",
    "Result",
    "RuleNameSelector",
    "RuleReference",
    "RuleSetting",
    "Tags",
    "Valid",
    "__version__",
    "print_result",
    "rattle_bytes",
    "rattle_file",
    "rattle_paths",
]
