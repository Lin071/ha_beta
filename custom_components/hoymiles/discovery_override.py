"""Adapt the firmware's MQTT discovery payloads to Home Assistant's schemas.

The firmware registers a handful of entities itself through MQTT discovery
(see 《禾迈微储MQTT协议开发指南》§1, §3, §5, §6, §8).  Some of those payloads do
not satisfy Home Assistant's per-domain schema, or they miss keys that are
needed for a good user experience (statistics, availability, ...).

Changing a payload normally means re-flashing the device, but discovery is
nothing more than a **retained payload on a topic**.  The integration therefore
patches the payload in place: it subscribes to the discovery topics of its own
device, rewrites the JSON when something is off and republishes it with
``retain=True``.

Every patch is **idempotent and guarded**: a payload that is already compliant is
left untouched and *not* republished.  That makes this layer a no-op as soon as
the firmware itself is fixed, and it can be deleted then.

Patches
-------
``switch/<dev_id>``
    * add ``command_topic`` when it is missing.  Firmware <= 1.3.101 commented
      the key out, which made Home Assistant reject the whole payload with
      ``required key not provided @ data['command_topic']``.
    * remove ``state_topic`` when there is no ``value_template``.  The referenced
      topic (``device/state``) carries a nested JSON document, so the switch
      could never resolve to ``ON``/``OFF`` and its state stayed ``unknown``
      forever.  The entity becomes optimistic, which matches the hardware:
      ``ON`` wakes the device, ``OFF`` puts it to sleep, and there is no
      readable power state to report.
``select/<dev_id>/ems_mode``
    * rewrite ``state_topic`` to an integration owned topic *and* drop the
      firmware's ``value_template``.  The firmware binds the select to
      ``event/state``, whose retained payload is a boot snapshot that a mode
      command does not refresh - the picker therefore showed ``general`` while
      the unit was really in ``tou_plan``.  ``coordinator.py`` keeps the
      integration's topic in sync with the last commanded value and with the
      mode the device reports in ``event/state`` / ``system/state``.
``sensor/<dev_id>/soc``, ``sensor/<dev_id>/bat_p``
    * add ``state_class: measurement`` so Home Assistant records long term
      statistics for them.
``number/<dev_id>/phase_output_power``
    * add ``command_template``.  The firmware expects
      ``{"phase_a":..,"phase_b":..,"phase_c":..}``, but a plain ``number``
      entity can only publish the slider value, which made the entity unusable.
      The template wraps the value and applies it to all three phases; per phase
      control is offered by ``number.py`` and ``hoymiles.set_phase_output_power``.
``number/<dev_id>/power_ctrl``, ``number/<dev_id>/output_power``,
``button/<dev_id>/reboot``
    * functionally untouched, only made availability aware.

Stale configs
    * every discovery object listed in
      :data:`const.LEGACY_DISCOVERY_OBJECTS` is **deleted** (empty retained
      payload) instead of patched.  An older firmware shipped a ``text`` entity
      per TOU day (``tou_day1`` .. ``tou_day8``) plus ``tou_week_plan``, using
      ``"mode": "textarea"`` - not a valid Home Assistant ``TextMode``, so the
      config was rejected on every single start.  The current firmware exposes
      the TOU plan through ``sensor/<dev_id>/tou_day_plan/set`` instead, so
      nothing is lost by removing them.

All patched payloads
    * get ``availability_topic`` + ``payload_available`` /
      ``payload_not_available``.  ``coordinator.py`` keeps that topic in sync
      with the data it receives, so the firmware entities turn ``unavailable``
      when the device stops pushing data instead of showing a stale value.
    * **role gated objects** (``FIRMWARE_ROLE_GATED``) get a second availability
      entry pointing at a role topic instead: §7-§12, §15-§26 and §39 are
      主机和单机 (or, for the per-phase ceiling, 仅多相主机).  ``coordinator.py``
      publishes ``offline`` on that topic when the unit reports ``role: slave``,
      which turns the entity unavailable - the only way to disable a discovery
      entity this integration does not own.  Both entries use the list form with
      ``availability_mode: all``, because a scalar ``availability_topic`` cannot
      be combined with the list.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any, Callable, Final

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.storage import Store
from homeassistant.util import slugify

from . import mqtt_util
from .const import (
    DISCOVERY_PREFIX,
    DOMAIN,
    FIRMWARE_DISCOVERY_TOPICS,
    FIRMWARE_ROLE_GATED,
    LEGACY_DISCOVERY_OBJECTS,
    PAYLOAD_AVAILABLE,
    PAYLOAD_NOT_AVAILABLE,
    ROLE_MASTER_ONLY,
    ROLE_MASTER_SINGLE,
    ROLE_MULTIPHASE_MASTER,
    T_AVAILABILITY,
    T_ATTRIBUTES,
    T_EMS_MODE_STATE,
    T_GROUP_META,
    T_MASTER_AVAILABILITY,
    T_PHASE_AVAILABILITY,
    T_ROLE_AVAILABILITY,
    T_SWITCH_SET,
    ems_modes_for_role,
)

_LOGGER = logging.getLogger(__name__)

# A ``number`` command template that turns the slider value into the JSON object
# the firmware parses in ``HmMqttApplyPhaseOutputPowerPayload``.
PHASE_COMMAND_TEMPLATE = (
    '{"phase_a":{{ value }},"phase_b":{{ value }},"phase_c":{{ value }}}'
)

# A patch returns True when it modified the payload.
PatchFn = Callable[[str, dict[str, Any]], bool]

# ---------------------------------------------------------------------------
# Capability discovery
# ---------------------------------------------------------------------------
# V0.6.2 does not describe the device's feature set anywhere except in the
# discovery configs it publishes: a unit with no battery fan simply never
# publishes ``fan_mode/config``, and one without a PV limit never publishes
# ``pv_power/config``.  Treating the set of config topics that arrived as the
# capability list is therefore exact, and it keeps working for models that do
# not exist yet - unlike a hard-coded model table.
#
# Keys are the discovery object name, e.g. ``fan_mode``.
CapabilityListener = Callable[[frozenset[str]], None]

# How far back from the ``attributes`` message a fresh config may have arrived
# and still count as part of the same profile.
#
# The two are separate MQTT messages with no ordering guarantee, so a config can
# land first - measured on MSA-280519991122: one ``input_power/config`` at
# 6.0 s and the ``attributes`` at 6.0 s, i.e. the same 100 ms.  Six seconds
# covers that race with room to spare.
#
# It has to stay **short**: the unit re-announces ``attributes`` every ~14 s and
# each burst is followed by ~12 s of configs, so a wider window would simply
# keep counting the previous burst for ever.  The only case that could be hurt
# is a profile change that does *not* restart the device, where the old burst
# is seconds away from the new announcement - and a protocol or role switch
# always reconnects, which is a far longer gap than this.
CAP_BURST_S: Final = 6.0

# How long the echo of our own discovery publish is expected to come back.  The
# broker delivers it within milliseconds, but the publish is fire-and-forget, so
# the window is generous while still being short enough that a guard left behind
# by a broker that does not echo can never swallow the device's next publish.
OWN_PUBLISH_GRACE_SECONDS: float = 10.0

# How long to wait before renaming a device's collapsed number entities.  The
# discovery payload is handled in the event loop while the entity itself is added
# by the MQTT platform a moment later, so the registry has nothing to find until
# then.  A miss is not fatal: the device republishes its config on every
# reconnect, and the rename runs again (it is a no-op once done).
NUMBER_MIGRATE_DELAY: Final = 5.0

# Discovery objects whose firmware entity is replaced by integration entities.
#
# V0.6.2 published one config per control, whose command topic took an object:
#   soc_limit/set  -> {"soc_h": 100, "soc_l": 10}
#   fan_speed/set  -> {"pcs": 5, "bat": 5}
# A Home Assistant ``number`` entity can only publish one scalar, so the
# firmware's own entity sent ``100`` / ``5`` and the firmware's JSON parser then
# found no ``soc_h`` / ``pcs`` key and dropped the command.
#
# V0.6.4 removed those topics: the cut-offs are two scalar numbers (§33 - §36),
# and the fan / heater / fine block are described by a ``meta`` topic with one
# ``set`` topic taking an object (§37 - §42).  Any retained config still on the
# broker for the old objects is therefore deleted, and their entities are
# created by number.py / select.py / switch.py instead.
SUPERSEDED_DISCOVERY_OBJECTS: tuple[str, ...] = (
    "number/{dev_id}/soc_limit",
    "number/{dev_id}/fan_speed",
    "select/{dev_id}/fan_mode",
    "number/{dev_id}/heat_power",
    "number/{dev_id}/pv_power",
    # V0.6.5 §11: the virtual meter stopped being a firmware entity.  The unit
    # now describes it with ``homeassistant/<dev_id>/meter_ctrl/meta`` and the
    # integration creates the three numbers itself (``number.py``), because one
    # ``number`` entity could never carry ``power`` *and* the two cumulative
    # energy readings behind one object-taking ``set`` topic.  The retained
    # ``number/<dev_id>/meter_ctrl/config`` from older firmware is deleted, or
    # Home Assistant keeps a dead fifth entity next to the three real ones.
    "number/{dev_id}/meter_ctrl",
    # V0.6.7 §29/§30: the feed-in ceiling stopped being a scalar firmware entity.
    # It is now a ``meta`` group with an ``enable`` switch and a limit behind one
    # object-taking ``set`` topic, so the entities are created by number.py /
    # switch.py.  The old ``number/<dev_id>/feed_power/config`` (whose scalar
    # command the new firmware would parse as a broken object) is deleted.
    "number/{dev_id}/feed_power",
)


def _patch_switch(dev_id: str, payload: dict[str, Any]) -> bool:
    """Fix the ``switch`` discovery payload (P0-1)."""
    changed = False

    if not payload.get("command_topic"):
        payload["command_topic"] = T_SWITCH_SET.format(dev_id=dev_id)
        changed = True

    # Only drop the state topic when the payload cannot extract ON/OFF from it -
    # if the firmware ever ships a proper value_template we keep it.
    if payload.get("state_topic") and not payload.get("value_template"):
        payload.pop("state_topic", None)
        changed = True

    return changed


def _patch_ems_mode(dev_id: str, payload: dict[str, Any]) -> bool:
    """Point the EMS mode select at the topic this integration keeps in sync.

    The firmware ships a state topic of its own -
    ``homeassistant/sensor/<SN>/event/state`` with
    ``value_template: {{ value_json.ems_mode }}`` - and it looks right, which is
    why the patch used to skip it.  It is not: the retained copy of
    ``event/state`` is the snapshot from the last boot, and a **mode command does
    not refresh it**.  Measured on MSA-280519991122 (2026-11-30): the unit had
    been running ``tou_plan`` for minutes - its own sensor, parsed from
    ``system/state``, said so - while ``event/state`` still carried ``general``.
    Bound to that template, the picker showed self-consumption, snapped back
    right after every switch, and the TOU card refused to read with "switch to
    ``tou_plan`` first".

    ``T_EMS_MODE_STATE`` is fed by both reports *and* by the command echo, so it
    is never staler than the firmware's topic.  Taking it over is therefore always
    right, and idempotent: a payload that already points here is left untouched.
    """
    wanted = T_EMS_MODE_STATE.format(dev_id=dev_id)
    if payload.get("state_topic") == wanted and not payload.get("value_template"):
        return False

    payload["state_topic"] = wanted
    # A leftover template would be applied to *our* payload, which is the bare
    # mode string rather than JSON - ``value_json`` on it raises, and the select
    # would read ``unknown`` forever.
    payload.pop("value_template", None)
    return True


def _filter_ems_options(payload: dict[str, Any], allowed: tuple[str, ...],
                        full: list[str]) -> bool:
    """Narrow the EMS picker to the modes this role may select.

    ``full`` is the raw option list of the **current** firmware payload (before
    any role filtering), so leaving ``slave`` restores the modes that payload
    announced instead of only re-adding the ones the previous pass kept.  An
    option absent from that list is never added back.
    """
    options = payload.get("options")
    if not isinstance(options, list) or not options:
        return False

    source = full or [str(option) for option in options]
    wanted = [option for option in source if option in allowed]
    if not wanted or wanted == options:
        return False

    payload["options"] = wanted
    return True


def _patch_measurement(dev_id: str, payload: dict[str, Any]) -> bool:
    """Enable statistics for soc / bat_p (P1-2)."""
    del dev_id
    if payload.get("state_class"):
        return False

    payload["state_class"] = "measurement"
    return True


# What the device says one phase can deliver, per device id.  Filled from the
# firmware's own ``phase_output_power`` discovery payload (see
# :func:`_patch_phase_output`); read by the per-phase number entities, whose
# range is otherwise a constant in ``const.py``.
_PHASE_OUTPUT_BAND: dict[str, tuple[float, float]] = {}


def phase_output_band(dev_id: str) -> tuple[float, float] | None:
    """The ``(min, max)`` one phase advertises, or ``None`` before it says."""
    return _PHASE_OUTPUT_BAND.get(dev_id)


def _remember_phase_band(dev_id: str, payload: dict[str, Any]) -> None:
    """Record ``min``/``max`` from a ``phase_output_power`` discovery payload."""
    low = payload.get("min")
    high = payload.get("max")
    if isinstance(low, bool) or isinstance(high, bool):
        return
    if not isinstance(low, (int, float)) or not isinstance(high, (int, float)):
        return
    if high <= low:
        return
    _PHASE_OUTPUT_BAND[dev_id] = (float(low), float(high))


def _patch_phase_output(dev_id: str, payload: dict[str, Any]) -> bool:
    """Make the firmware's phase output number usable (P0-2)."""
    # The per-phase entities the card drives are created by this integration,
    # not by MQTT discovery, so their range cannot come from the discovery
    # registry - it was a constant.  This payload is the only place the device
    # says how much one phase can really deliver: a unit whose phases hold
    # one/two-generation storage advertises `min: 100, max: 2000` while the
    # constant says 2500, and the card then drew the wrong band and accepted a
    # setpoint above the real ceiling.  Remember it before the early return, so
    # the band is recorded even when the payload needs no other repair.
    _remember_phase_band(dev_id, payload)
    changed = False
    # Same collapsed-entity problem as the other two power numbers, see
    # `_patch_object_id`.
    if payload.get("object_id") != "phase_output_power":
        payload["object_id"] = "phase_output_power"
        changed = True
    if not payload.get("command_template"):
        payload["command_template"] = PHASE_COMMAND_TEMPLATE
        changed = True
    return changed


