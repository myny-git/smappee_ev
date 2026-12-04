"""Home Assistant test helpers from whichever test package is installed.

The minimum supported Home Assistant release (2026.10) is tested with
pytest-homeassistant-custom-component, which stopped at 2026.10.4. From 2026.12,
Home Assistant publishes its own pytest-homeassistant package, which CI uses to
test the latest release. Both provide the same helpers under different names.
"""

from __future__ import annotations

from typing import Any

try:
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
except ImportError:
    from pytest_homeassistant_custom_component.common import (  # type: ignore[no-redef]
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
    """Return the fields set in a device info, on every supported Home Assistant release.

    Home Assistant 2026.10 builds device infos as dicts. From 2026.11 they are
    dataclasses, and 2026.12 reports reading or unpacking them as a mapping.
    """
    return dict(info) if isinstance(info, dict) else info.as_dict()
