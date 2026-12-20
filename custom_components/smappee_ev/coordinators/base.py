"""Shared base helpers for coordinator mixins."""

from __future__ import annotations

from contextlib import suppress
from typing import Any


class CoordinatorMixin:
    """Allow mixins to reference runtime attributes supplied by the coordinator."""

    def __getattr__(self, name: str) -> Any:
        raise AttributeError(name)

    @staticmethod
    def _as_int(value: object, default: int | None = None) -> int | None:
        """Parse a numeric API value; booleans and other types give the default.

        Shared by every mixin: the station coordinator combines them, so a
        per-mixin version would silently be replaced by another one.
        """
        if isinstance(value, bool) or not isinstance(value, int | float | str):
            return default
        with suppress(TypeError, ValueError):
            return int(value)
        return default