def _patch_plain(dev_id: str, payload: dict[str, Any]) -> bool:
    """No functional change, only availability is added."""
    del dev_id, payload
    return False


def _patch_object_id(object_id: str) -> PatchFn:
    """Pin the entity id stem HA derives its suggested ``entity_id`` from.

    The firmware's three power numbers are all *named* after the device
    ("Output Power", "Power Control", ...), so on a unit that published them in
    an unlucky order HA collapsed their ids to ``number.<dev>``,
    ``number.<dev>_2`` and so on - and the card then had to guess which is
    which by position, which it got wrong on MSA-280020241230 (base =
    output_power, ``_2`` = power_ctrl).  ``object_id`` is the official MQTT
    discovery way to say what the id should be; the frontend still falls back to
    the advertised range for devices whose registry entry predates this.

    Only *newly created* entities are affected: HA never renames an existing
    registry entry from a discovery change, which is why
    :func:`migrate_collapsed_number_ids` exists.
    """

    def _patch(dev_id: str, payload: dict[str, Any]) -> bool:
        del dev_id
        if payload.get("object_id") == object_id:
            return False
        payload["object_id"] = object_id
        return True

    return _patch


def _patch_availability(dev_id: str, payload: dict[str, Any]) -> bool:
    """Add an availability topic driven by the integration (P1-4)."""
    if payload.get("availability_topic") or payload.get("availability"):
        return False

    payload["availability_topic"] = T_AVAILABILITY.format(dev_id=dev_id)
    payload["payload_available"] = PAYLOAD_AVAILABLE
    payload["payload_not_available"] = PAYLOAD_NOT_AVAILABLE
    return True


