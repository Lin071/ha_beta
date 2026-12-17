"""WebSocket commands for the Diagnostics page.

One namespace, ``hoymiles/diagnostics/*``:

* ``summary``   - plain-language device status, feature check, storage and
  recent controls;
* ``log``       - filtered, paginated history read from the device's ring;
* ``subscribe`` - live stream of every message (including unsampled
  heartbeats) while the page is open;
* ``export``    - summary + raw entries for support / engineering;
* ``full``      - start or stop a temporary full-recording window (admin);
* ``clear``     - empty one device's log ring (admin);
* ``settings``  - read / update quota, sampling interval, retention (admin for
  writes).

The page itself never needs Home Assistant's admin-only ``mqtt/subscribe``:
history and live data come from this integration's own recorder, so viewing
the Diagnostics page works for ordinary users too.  Raw payload export and
mutating actions stay admin-only.
"""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback

from .const import DOMAIN
from .diag_log import (
    EXPORT_LIMIT_DEFAULT,
    EXPORT_LIMIT_MAX,
    HISTORY_LIMIT_DEFAULT,
    HISTORY_LIMIT_MAX,
    get_recorder,
)

_LOGGER = logging.getLogger(__name__)

WS_REGISTERED: str = "_diag_ws_registered"


def _require_admin(connection: Any, msg_id: int) -> bool:
    user = getattr(connection, "user", None)
    if user is None or not getattr(user, "is_admin", False):
        connection.send_error(
            msg_id,
            "unauthorized",
            "Administrator privileges are required for this action",
        )
        return False
    return True


