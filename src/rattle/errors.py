from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from rattle.config.models import RawConfig
    from rattle.selectors import RuleSelector


class RattleError(Exception):
    """Base exception for safe Rattle runtime failures."""


class ConfigError(ValueError):
    def __init__(self, msg: str, config: RawConfig | None = None) -> None:
        super().__init__(msg)
        self.config = config


class CollectionError(RuntimeError):
    def __init__(self, msg: str, rule: RuleSelector) -> None:
        super().__init__(msg)
        self.message = msg
        self.rule = rule

    def __reduce__(self) -> tuple[type[CollectionError], tuple[str, RuleSelector]]:
        return type(self), (self.message, self.rule)


class RattleExecutionError(RattleError):
    """Sanitized failure from an operation that cannot expose exception details."""

    def __init__(self, operation: str, error_type: str) -> None:
        self.operation = operation
        self.error_type = error_type
        super().__init__(f"{operation} failed ({error_type})")


class RattleFormatterError(RattleError):
    """Raised when an installed formatter cannot process source code."""


class RattleRuleExecutionError(RattleError):
    """Sanitized failure raised by a custom lint rule."""

    def __init__(self, error_type: str) -> None:
        self.error_type = error_type
        super().__init__(f"Lint rule failed ({error_type})")


__all__ = [
    "CollectionError",
    "ConfigError",
    "RattleError",
    "RattleExecutionError",
    "RattleFormatterError",
    "RattleRuleExecutionError",
]