# Availability entries are matched by topic, so a stale entry with the wrong
# payload strings is still treated as "already there".
def _entry_topic(entry: Any) -> str | None:
    if isinstance(entry, dict):
        topic = entry.get("topic") or entry.get("availability_topic")
        return topic if isinstance(topic, str) else None
    return None


def _role_availability_topics(dev_id: str, scope: str) -> list[tuple[str, str]]:
    """Topics that must be online for a role gated discovery object.

    Each scope has its own topic, published by the coordinator: ``master_only``
    (V0.6.6 §29/§30) is the strictest and excludes a stand-alone unit too, so it
    cannot use the ``role_availability`` topic that means "master or single".
    """
    if scope == ROLE_MULTIPHASE_MASTER:
        return [(T_PHASE_AVAILABILITY.format(dev_id=dev_id), ROLE_MULTIPHASE_MASTER)]
    if scope == ROLE_MASTER_ONLY:
        return [(T_MASTER_AVAILABILITY.format(dev_id=dev_id), ROLE_MASTER_ONLY)]
    return [(T_ROLE_AVAILABILITY.format(dev_id=dev_id), ROLE_MASTER_SINGLE)]


def _patch_role_availability(
    dev_id: str, path: str, payload: dict[str, Any]
) -> bool:
    """Gate a firmware entity on the role the unit reports.

    §7-§12, §15-§26 and §39 are 主机和单机 (or 仅多相主机): a **slave** must not
    be offered them.  The entities live in the firmware's own MQTT discovery
    payloads, which this integration cannot make `available` from Python, but it
    can extend the payload - ``availability`` accepts a list, and the entity is
    unavailable unless **every** entry (``availability_mode: all``) says online.

    The list form cannot be combined with ``availability_topic``, so the scalar
    form ``_patch_availability`` just added is folded into the first entry.
    """
    scope = None
    for template, template_scope in FIRMWARE_ROLE_GATED.items():
        if template.format(dev_id=dev_id) == path:
            scope = template_scope
            break
    if scope is None:
        # Not gated any more (``ems_mode`` moved to option filtering): drop a
        # role entry an earlier build appended, or the entity would stay
        # ``unavailable`` on a slave for ever.
        return _strip_role_availability(dev_id, payload)

    wanted = _role_availability_topics(dev_id, scope)
    offline = PAYLOAD_NOT_AVAILABLE

    entries: list[dict[str, Any]] = []
    entries.extend(
        {
            "topic": topic,
            "payload_available": PAYLOAD_AVAILABLE,
            "payload_not_available": offline,
        }
        for topic, _scope in wanted
    )

    existing = payload.get("availability")
    if isinstance(existing, list) and existing:
        present = {_entry_topic(entry) for entry in existing}
        if all(topic in present for topic, _scope in wanted) and \
                payload.get("availability_mode") == "all":
            return False
        merged = [entry for entry in existing if isinstance(entry, dict)]
        for topic, _scope in wanted:
            if topic not in present:
                merged.append({
                    "topic": topic,
                    "payload_available": PAYLOAD_AVAILABLE,
                    "payload_not_available": offline,
                })
        payload["availability"] = merged
        payload["availability_mode"] = "all"
        payload.pop("availability_topic", None)
        payload.pop("payload_available", None)
        payload.pop("payload_not_available", None)
        return True

    # Scalar form: move it into the list so the role topic can be appended.
    base_topic = payload.get("availability_topic") or T_AVAILABILITY.format(
        dev_id=dev_id
    )
    entries.insert(0, {
        "topic": base_topic,
        "payload_available": payload.get("payload_available") or PAYLOAD_AVAILABLE,
        "payload_not_available": payload.get("payload_not_available") or offline,
    })

    payload["availability"] = entries
    payload["availability_mode"] = "all"
    payload.pop("availability_topic", None)
    payload.pop("payload_available", None)
    payload.pop("payload_not_available", None)
    return True