@callback
def async_register(hass: HomeAssistant) -> None:
    """Register the diagnostics WebSocket commands once."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    if domain_data.get(WS_REGISTERED):
        return
    for command in (
        ws_diag_summary,
        ws_diag_log,
        ws_diag_subscribe,
        ws_diag_export,
        ws_diag_clear,
        ws_diag_settings,
    ):
        websocket_api.async_register_command(hass, command)
    domain_data[WS_REGISTERED] = True


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hoymiles/diagnostics/summary",
        vol.Required("dev_id"): str,
    }
)
@websocket_api.async_response
async def ws_diag_summary(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    recorder = get_recorder(hass)
    if recorder is None:
        connection.send_error(msg["id"], "not_ready", "Diagnostics recorder is not available")
        return
    if msg["dev_id"] not in recorder.devlogs and msg["dev_id"] not in recorder.known:
        connection.send_error(msg["id"], "not_found", "Unknown device")
        return
    try:
        result = await recorder.async_summary(msg["dev_id"])
    except Exception as err:  # noqa: BLE001 - report to the card, never crash the socket
        _LOGGER.debug("Unable to build diagnostics summary", exc_info=True)
        connection.send_error(msg["id"], "unknown_error", str(err))
        return
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hoymiles/diagnostics/log",
        vol.Required("dev_id"): str,
        vol.Optional("limit", default=HISTORY_LIMIT_DEFAULT): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=HISTORY_LIMIT_MAX)
        ),
        vol.Optional("before"): vol.Any(None, vol.Coerce(float)),
        vol.Optional("direction"): vol.Any(None, vol.In(["all", "rx", "tx", ""])),
        vol.Optional("search"): vol.Any(None, str),
        vol.Optional("since"): vol.Any(None, vol.Coerce(float)),
        vol.Optional("until"): vol.Any(None, vol.Coerce(float)),
    }
)
@websocket_api.async_response
async def ws_diag_log(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    recorder = get_recorder(hass)
    if recorder is None:
        connection.send_error(msg["id"], "not_ready", "Diagnostics recorder is not available")
        return
    direction = msg.get("direction")
    if direction in ("", "all"):
        direction = None
    try:
        result = await recorder.async_log(
            msg["dev_id"],
            limit=msg.get("limit", HISTORY_LIMIT_DEFAULT),
            before=msg.get("before"),
            direction=direction,
            search=msg.get("search"),
            since=msg.get("since"),
            until=msg.get("until"),
        )
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("Unable to read diagnostics log", exc_info=True)
        connection.send_error(msg["id"], "unknown_error", str(err))
        return
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hoymiles/diagnostics/subscribe",
        vol.Required("dev_id"): str,
        vol.Optional("since"): vol.Any(None, vol.Coerce(float)),
    }
)
@callback
def ws_diag_subscribe(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    recorder = get_recorder(hass)
    if recorder is None:
        connection.send_error(msg["id"], "not_ready", "Diagnostics recorder is not available")
        return
    dev_id = msg["dev_id"]

    @callback
    def _forward(entry: dict[str, Any]) -> None:
        connection.send_message(websocket_api.event_message(msg["id"], entry))

    since = msg.get("since")
    replay = recorder.recent_since(dev_id, float(since)) if since is not None else []
    unsub = recorder.async_add_listener(dev_id, _forward)
    connection.subscriptions[msg["id"]] = unsub
    connection.send_result(msg["id"])
    # Replay entries captured while the card was detached (e.g. another
    # dashboard view was open), then continue with the live stream.
    for entry in replay:
        connection.send_message(websocket_api.event_message(msg["id"], entry))


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hoymiles/diagnostics/export",
        vol.Required("dev_id"): str,
        vol.Optional("limit", default=EXPORT_LIMIT_DEFAULT): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=EXPORT_LIMIT_MAX)
        ),
        vol.Optional("direction"): vol.Any(None, vol.In(["all", "rx", "tx", ""])),
        vol.Optional("search"): vol.Any(None, str),
        vol.Optional("before"): vol.Any(None, vol.Coerce(float)),
    }
)
@websocket_api.async_response
async def ws_diag_export(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    if not _require_admin(connection, msg["id"]):
        return
    recorder = get_recorder(hass)
    if recorder is None:
        connection.send_error(msg["id"], "not_ready", "Diagnostics recorder is not available")
        return
    if msg["dev_id"] not in recorder.devlogs and msg["dev_id"] not in recorder.known:
        connection.send_error(msg["id"], "not_found", "Unknown device")
        return
    direction = msg.get("direction")
    if direction in ("", "all"):
        direction = None
    try:
        result = await recorder.async_export(
            msg["dev_id"],
            limit=msg.get("limit", EXPORT_LIMIT_DEFAULT),
            direction=direction,
            search=msg.get("search"),
            before=msg.get("before"),
        )
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("Unable to export diagnostics", exc_info=True)
        connection.send_error(msg["id"], "unknown_error", str(err))
        return
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hoymiles/diagnostics/clear",
        vol.Required("dev_id"): str,
    }
)
@websocket_api.async_response
async def ws_diag_clear(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    if not _require_admin(connection, msg["id"]):
        return
    recorder = get_recorder(hass)
    if recorder is None:
        connection.send_error(msg["id"], "not_ready", "Diagnostics recorder is not available")
        return
    try:
        await recorder.async_clear_device(msg["dev_id"])
    except Exception as err:  # noqa: BLE001
        connection.send_error(msg["id"], "unknown_error", str(err))
        return
    connection.send_result(msg["id"], {"cleared": True, "dev_id": msg["dev_id"]})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hoymiles/diagnostics/settings",
        vol.Optional("quota_bytes"): vol.All(vol.Coerce(int), vol.Range(min=1)),
        vol.Optional("sample_interval_s"): vol.All(vol.Coerce(int), vol.Range(min=0)),
        vol.Optional("retention_days"): vol.All(vol.Coerce(int), vol.Range(min=0)),
    }
)
@websocket_api.async_response
async def ws_diag_settings(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    recorder = get_recorder(hass)
    if recorder is None:
        connection.send_error(msg["id"], "not_ready", "Diagnostics recorder is not available")
        return
    updates = {
        key: msg[key]
        for key in ("quota_bytes", "sample_interval_s", "retention_days")
        if key in msg
    }
    if not updates:
        connection.send_result(msg["id"], dict(recorder.settings))
        return
    if not _require_admin(connection, msg["id"]):
        return
    try:
        settings = await recorder.async_update_settings(**updates)
    except Exception as err:  # noqa: BLE001
        connection.send_error(msg["id"], "unknown_error", str(err))
        return
    connection.send_result(msg["id"], settings)


__all__ = ["async_register", "WS_REGISTERED"]
