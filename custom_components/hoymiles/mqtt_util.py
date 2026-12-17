"""Shared MQTT helpers for the Hoymiles integration."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

from homeassistant.core import HomeAssistant

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

try:  # pragma: no cover - depends on HA version
    from homeassistant.components import mqtt
except ImportError:  # pragma: no cover
    mqtt = None  # type: ignore[assignment]


def topic(template: str, dev_id: str) -> str:
    """Render a topic template for a given device id."""
    return template.format(dev_id=dev_id)


def dumps(payload: Any) -> str:
    """Serialise a payload to compact JSON (or pass strings through)."""
    if isinstance(payload, str):
        return payload
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


def payload_to_text(payload: Any) -> str | None:
    """Normalise a received MQTT payload into a stripped ``str``.

    Home Assistant hands over a ``str`` for every payload that decodes as UTF-8
    and ``bytes`` only for the rest, so both must be accepted - calling
    ``.decode()`` unconditionally raises ``AttributeError`` on the common path.

    Returns ``None`` for undecodable or empty payloads; an empty payload is the
    MQTT way of deleting a retained message, not a value to act upon.
    """
    if isinstance(payload, bytes):
        try:
            payload = payload.decode()
        except UnicodeDecodeError:
            return None

    if not isinstance(payload, str):
        return None

    text = payload.strip()
    return text or None


async def async_publish(
    hass: HomeAssistant,
    topic_str: str,
    payload: Any,
    *,
    qos: int = 1,
    retain: bool = False,
    source: str | None = None,
) -> None:
    """Publish a payload through the Home Assistant MQTT integration.

    ``source`` is an optional tag for the Diagnostics page (``repeat:power_ctrl``
    etc.).  It never changes the message on the wire.
    """
    if mqtt is None:  # pragma: no cover
        raise RuntimeError("The MQTT integration is not available")
    text = dumps(payload)
    _remember_own(topic_str, text)
    token = None
    on_publish_result = None
    try:
        from .diag_log import on_publish_result as _on_result, on_publish_start

        on_publish_result = _on_result
        token = on_publish_start(hass, topic_str, text, retain=retain, source=source)
    except Exception:  # noqa: BLE001 - diagnostics must never break a publish
        pass
    try:
        await mqtt.async_publish(hass, topic_str, text, qos, retain)
    except Exception:
        if token is not None and on_publish_result is not None:
            try:
                on_publish_result(hass, token, False)
            except Exception:  # noqa: BLE001
                pass
        raise
    if token is not None and on_publish_result is not None:
        try:
            on_publish_result(hass, token, True)
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------------------
# Echo detection
# ---------------------------------------------------------------------------
# Every publish this integration makes comes back to its own subscribers - the
# broker echoes the message to whoever is listening, including us.  That is
# fine for the device, but it makes "count the messages on this topic" wrong:
# the virtual meter's own repeat would then drive the card's counter like a
# clock.  Every publish therefore leaves a (topic, text, monotonic) mark here,
# and a subscriber can tell an echo apart from someone else's message.
_OWN_TTL_S: float = 5.0
_own: dict[str, tuple[str, float]] = {}


def _remember_own(topic_str: str, text: str) -> None:
    _own[topic_str] = (text, time.monotonic())


def is_own_publish(topic_str: str, text: str, ttl: float = _OWN_TTL_S) -> bool:
    """Was ``text`` on ``topic_str`` published by this integration just now?"""
    record = _own.get(topic_str)
    if record is None:
        return False
    seen_text, seen_at = record
    return seen_text == text and (time.monotonic() - seen_at) < ttl


async def async_wait_for_message(
    hass: HomeAssistant,
    topic_str: str,
    *,
    timeout: float = 5.0,
    qos: int = 1,
) -> dict[str, Any] | None:
    """Subscribe to a topic, wait for the first JSON message, then unsubscribe.

    Returns the parsed payload, or ``None`` on timeout / parse failure.  This is
    used by the options flow and services to await an ack from the device.
    """
    if mqtt is None:  # pragma: no cover
        raise RuntimeError("The MQTT integration is not available")

    loop = asyncio.get_running_loop()
    future: asyncio.Future[dict[str, Any] | None] = loop.create_future()

    def _message_received(msg: Any) -> None:
        if future.done():
            return
        try:
            future.set_result(json.loads(msg.payload))
        except (ValueError, TypeError):
            future.set_result(None)

    unsub = await mqtt.async_subscribe(hass, topic_str, _message_received, qos)

    try:
        return await asyncio.wait_for(future, timeout=timeout)
    except asyncio.TimeoutError:
        _LOGGER.debug("Timeout waiting for a message on %s", topic_str)
        return None
    finally:
        unsub()


async def async_discover_dev_ids(
    hass: HomeAssistant, *, timeout: float = 3.0
) -> list[str]:
    """Collect device ids from the topics a unit can prove itself on.

    A unit counts as present if it appears on **either** anchor:

    * ``sensor/<dev>/attributes`` - retained, so it is there the instant we
      subscribe and it outlives the unit being switched off.  This is the one
      that answers "which units does this installation have".
    * ``sensor/<dev>/quick/state`` - the 1 s heartbeat, not retained.  It only
      speaks for a unit that is running right now, which covers the window
      after a power-up where the heartbeat is already flowing but the retained
      ``attributes`` document has not been published yet.

    Taking the union means neither gap hides a unit: an offline one is still
    remembered by its retained document, and a freshly booted one is caught by
    its heartbeat before it has announced anything.

    Deliberately **not** a discovery config: a config describes one optional
    control, so a unit without that control would be invisible despite talking
    to the broker.  The topics are merged, so a unit seen on both appears once.
    """
    if mqtt is None:  # pragma: no cover
        return []

    from .const import T_DISCOVERY_TOPICS  # noqa: PLC0415  (avoid cycles)

    found: set[str] = set()

    def _message_received(msg: Any) -> None:
        parts = str(msg.topic).split("/")
        # ``homeassistant/sensor/<dev_id>/{attributes,quick/state}`` -> parts[2].
        if len(parts) >= 4 and parts[2]:
            found.add(parts[2])

    unsubs = []
    try:
        for pattern in T_DISCOVERY_TOPICS:
            unsubs.append(
                await mqtt.async_subscribe(hass, pattern, _message_received, 1)
            )
        await asyncio.sleep(timeout)
    finally:
        for unsub in unsubs:
            unsub()

    return sorted(found)


__all__ = [
    "DOMAIN",
    "async_discover_dev_ids",
    "async_publish",
    "async_wait_for_message",
    "dumps",
    "payload_to_text",
    "topic",
]