def _strip_role_availability(dev_id: str, payload: dict[str, Any]) -> bool:
    """Remove the role topics from an ``availability`` list.

    Used when an object stops being role gated (the EMS mode select is now
    filtered by *options* instead of being switched off), so a payload written by
    an earlier build does not keep the entity unavailable on a slave.
    """
    existing = payload.get("availability")
    if not isinstance(existing, list) or not existing:
        return False

    role_topics = {
        T_ROLE_AVAILABILITY.format(dev_id=dev_id),
        T_PHASE_AVAILABILITY.format(dev_id=dev_id),
        T_MASTER_AVAILABILITY.format(dev_id=dev_id),
    }
    kept = [entry for entry in existing if _entry_topic(entry) not in role_topics]
    if len(kept) == len(existing):
        return False

    if kept:
        payload["availability"] = kept
        payload["availability_mode"] = "all"
    else:
        # Everything was ours: fall back to the plain device availability.
        payload["availability"] = [{
            "topic": T_AVAILABILITY.format(dev_id=dev_id),
            "payload_available": PAYLOAD_AVAILABLE,
            "payload_not_available": PAYLOAD_NOT_AVAILABLE,
        }]
        payload["availability_mode"] = "all"
    return True


def _managed_patches(dev_id: str) -> dict[str, PatchFn]:
    """Discovery object paths (``<component>/<node>/<object>``) we manage."""
    return {
        f"switch/{dev_id}": _patch_switch,
        f"select/{dev_id}/ems_mode": _patch_ems_mode,
        f"sensor/{dev_id}/soc": _patch_measurement,
        f"sensor/{dev_id}/bat_p": _patch_measurement,
        f"number/{dev_id}/phase_output_power": _patch_phase_output,
        f"number/{dev_id}/power_ctrl": _patch_object_id("power_ctrl"),
        f"number/{dev_id}/output_power": _patch_object_id("output_power"),
        f"button/{dev_id}/reboot": _patch_plain,
        # V0.6.4 scalar controls.  Their payloads are already correct (scalar,
        # or a state template pointing at the state event), so they only need
        # the availability topic that makes them go unavailable with the device.
        f"number/{dev_id}/soc_h_limit": _patch_plain,
        f"number/{dev_id}/soc_l_limit": _patch_plain,
        f"number/{dev_id}/input_power": _patch_plain,
    }


def _removed_objects(dev_id: str) -> frozenset[str]:
    """Discovery object paths that are stale and must be deleted."""
    stale = list(LEGACY_DISCOVERY_OBJECTS) + list(SUPERSEDED_DISCOVERY_OBJECTS)
    return frozenset(obj.format(dev_id=dev_id) for obj in stale)


# The firmware's three power numbers, keyed by the object id this module pins on
# their discovery payload.  Their registry ``unique_id`` is ``<dev>_<key>``.
COLLAPSED_NUMBER_KEYS: Final = ("output_power", "power_ctrl", "phase_output_power")


@callback
def migrate_collapsed_number_ids(hass: HomeAssistant, dev_id: str) -> list[str]:
    """Give a device's *collapsed* power numbers their proper entity ids.

    HA names these three after the device ("Output Power", "Power Control", ...),
    so a unit that published them in an unlucky order ended up with
    ``number.<dev>`` / ``number.<dev>_2`` / ``number.<dev>_3`` and nothing in the
    id says which is which - the card had to guess by position and guessed wrong
    on MSA-280020241230 (base = output_power, ``_2`` = power_ctrl).

    ``object_id`` in the discovery payload only decides what a **new** entity is
    called; HA never renames an existing registry entry from a discovery change.
    So the collapsed ids are renamed here, and *only* those: a unit that already
    has ``number.<dev>_output_power`` is left untouched, because renaming a
    working id would break every dashboard and automation pointing at it.

    Returns the ids that were renamed (mostly for the log line).
    """
    try:
        from homeassistant.helpers import entity_registry as er  # noqa: PLC0415

        registry = er.async_get(hass)
    except Exception:  # noqa: BLE001 - a rename must never break setup
        _LOGGER.debug("Entity registry unavailable", exc_info=True)
        return []

    base = f"number.{slugify(dev_id)}"
    collapsed = re.compile(rf"^{re.escape(base)}(_\d{{1,2}})?$")
    renamed: list[str] = []
    for key in COLLAPSED_NUMBER_KEYS:
        entity_id = registry.async_get_entity_id("number", "mqtt", f"{dev_id}_{key}")
        if not entity_id or not collapsed.match(entity_id):
            continue
        target = f"{base}_{key}"
        if target == entity_id or registry.async_get(target) is not None:
            continue
        try:
            registry.async_update_entity(entity_id, new_entity_id=target)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Unable to rename %s to %s", entity_id, target, exc_info=True)
            continue
        renamed.append(f"{entity_id} -> {target}")
    if renamed:
        _LOGGER.info("Renamed collapsed number entities on %s: %s", dev_id, ", ".join(renamed))
    return renamed


def _object_path(topic: str) -> str | None:
    """Return ``<component>/<node>/<object>`` for a discovery topic."""
    prefix = f"{DISCOVERY_PREFIX}/"
    suffix = "/config"
    if not topic.startswith(prefix) or not topic.endswith(suffix):
        return None
    return topic[len(prefix) : -len(suffix)]


