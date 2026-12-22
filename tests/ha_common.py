"""Home Assistant test helpers, shared by the minimum and latest test releases.

Both releases are tested with Home Assistant's own pytest-homeassistant package.
"""

from __future__ import annotations

from typing import Any

from pytest_homeassistant.common import (
    MockConfigEntry,
    MockModule,
    async_fire_time_changed,
    mock_config_flow,
    mock_integration,
    mock_platform,
    mock_restore_cache,
    mock_restore_cache_with_extra_data,
)

__all__ = [
    "MockConfigEntry",
    "MockModule",
    "async_fire_time_changed",
    "device_info_fields",
    "mock_config_flow",
    "mock_integration",
    "mock_platform",
    "mock_restore_cache",
    "mock_restore_cache_with_extra_data",
]


def device_info_fields(info: Any) -> dict[str, Any]:
    """Return the fields set in a device info.

    Device infos are dataclasses; 2026.12 reports reading or unpacking them as a
    mapping.
    """
    return info.as_dict()