class FirmwareDiscoveryPatcher:
    """Keep the device's retained discovery payloads HA compliant.

    Termination relies on every patch being **idempotent**: republishing a
    corrected payload makes the device echo it back to us, the patch functions
    then find nothing left to do and stay silent.

    Deliberately *no* "already published" cache: the firmware republishes its
    own retained config on every MQTT reconnect, which overwrites the corrected
    payload on the broker. Such a cache would then suppress the repair and leave
    the broker parked on the unpatched version.
    """

    def __init__(self, hass: HomeAssistant, dev_id: str) -> None:
        self.hass = hass
        self.dev_id = dev_id
        self._patches = _managed_patches(dev_id)
        self._removed = _removed_objects(dev_id)
        self._unsubs: list[Callable[[], None]] = []
        # Last model captured from the firmware's discovery payload (or a
        # "claim" while it is being applied).  Used to avoid re-applying the
        # same value on every single discovery message.
        self._model: str | None = None
        # Optional discovery objects this device announced, see the note above
        # ``SUPERSEDED_DISCOVERY_OBJECTS``.
        self._capabilities: set[str] = set()
        self._capability_listeners: list[CapabilityListener] = []
        # --- what the Control page may draw (see `card_capabilities`) -------
        # When each capability was last announced by a **fresh** publication
        # (MQTT ``retain`` clear), in `time.monotonic()` seconds.  Retained
        # payloads are never recorded here: the broker still holds every config
        # the unit published under an earlier profile or protocol, and a retained
        # message carries no time stamp to tell "still true" from "true before
        # the reboot".
        self._live_at: dict[str, float] = {}
        # When the unit last described itself (`sensor/<dev>/attributes`).
        self._attrs_at: float | None = None
        self._capability_epoch = 0
        self._capability_ready = False
        # Incremented only when the unit describes itself again (a live
        # ``attributes`` message).  Unlike ``_capability_epoch`` this does not
        # move for an ordinary fresh config, so the card can tell a profile
        # reset (which invalidates a pending mode command) from a config that
        # merely arrived again.
        self._profile_epoch = 0
        # Deadline by which the next *live* delivery on a topic is expected to be
        # the echo of a payload this class published.  Consumed on first match, so
        # one publish can absorb at most one echo - see `_is_own_publish`.
        self._own_publishes: dict[str, float] = {}
        # Pending rename of the collapsed power numbers, see
        # `migrate_collapsed_number_ids`.
        self._migrate_task: asyncio.Task[None] | None = None
        # The role the device reports (§32 ``role``), set by the coordinator.
        # ``None`` leaves every role dependent choice wide open, which is the safe
        # direction right after a restart.
        self._role: str | None = None
        # The last payload this class published for each managed topic, so a role
        # change can re-run the role filters without waiting for the firmware to
        # republish its config.
        self._payloads: dict[str, dict[str, Any]] = {}
        # The option list of the **latest** firmware ``ems_mode/config`` payload,
        # before any role filtering.  Filtering is lossy, so it is applied to
        # this original list every time - a unit that changes role gets the
        # modes of the new role back without the firmware republishing.  It is
        # deliberately *not* a historical maximum: options the unit stopped
        # announcing must disappear (see ``_filter_ems_options``).
        #
        # ``retained`` discovery replays are often not firmware payloads but the
        # role-filtered copies this class published (retained) on the previous
        # run.  Reading such a copy back as "raw" loses e.g. ``fine_ctrl`` on a
        # master for ever.  The raw list and the role it was filtered for are
        # therefore persisted separately; a retained replay equal to what this
        # class would have published from that raw list is recognised as our own
        # copy and does not overwrite it.
        self._ems_options_store = Store(hass, 1, f"{DOMAIN}.ems_options_{dev_id}")
        self._ems_options_raw: list[str] = []
        self._ems_options_seen = False
        # Monotonic time of the last **live** firmware config (None for a
        # retained replay).  A live ``attributes`` message starts a new profile;
        # an option list older than that burst no longer proves anything.
        self._ems_options_at: float | None = None
        self._ems_options_saved_role: str | None = None
        self._ems_rebuild_task: asyncio.Task[None] | None = None

    # ------------------------------------------------------------------
    # capabilities
    # ------------------------------------------------------------------
    @property
    def capabilities(self) -> frozenset[str]:
        """Discovery objects this device announced (``fan_mode``, ...)."""
        return frozenset(self._capabilities)

    @property
    def capability_epoch(self) -> int:
        """How often the card's list may have changed."""
        return self._capability_epoch

    @property
    def capability_ready(self) -> bool:
        """Has the unit described itself yet (``attributes`` received)?"""
        return self._capability_ready

    @property
    def profile_epoch(self) -> int:
        """How often the unit described itself again (live ``attributes``)."""
        return self._profile_epoch

    @property
    def ems_modes_announced(self) -> tuple[str, ...] | None:
        """Modes the newest ``ems_mode/config`` announces for this role.

        The answer follows the same profile clock as ``card_capabilities``:

        * ``None`` - no config has arrived yet, or a live ``attributes`` message
          opened a new profile and the fresh config is still within the burst
          window.  Callers must wait rather than publish or stop.
        * ``()`` - the profile was reset and no fresh config arrived in time, or
          the fresh config/role filter leaves no announced mode.  Nothing is
          allowed.
        * non-empty tuple - the modes the current profile really announces for
          this role.

        Keeping this tied to the profile is what makes the rule generic: a mode
        the unit stopped announcing - whatever the mode is called - ends its
        lease without naming any mode or lease kind.
        """
        if not self._ems_options_seen:
            return None
        if self._attrs_at is not None:
            fresh = (
                self._ems_options_at is not None
                and self._ems_options_at >= self._attrs_at - CAP_BURST_S
            )
            if not fresh:
                # A burst is still arriving: wait.  Once it had time to arrive
                # and did not, the old profile's list is no evidence at all.
                if time.monotonic() - self._attrs_at < CAP_BURST_S:
                    return None
                return ()
        allowed = ems_modes_for_role(self._role)
        return tuple(option for option in self._ems_options_raw if option in allowed)

    @property
    def card_capabilities(self) -> frozenset[str]:
        """What the Control page may draw - and nothing else.

        The unit says "this is my current profile" by republishing
        ``sensor/<dev>/attributes``, and everything the page knew before that
        described the profile it just left.  So the cut is a **moment in time**:
        a capability counts only if the unit published it *fresh* (``retain``
        clear) around or after the last ``attributes`` message.

        Two details make this survive real broker behaviour:

        * **Ordering.**  ``attributes`` and the configs that follow it are
          separate messages with no ordering guarantee, and could in principle
          arrive the other way round.  ``CAP_BURST_S`` therefore reaches a few
          seconds *back* from the ``attributes`` moment, so a config that came
          first still counts.  It never reaches back far enough to revive an old
          profile, because a whole profile change is preceded by a reboot.
        * **Retained payloads never count.**  They are exactly the leftovers -
          the MQTTS-era ``switch``/``reboot``/``ems_mode`` configs are still on
          the broker after the unit moved to plain MQTT, where §3-§20 of the
          protocol say those topics no longer exist at all.

        Before the first ``attributes`` message the union is the answer, so a
        unit that never describes itself keeps the page it always had.
        """
        if self._attrs_at is None:
            return frozenset(self._capabilities)
        cutoff = self._attrs_at - CAP_BURST_S
        return frozenset(name for name, at in self._live_at.items() if at >= cutoff)

    @callback
    def async_add_capability_listener(self, listener: CapabilityListener) -> Callable[[], None]:
        """Call ``listener`` with the full set whenever a new object appears.

        The listener is invoked immediately with what is known so far, so a
        platform that starts after the retained configs have already arrived
        still sees them.
        """
        self._capability_listeners.append(listener)
        listener(frozenset(self._capabilities))

        @callback
        def _remove() -> None:
            if listener in self._capability_listeners:
                self._capability_listeners.remove(listener)

        return _remove

    @callback
    def _record_capability(self, path: str, retained: bool) -> None:
        """Remember one announced discovery object and notify the listeners.

        Deleted (superseded / legacy) objects never reach here, because they are
        handled before the capability bookkeeping.
        """
        parts = path.split("/")
        if len(parts) < 2:
            return
        name = parts[-1]
        if name == self.dev_id:
            # A four level topic (``switch/<dev_id>/config``) carries no object
            # id - the component itself is the feature.
            name = parts[0]
        self._note_capability(name, retained)

    @callback
    def _note_capability(self, name: str, retained: bool) -> None:
        """Record one capability; only a fresh publication moves the card clock."""
        if not name:
            return
        changed = False
        if name not in self._capabilities:
            # The union drives entity creation and must never shrink: a platform
            # cannot take an entity back.
            self._capabilities.add(name)
            changed = True
        if not retained:
            self._live_at[name] = time.monotonic()
            changed = True
        if not changed:
            return
        self._capability_epoch += 1
        snapshot = frozenset(self._capabilities)
        for listener in list(self._capability_listeners):
            listener(snapshot)

    @callback
    def _on_attributes_message(self, msg: Any) -> None:
        """The unit described itself: wipe the Control page and start over.

        Only the *moment* is recorded - the payload is not read.  §1 of the
        protocol says the map must **not** be used as the capability list
        ("以设备实际发布和订阅的主题为准"), and in practice it is neither
        complete nor stable: ``fan``, ``heat`` and the four limit groups never
        appear in it, ``soc_h_limit`` is missing on units that obviously have
        cut-offs, and ``entity_desc.switch`` is a label, not a permission.

        Recording the moment is enough because `card_capabilities` compares
        against it: every card the page drew before this message goes away, and
        only configs / ``meta`` groups the unit publishes fresh afterwards (or
        in the same burst, see `CAP_BURST_S`) bring a card back.
        """
        self._capability_ready = True

        # A retained copy is what the broker replays to a subscriber that
        # arrived late - not the unit announcing anything *now*.  Treating it as
        # the cut would wipe the page with no burst behind it to rebuild it, and
        # the page would stay empty: the unit publishes this topic once per
        # connection and then stays silent.  So the window only opens for a
        # publication the unit made while we were listening.
        if getattr(msg, "retain", True) is not False:
            _LOGGER.debug(
                "Ignoring retained profile snapshot for %s (not a live announcement)",
                self.dev_id,
            )
            return

        self._attrs_at = time.monotonic()
        self._capability_epoch += 1
        self._profile_epoch += 1
        _LOGGER.debug(
            "Capabilities of %s reset: the unit described itself", self.dev_id
        )
        snapshot = frozenset(self._capabilities)
        for listener in list(self._capability_listeners):
            listener(snapshot)

        # Give the new profile its full burst window.  If no fresh EMS config
        # arrives by then, ``ems_modes_announced`` becomes empty and the lease
        # check is woken up once to stop what the new profile no longer offers.
        if self._ems_rebuild_task is not None and not self._ems_rebuild_task.done():
            self._ems_rebuild_task.cancel()

        async def _after_burst() -> None:
            try:
                await asyncio.sleep(CAP_BURST_S + 0.5)
            except asyncio.CancelledError:
                return
            self._notify_lease_modes_changed()

        self._ems_rebuild_task = self.hass.async_create_task(_after_burst())

    @callback
    def _on_group_meta_message(self, msg: Any) -> None:
        """A ``meta`` group arrived: that group exists on this unit.

        These groups have no discovery config of their own - `number.py` creates
        the entities from the description - so they would otherwise be missing
        from the capability list and every card that depends on them would hide.
        """
        if not msg.payload:
            return
        parts = msg.topic.split("/")
        if len(parts) >= 4:
            self._note_capability(parts[-2], bool(getattr(msg, "retain", False)))

    async def async_setup(self) -> None:
        """Subscribe to the discovery topics of this device.

        Both the 4 level (``switch``) and the 5 level (``sensor``, ``number``,
        ``select``, ...) discovery topics are watched - missing one of them
        silently leaves that platform unpatched.
        """
        if mqtt_util.mqtt is None:  # pragma: no cover - mqtt is a dependency
            _LOGGER.warning("MQTT integration unavailable, discovery patching disabled")
            return

        # Load the raw EMS option list before the retained discovery replay
        # arrives, so that replay can be recognised as our own patched copy.
        try:
            stored = await self._ems_options_store.async_load()
        except Exception:  # noqa: BLE001 - storage must never block setup
            stored = None
            _LOGGER.debug("Unable to load EMS options for %s", self.dev_id, exc_info=True)
        if isinstance(stored, dict):
            raw = stored.get("raw")
            if isinstance(raw, list) and all(isinstance(item, str) for item in raw):
                self._ems_options_raw = list(raw)
                self._ems_options_seen = True
                role = stored.get("role")
                self._ems_options_saved_role = role if isinstance(role, str) else None

        for pattern in FIRMWARE_DISCOVERY_TOPICS:
            topic = pattern.format(dev_id=self.dev_id)
            unsub = await mqtt_util.mqtt.async_subscribe(
                self.hass, topic, self._on_discovery_message, 1
            )
            self._unsubs.append(unsub)
            _LOGGER.debug("Watching firmware discovery topics on %s", topic)

        # The unit's announcement that its profile is (re)established.  This is
        # the signal that the Control page must forget what it knew - see
        # `card_capabilities` - and the ``meta`` groups that have no discovery
        # config of their own, so they need a subscription of their own.
        extra = (
            (T_ATTRIBUTES.format(dev_id=self.dev_id), self._on_attributes_message),
            (T_GROUP_META.format(dev_id=self.dev_id, group="+"), self._on_group_meta_message),
        )
        for topic, handler in extra:
            unsub = await mqtt_util.mqtt.async_subscribe(self.hass, topic, handler, 1)
            self._unsubs.append(unsub)
            _LOGGER.debug("Watching capability topics on %s", topic)

    @callback
    def async_shutdown(self) -> None:
        """Stop watching discovery topics."""
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if self._ems_rebuild_task is not None and not self._ems_rebuild_task.done():
            self._ems_rebuild_task.cancel()
        self._ems_rebuild_task = None

    @callback
    def _is_own_publish(self, topic: str) -> bool:
        """True when ``topic`` carries the echo of a payload we just wrote.

        Consumed on first match: one publish produces at most one echo.  Expired
        entries are dropped rather than trusted, because a broker that does not
        echo would otherwise leave the guard armed and swallow the device's own
        next publish of that topic.

        Without this, the capability clock lies: we republish every config with
        ``retain=True`` (to add availability), the broker hands that publish back
        to our own subscription with ``retain`` clear, and `_note_capability`
        would record our own correction as if the device had just announced it -
        which is exactly the evidence `card_capabilities` is built to distrust.
        """
        deadline = self._own_publishes.pop(topic, None)
        return deadline is not None and time.monotonic() < deadline

    @callback
    def _mark_own_publish(self, topic: str) -> None:
        """Remember that the next live delivery on ``topic`` is ours."""
        self._own_publishes[topic] = time.monotonic() + OWN_PUBLISH_GRACE_SECONDS

    @callback
    def _schedule_number_migration(self) -> None:
        """Rename the collapsed power numbers, once per burst.

        The three discovery payloads arrive together, so the flag keeps them from
        queueing three passes over the registry.
        """
        if self._migrate_task is not None and not self._migrate_task.done():
            return
        self._migrate_task = self.hass.async_create_task(self._async_migrate_numbers())

    async def _async_migrate_numbers(self) -> None:
        # Discovery is handled in the event loop but the entity is added by the
        # platform a moment later, so looking it up immediately would find
        # nothing.  The payload is republished on every reconnect, so a miss here
        # is retried by the device itself, not lost.
        await asyncio.sleep(NUMBER_MIGRATE_DELAY)
        migrate_collapsed_number_ids(self.hass, self.dev_id)

    @callback
    def _on_discovery_message(self, msg: Any) -> None:
        """Rewrite or delete a firmware discovery payload when it is not right."""
        path = _object_path(msg.topic)
        if path is None:
            return
        retained = bool(getattr(msg, "retain", False))

        if not retained and self._is_own_publish(msg.topic):
            # The echo of a payload this class wrote.  It proves nothing about
            # what the device implements, so it is neither a capability nor a
            # reason to patch again.
            return

        # An empty payload is how a retained config gets deleted - either by us
        # a moment ago or by somebody else.  Nothing left to do, and skipping
        # early also keeps the echo of our own deletion out of the JSON parser.
        text = mqtt_util.payload_to_text(msg.payload)
        if text is None:
            return

        if path in self._removed:
            # Still recorded: a superseded object (``soc_limit``, ``fan_speed``)
            # proves the device *has* that feature, it just cannot express it
            # through a scalar.  The integration entities are gated on it.
            self._record_capability(path, retained)
            self.hass.async_create_task(self._async_remove(msg.topic))
            return

        # Every config that describes something this device really has is
        # recorded before the payload is parsed - a config we cannot parse is
        # still proof that the feature exists.
        self._record_capability(path, retained)

        patch = self._patches.get(path)
        if patch is None:
            return

        try:
            payload = json.loads(text)
        except (ValueError, TypeError):
            _LOGGER.warning("Ignoring non JSON discovery payload on %s: %s", msg.topic, text)
            return

        if not isinstance(payload, dict):
            return

        # The firmware is the only source of the product model: copy its
        # ``device.model`` onto our own device registry entry.  See
        # _maybe_backfill_model.  This is what makes a new prefix such as
        # ``RMI-1650`` show its real name without any hard-coded list.
        self._maybe_backfill_model(payload)

        # Both patches must run - no short circuit, they touch different keys.
        changed = patch(self.dev_id, payload)
        changed = _patch_availability(self.dev_id, payload) or changed
        # §7-§26: some of these entities only exist for a master or a
        # stand-alone unit.  Adding the role topic as a second availability
        # entry is what turns them off on a slave.
        changed = _patch_role_availability(self.dev_id, path, payload) or changed
        # The EMS picker stays available on a slave; its *options* are narrowed
        # to the modes that role may actually select.
        if path == f"select/{self.dev_id}/ems_mode":
            self._remember_ems_options(payload, retained)
        changed = self._apply_role_filters(path, payload) or changed

        # Remember what this build would publish, so a later role change can
        # rewrite the payload without waiting for the firmware to repeat it.
        self._payloads[msg.topic] = dict(payload)

        if path.rsplit("/", 1)[-1] in COLLAPSED_NUMBER_KEYS:
            # `object_id` only names *new* entities, so a unit that already
            # collapsed its power numbers needs the one-off rename below.
            self._schedule_number_migration()

        if not changed:
            # Already compliant, or this is the echo of our own correction.
            return

        rendered = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        self.hass.async_create_task(self._async_republish(msg.topic, rendered))

    # ------------------------------------------------------------------
    # role dependent filtering
    # ------------------------------------------------------------------
    @callback
    def set_role(self, role: str | None) -> None:
        """Re-apply the role filters to every payload we already know.

        Called by the coordinator when ``event/state`` reports a new ``role``.
        Without it the EMS option list would keep whatever it was when the config
        payload first arrived - a unit promoted from ``slave`` to ``master``
        would stay locked to two modes until the firmware republished.
        """
        if self._role == role:
            return
        self._role = role

        for topic, stored in list(self._payloads.items()):
            path = _object_path(topic)
            if path is None:
                continue
            payload = dict(stored)
            if not self._apply_role_filters(path, payload):
                continue
            self._payloads[topic] = payload
            rendered = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
            self.hass.async_create_task(self._async_republish(topic, rendered))
        # Remember which role produced the retained patched copy, so a restart
        # can tell it apart from a fresh firmware payload.
        if self._ems_options_seen:
            self._schedule_save_ems_options()

    @callback
    def _notify_lease_modes_changed(self) -> None:
        """Wake the coordinator so leases are re-checked against the profile."""
        domain_data = self.hass.data.get(DOMAIN, {})
        if not isinstance(domain_data, dict):
            return
        for entry in domain_data.values():
            if not isinstance(entry, dict) or entry.get("dev_id") != self.dev_id:
                continue
            coordinator = entry.get("coordinator")
            scheduler = getattr(coordinator, "schedule_lease_revalidation", None)
            if callable(scheduler):
                scheduler()
            return

    @callback
    def _schedule_save_ems_options(self) -> None:
        """Persist the raw option list and the role last used to patch it."""
        role = self._role if self._role is not None else self._ems_options_saved_role
        self._ems_options_saved_role = role
        snapshot = {"raw": list(self._ems_options_raw), "role": role}

        async def _save() -> None:
            try:
                await self._ems_options_store.async_save(snapshot)
            except Exception:  # noqa: BLE001 - persistence is best effort
                _LOGGER.debug(
                    "Unable to store EMS options for %s", self.dev_id, exc_info=True
                )

        self.hass.async_create_task(_save())

    @callback
    def _remember_ems_options(self, payload: dict[str, Any], retained: bool) -> None:
        """Remember the raw option list of the newest ``ems_mode/config``.

        Only the latest payload counts.  Keeping the widest list ever seen made
        a mode the unit had stopped announcing impossible to remove: the role
        filter rebuilt it from that history and republished it retained, so
        Home Assistant kept offering e.g. ``mqtt_ctrl`` although the unit no
        longer published ``power_ctrl`` (and so no longer implemented it).

        A retained replay that equals this class's own role-filtered output is
        our previous correction, not firmware evidence, and must not shrink the
        raw list (a master's retained list has no ``fine_ctrl``; reading it back
        as raw would make promotion back to single lose that mode for ever).
        """
        options = payload.get("options")
        if not isinstance(options, list):
            return
        raw = [str(option) for option in options]
        if retained and self._ems_options_seen:
            saved_role = self._ems_options_saved_role
            if saved_role is not None:
                allowed = ems_modes_for_role(saved_role)
                patched = [option for option in self._ems_options_raw if option in allowed]
                if raw == patched:
                    return
        changed = (not self._ems_options_seen) or raw != self._ems_options_raw
        self._ems_options_raw = raw
        self._ems_options_seen = True
        if not retained:
            self._ems_options_at = time.monotonic()
        else:
            # A changed retained replay is the firmware's stored payload after
            # an offline change, not a live publication.
            self._ems_options_at = None
        self._schedule_save_ems_options()
        if changed or not retained:
            self._notify_lease_modes_changed()

    def _apply_role_filters(self, path: str, payload: dict[str, Any]) -> bool:
        """Apply the role rules that are not expressed as availability."""
        if path != f"select/{self.dev_id}/ems_mode":
            return False

        source = self._ems_options_raw
        if not self._ems_options_seen:
            options = payload.get("options")
            if isinstance(options, list):
                source = [str(option) for option in options]

        allowed = ems_modes_for_role(self._role)
        return _filter_ems_options(payload, allowed, source)

    @callback
    def _maybe_backfill_model(self, payload: dict[str, Any]) -> None:
        """Copy the firmware-reported model onto our own device registry entry.

        The integration's entities are created with ``model: null`` because the
        product model is only known once the firmware publishes a discovery
        payload (its ``device.model``).  Backfilling it here means any device
        prefix - ``MSA-2800`` / ``MSA-2804`` / ``MSA-2805`` / ``RMI-1650`` and
        future ones - shows its real name without a hard-coded list.
        """
        device = payload.get("device")
        if not isinstance(device, dict):
            return

        model = device.get("model")
        if not isinstance(model, str) or not model.strip():
            return
        model = model.strip()

        # Claim the value up front so several discovery messages arriving back
        # to back do not each spawn an apply task for the same model.
        if self._model == model:
            return
        self._model = model

        self.hass.async_create_task(self._async_apply_model(model))

    async def _async_apply_model(self, model: str) -> None:
        """Apply the captured model, waiting briefly for our device to exist.

        The device registry entry is only created when an entity is first added,
        which happens *after* this patcher subscribes.  A retained discovery
        message can therefore arrive before the entry exists; a short retry loop
        covers that startup race.
        """
        registry = dr.async_get(self.hass)

        for _ in range(10):
            entry = registry.async_get_device(identifiers={(DOMAIN, self.dev_id)})
            if entry is not None:
                if entry.model != model:
                    registry.async_update_device(entry.id, model=model)
                    _LOGGER.info("Set model %r for device %s", model, self.dev_id)
                # The model decides what the dashboard may draw - an AC coupled
                # unit has no PV branch at all - so the generated layout has to
                # be re-checked now that the model is known.  The call is a no-op
                # when the dashboard already matches what the template draws.
                try:
                    from .dashboard import async_upgrade_dashboard_template  # noqa: PLC0415

                    await async_upgrade_dashboard_template(self.hass, self.dev_id)
                except Exception:  # noqa: BLE001 - never break the setup path
                    _LOGGER.debug(
                        "Unable to refresh the dashboard after learning the model",
                        exc_info=True,
                    )
                return
            await asyncio.sleep(1.0)

        # The entry never appeared (integration torn down mid-startup?).  Clear
        # the claim so a later discovery message retries instead of giving up.
        self._model = None
        _LOGGER.debug(
            "Device %s not registered yet, model backfill deferred", self.dev_id
        )

    async def _async_republish(self, topic: str, payload: str) -> None:
        """Publish the corrected payload, retained so it survives HA restarts."""
        self._mark_own_publish(topic)
        try:
            await mqtt_util.async_publish(self.hass, topic, payload, qos=1, retain=True)
        except Exception:  # noqa: BLE001 - never break the entry on a publish error
            _LOGGER.warning("Unable to patch discovery payload on %s", topic, exc_info=True)
            return

        _LOGGER.info("Patched MQTT discovery payload on %s", topic)

    async def _async_remove(self, topic: str) -> None:
        """Delete a stale retained discovery config.

        An empty retained payload is the documented way to remove a discovery
        message from the broker; the topic then simply does not exist any more
        and drops out of the device's discovery topic set.
        """
        self._mark_own_publish(topic)
        try:
            await mqtt_util.async_publish(self.hass, topic, "", qos=1, retain=True)
        except Exception:  # noqa: BLE001 - never break the entry on a publish error
            _LOGGER.warning("Unable to remove stale discovery config on %s", topic, exc_info=True)
            return

        _LOGGER.info("Removed stale MQTT discovery config on %s", topic)


__all__ = [
    "OWN_PUBLISH_GRACE_SECONDS",
    "PHASE_COMMAND_TEMPLATE",
    "SUPERSEDED_DISCOVERY_OBJECTS",
    "FirmwareDiscoveryPatcher",
    "migrate_collapsed_number_ids",
]
