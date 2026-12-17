"""Diagnostics recorder: a bounded, searchable MQTT log for one device.

The Diagnostics page is the place a customer or support engineer looks when a
unit behaves unexpectedly.  It answers two kinds of question without asking
anyone to open a shell on the Home Assistant host:

* what did the unit publish, and what did Home Assistant send to it?
* is the unit online, which optional features did it announce, and what did
  recent controls do?

Storage is deliberately tiny and bounded.  Every device owns one ring
directory under ``<config>/hoymiles_diagnostics/mqtt/<dev_id>/`` with a hard
byte budget (2 MB by default, measured in real bytes on disk):

* ``active.log`` is appended as compact JSON lines
  ``{"ts":..., "topic":..., "data":...}`` - only the time, the topic and the
  payload, exactly what is needed to replay a problem.
* once ``active.log`` reaches ``ACTIVE_MAX_BYTES`` it is gzip-compressed into
  ``seg-<seq>-<first_ms>-<last_ms>.log.gz`` and a fresh active file starts.
* when the compressed segments plus the active file exceed the budget, the
  oldest segments are deleted.  There is no way for the log to grow without
  bound, and a write error never reaches the integration's normal paths.

The high-rate ``quick/state`` heartbeat (one message per second per unit) is
the only topic that is sampled: one persisted entry per 30 s by default.  It
still enters the in-memory live ring untouched, so the Live log on the page
shows every message, and the exported summary reports the real receive rate.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import logging
import os
import re
import shutil
import time
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)


DATA_KEY = "_diagnostics"
STORE_KEY = "hoymiles.diagnostics"
STORE_VERSION = 1

DEFAULT_QUOTA_BYTES = 2 * 1024 * 1024
MIN_QUOTA_BYTES = 512 * 1024
MAX_QUOTA_BYTES = 32 * 1024 * 1024
DEFAULT_SAMPLE_INTERVAL_S = 30
MIN_SAMPLE_INTERVAL_S = 1
MAX_SAMPLE_INTERVAL_S = 3600
ACTIVE_MAX_BYTES = 256 * 1024
MAX_PAYLOAD_STORE = 16 * 1024
MEMORY_MAX = 400
CONTROL_MAX = 50
ECHO_TTL_S = 10.0
CONFIRM_WINDOW_S = 30.0
WRITER_INTERVAL_S = 0.5
HISTORY_LIMIT_DEFAULT = 300
HISTORY_LIMIT_MAX = 2000
EXPORT_LIMIT_DEFAULT = 20000
EXPORT_LIMIT_MAX = 50000

STAT_DIR_NAME = "hoymiles_diagnostics"
S_IMMEDIATE = "set"
S_COMMAND = "command"
S_TRIGGER = "trigger"
S_GET = "get"

# ---------------------------------------------------------------------------
# Small pure helpers (also used by the tests)
# ---------------------------------------------------------------------------


def _local_iso(epoch: float | None = None) -> str:
    """Millisecond local timestamp with UTC offset: ``2026-12-15T16:53:25.519+08:00``."""
    moment = datetime.fromtimestamp(epoch if epoch is not None else time.time())
    return moment.astimezone().isoformat(timespec="milliseconds")


def _epoch_of_iso(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None


def _direction(topic: str) -> str:
    """``tx`` for topics Home Assistant writes, ``rx`` for what the unit reports."""
    if topic.startswith("hoymiles/"):
        return "tx"
    if topic == "homeassistant/status":
        return "tx"
    last = topic.rsplit("/", 1)[-1]
    if last in (S_IMMEDIATE, S_COMMAND, S_TRIGGER, S_GET):
        return "tx"
    return "rx"


def _is_command_topic(topic: str) -> bool:
    return (
        topic.startswith("homeassistant/")
        and topic.rsplit("/", 1)[-1] in (S_IMMEDIATE, S_COMMAND, S_TRIGGER, S_GET)
        and not topic.endswith("/config")
    )


def _normalise_topic(topic: str, dev_id: str) -> str:
    if dev_id and dev_id in topic:
        return topic.replace(dev_id, "<dev>")
    return topic


def _is_device_exchange_topic(topic: str) -> bool:
    """True only for topics exchanged between Home Assistant and the device.

    Integration-owned bookkeeping topics under ``hoymiles/<dev_id>/...``
    (availability, role/phase gates, EMS mode mirror) stay internal to Home
    Assistant and are excluded from diagnostics, history, live logs and stats.
    """
    return topic.startswith("homeassistant/")


def _payload_data(text: str) -> Any:
    """Store JSON as real JSON, anything else as its text, capped defensively."""
    if len(text) > MAX_PAYLOAD_STORE:
        return text[:MAX_PAYLOAD_STORE] + "…[truncated]"
    stripped = text.strip()
    if not stripped:
        return ""
    if stripped[0] in "{[\"" or stripped in ("true", "false", "null") or _looks_numeric(stripped):
        try:
            return json.loads(stripped)
        except (ValueError, TypeError):
            return text
    return text


_NUM_RE = re.compile(r"^-?\d+(\.\d+)?([eE][+-]?\d+)?$")


def _looks_numeric(text: str) -> bool:
    return bool(_NUM_RE.match(text))


def _data_to_text(data: Any) -> str:
    if isinstance(data, str):
        return data
    try:
        return json.dumps(data, separators=(",", ":"), ensure_ascii=False)
    except (TypeError, ValueError):
        return str(data)


def _payload_text_for_search(entry: dict[str, Any]) -> str:
    return _data_to_text(entry.get("data"))


def _extract_dev(topic: str, known: set[str] | frozenset[str]) -> str | None:
    """The device id a topic belongs to, or ``None`` when it is not ours."""
    parts = topic.split("/")
    if len(parts) < 2:
        return None
    head = parts[0]
    if head == "hoymiles":
        candidate = parts[1]
        return candidate if candidate in known else None
    if head == "homeassistant":
        # homeassistant/<dev>/<group>/meta  or  homeassistant/<comp>/<dev>/...
        for index in (2, 1) if len(parts) > 2 else (1,):
            if index < len(parts) and parts[index] in known:
                return parts[index]
    return None


# Action names shown in "Recent controls".  Keyed by the protocol object name.
_ACTION_LABELS: dict[str, dict[str, str]] = {
    "power_ctrl": {"en": "Set target power", "zh": "设置目标功率"},
    "output_power": {"en": "Set output power limit", "zh": "设置输出功率上限"},
    "input_power": {"en": "Set input power limit", "zh": "设置输入功率上限"},
    "phase_output_power": {"en": "Set per-phase output limit", "zh": "设置分相输出限值"},
    "phase_input_power": {"en": "Set per-phase input limit", "zh": "设置分相输入限值"},
    "phase_house_in_power": {"en": "Set per-phase house input limit", "zh": "设置多相入户限值"},
    "feed_power": {"en": "Set feed-in limit", "zh": "设置馈网限值"},
    "meter_ctrl": {"en": "Set virtual meter", "zh": "设置虚拟电表"},
    "fine_ctrl": {"en": "Fine control", "zh": "精准控制"},
    "fan": {"en": "Set fan", "zh": "设置风扇"},
    "heat": {"en": "Set heating", "zh": "设置加热"},
    "soc_h_limit": {"en": "Set charge SOC limit", "zh": "设置充电截止电量"},
    "soc_l_limit": {"en": "Set discharge SOC limit", "zh": "设置放电截止电量"},
    "ems_mode": {"en": "Change EMS mode", "zh": "切换 EMS 模式"},
    "switch": {"en": "Power on / off", "zh": "开关机控制"},
    "reboot": {"en": "Restart device", "zh": "重启设备"},
    "tou_day_plan": {"en": "Send TOU day plan", "zh": "下发分时日电价计划"},
    "tou_week_plan": {"en": "Send TOU week plan", "zh": "下发分时周计划"},
    "tou_plan": {"en": "Read TOU plan", "zh": "读取分时计划"},
}


def _topic_object(dev_id: str, topic: str) -> str | None:
    parts = topic.split("/")
    if not parts or parts[0] != "homeassistant":
        return None
    if len(parts) >= 4 and parts[2] == dev_id:
        if parts[1] == "switch":
            return "switch"
        if parts[1] == "button":
            return parts[3]
    if len(parts) >= 4 and parts[1] == dev_id:
        return parts[2]
    if len(parts) >= 4:
        return parts[3]
    return None


def _action_label(dev_id: str, topic: str) -> dict[str, str]:
    obj = _topic_object(dev_id, topic)
    if obj and obj in _ACTION_LABELS:
        return _ACTION_LABELS[obj]
    tail = "/".join(topic.split("/")[-2:])
    return {"en": tail, "zh": tail}


# ---------------------------------------------------------------------------
# Customer-facing feature catalog
# ---------------------------------------------------------------------------
# ``caps`` is what the unit announced *fresh* in its current profile.  A
# customer does not care about the string ``phase_house_in_power``; these are
# the plain-language features behind them.  ``roles`` limits a row to the
# roles that can actually have the feature, so a slave is not shown a list of
# "missing" master-only controls.
_FEATURES: tuple[dict[str, Any], ...] = (
    {"id": "battery", "label": {"en": "Battery readings", "zh": "电池信息"},
     "caps": ("bat_p", "soc"), "roles": None},
    {"id": "soc_limits", "label": {"en": "Charge / discharge SOC limits", "zh": "充放电截止电量"},
     "caps": ("soc_h_limit", "soc_l_limit"), "roles": None},
    {"id": "ems_mode", "label": {"en": "EMS mode selection", "zh": "EMS 模式选择"},
     "caps": ("ems_mode",), "roles": None},
    {"id": "switch", "label": {"en": "On / off control", "zh": "开关机控制"},
     "caps": ("switch",), "roles": None},
    {"id": "reboot", "label": {"en": "Remote restart", "zh": "远程重启"},
     "caps": ("reboot",), "roles": None},
    {"id": "fan", "label": {"en": "Fan control", "zh": "风扇控制"},
     "caps": ("fan",), "roles": None},
    {"id": "heat", "label": {"en": "Heating control", "zh": "加热控制"},
     "caps": ("heat",), "roles": None},
    {"id": "power_ctrl", "label": {"en": "Target power (MQTT control)", "zh": "功率控制（目标功率）"},
     "caps": ("power_ctrl",), "roles": ("master", "single")},
    {"id": "output_power", "label": {"en": "Output power limit", "zh": "输出功率上限"},
     "caps": ("output_power",), "roles": ("master", "single")},
    {"id": "input_power", "label": {"en": "Input power limit", "zh": "输入功率上限"},
     "caps": ("input_power",), "roles": ("master", "single")},
    {"id": "meter_ctrl", "label": {"en": "Virtual meter", "zh": "虚拟电表"},
     "caps": ("meter_ctrl",), "roles": ("master", "single")},
    {"id": "fine_ctrl", "label": {"en": "Fine control", "zh": "精准控制"},
     "caps": ("fine_ctrl",), "roles": ("single",)},
    {"id": "feed_power", "label": {"en": "Feed-in limit", "zh": "馈网限值"},
     "caps": ("feed_power",), "roles": ("master", "single")},
    {"id": "phase_output_power", "label": {"en": "Per-phase output limit", "zh": "多相输出限值"},
     "caps": ("phase_output_power",), "roles": ("master", "single")},
    {"id": "phase_input_power", "label": {"en": "Per-phase input limit", "zh": "多相输入限值"},
     "caps": ("phase_input_power",), "roles": ("master", "single")},
    {"id": "phase_house_in_power", "label": {"en": "Per-phase house input limit", "zh": "多相入户限值"},
     "caps": ("phase_house_in_power",), "roles": ("master", "single")},
)


def _features(role: str | None, caps: set[str]) -> dict[str, Any]:
    """Split the feature catalog into detected / not detected for this role."""
    detected: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    for item in _FEATURES:
        roles = item["roles"]
        if role in ("master", "single", "slave") and roles is not None and role not in roles:
            continue
        row = {
            "id": item["id"],
            "label": item["label"],
            "caps": list(item["caps"]),
        }
        hit = any(cap in caps for cap in item["caps"])
        (detected if hit else missing).append(row)
    return {"role": role or "", "detected": detected, "missing": missing}


# ---------------------------------------------------------------------------
# Storage primitives (blocking; always run in an executor)
# ---------------------------------------------------------------------------


@dataclass
class Segment:
    name: str
    size: int
    first_epoch: float | None = None
    last_epoch: float | None = None


_SEG_RE = re.compile(r"^seg-(\d+)-(\d+)-(\d+)\.log\.gz$")


def _scan_directory(directory: Path) -> dict[str, Any]:
    directory.mkdir(parents=True, exist_ok=True)
    segments: list[Segment] = []
    next_seq = 1
    for path in directory.iterdir():
        if not path.is_file():
            continue
        match = _SEG_RE.match(path.name)
        if not match:
            continue
        seq = int(match.group(1))
        next_seq = max(next_seq, seq + 1)
        try:
            size = path.stat().st_size
        except OSError:
            continue
        segments.append(
            Segment(
                name=path.name,
                size=size,
                first_epoch=int(match.group(2)) / 1000.0,
                last_epoch=int(match.group(3)) / 1000.0,
            )
        )
    segments.sort(key=lambda s: s.name)
    active = directory / "active.log"
    active_bytes = 0
    first_epoch: float | None = None
    last_epoch: float | None = None
    if active.is_file():
        try:
            active_bytes = active.stat().st_size
            if active_bytes:
                with open(active, "r", encoding="utf-8", errors="replace") as handle:
                    first_line = handle.readline()
                    last_line = first_line
                    for line in handle:
                        if line.strip():
                            last_line = line
                for line, target in ((first_line, "first"), (last_line, "last")):
                    try:
                        ts = json.loads(line).get("ts")
                    except (ValueError, TypeError):
                        ts = None
                    epoch = _epoch_of_iso(ts)
                    if epoch is not None:
                        if target == "first":
                            first_epoch = epoch
                        last_epoch = epoch
        except OSError:
            active_bytes = 0
    return {
        "segments": segments,
        "next_seq": next_seq,
        "active_bytes": active_bytes,
        "active_first_epoch": first_epoch,
        "active_last_epoch": last_epoch,
    }


def _append_text(path: str, text: str) -> None:
    with open(path, "a", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def _gzip_rotate(active: str, target: str) -> int:
    """Compress ``active`` into ``target`` and remove the plain active file."""
    with open(active, "rb") as source, gzip.open(target, "wb", compresslevel=6) as dest:
        shutil.copyfileobj(source, dest)
    try:
        os.remove(active)
    except OSError:
        pass
    return os.path.getsize(target)


def _unlink_quiet(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def _read_lines(path: str) -> list[str]:
    try:
        if path.endswith(".gz"):
            with gzip.open(path, "rt", encoding="utf-8", errors="replace") as handle:
                return handle.read().splitlines()
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read().splitlines()
    except (OSError, EOFError, ValueError):
        return []


# ---------------------------------------------------------------------------
# Per-device ring
# ---------------------------------------------------------------------------


class DeviceLog:
    """One device's in-memory live ring, control history and disk ring."""

    def __init__(self, hass: HomeAssistant, recorder: "DiagnosticsRecorder", dev_id: str) -> None:
        self.hass = hass
        self.recorder = recorder
        self.dev_id = dev_id
        self.directory = recorder.base_dir / "mqtt" / dev_id
        self.active_path = self.directory / "active.log"
        self._loaded = False
        self._load_lock = asyncio.Lock()
        self._io_lock = asyncio.Lock()
        self.segments: list[Segment] = []
        self.next_seq = 1
        self.active_bytes = 0
        self.active_first_epoch: float | None = None
        self.active_last_epoch: float | None = None
        self.pending: list[tuple[str, float]] = []
        self.pending_bytes = 0
        self.pending_first_epoch: float | None = None
        self.pending_last_epoch: float | None = None
        self.recent: deque[dict[str, Any]] = deque(maxlen=MEMORY_MAX)
        self.controls: deque[dict[str, Any]] = deque(maxlen=CONTROL_MAX)
        self._pending_cmds: list[dict[str, Any]] = []
        self.stats: dict[str, dict[str, Any]] = {}
        self.listeners: set[Callable[[dict[str, Any]], None]] = set()
        self.retained_cache: dict[str, str] = {}
        self.quick_count = 0
        self.quick_sampled = 0
        self.last_quick_epoch: float | None = None
        self.max_quick_gap = 0.0
        self.last_persisted_quick: float | None = None
        self.last_persist_epoch: float | None = None
        self.last_rx_epoch: float | None = None
        self.last_tx_epoch: float | None = None
        self.dropped_segments = 0
        self.error: str | None = None

    # ------------------------------------------------------------ persistence

    async def async_load(self) -> None:
        if self._loaded:
            return
        async with self._load_lock:
            if self._loaded:
                return
            try:
                info = await self.hass.async_add_executor_job(_scan_directory, self.directory)
            except Exception as exc:  # noqa: BLE001 - a broken disk must not break setup
                self.error = str(exc)
                _LOGGER.warning("Diagnostics directory for %s unavailable: %s", self.dev_id, exc)
                info = {}
            self.segments = list(info.get("segments") or [])
            self.next_seq = int(info.get("next_seq") or 1)
            self.active_bytes = int(info.get("active_bytes") or 0)
            self.active_first_epoch = info.get("active_first_epoch")
            self.active_last_epoch = info.get("active_last_epoch")
            self._loaded = True

    def used_bytes(self) -> int:
        return sum(seg.size for seg in self.segments) + self.active_bytes

    @property
    def oldest_epoch(self) -> float | None:
        if self.segments:
            first = self.segments[0].first_epoch
            if first is not None:
                return first
        return self.active_first_epoch

    @property
    def newest_epoch(self) -> float | None:
        if self.active_last_epoch is not None:
            return self.active_last_epoch
        if self.last_persist_epoch is not None:
            return self.last_persist_epoch
        if self.segments:
            return self.segments[-1].last_epoch
        return None

    def _quota(self) -> int:
        return int(self.recorder.settings.get("quota_bytes") or DEFAULT_QUOTA_BYTES)

    async def flush(self) -> None:
        await self.async_load()
        if not self.pending:
            return
        async with self._io_lock:
            if not self.pending:
                return
            batch = self.pending
            self.pending = []
            self.pending_bytes = 0
            self.pending_first_epoch = None
            self.pending_last_epoch = None
            try:
                if self.active_bytes >= ACTIVE_MAX_BYTES:
                    await self._rotate_locked()
                chunk: list[str] = []
                chunk_bytes = 0
                chunk_first: float | None = None
                chunk_last: float | None = None
                for line, epoch in batch:
                    line_bytes = len(line.encode("utf-8"))
                    if chunk and self.active_bytes + chunk_bytes + line_bytes > ACTIVE_MAX_BYTES:
                        await self._append_chunk_locked(
                            "".join(chunk), chunk_bytes, chunk_first, chunk_last
                        )
                        chunk = []
                        chunk_bytes = 0
                        chunk_first = None
                    if self.active_bytes > 0 and self.active_bytes + line_bytes > ACTIVE_MAX_BYTES:
                        await self._rotate_locked()
                    if not chunk:
                        chunk_first = epoch
                    chunk.append(line)
                    chunk_bytes += line_bytes
                    chunk_last = epoch
                if chunk:
                    await self._append_chunk_locked(
                        "".join(chunk), chunk_bytes, chunk_first, chunk_last
                    )
                self.error = None
            except Exception as exc:  # noqa: BLE001 - never break the integration
                if self.error != str(exc):
                    _LOGGER.warning("Unable to write diagnostics log for %s: %s", self.dev_id, exc)
                self.error = str(exc)

    async def _append_chunk_locked(
        self,
        text: str,
        nbytes: int,
        first_epoch: float | None,
        last_epoch: float | None,
    ) -> None:
        await self.hass.async_add_executor_job(_append_text, str(self.active_path), text)
        if self.active_first_epoch is None and self.active_bytes == 0:
            self.active_first_epoch = first_epoch or time.time()
        self.active_bytes += nbytes
        self.active_last_epoch = last_epoch or time.time()
        if self.active_bytes >= ACTIVE_MAX_BYTES:
            await self._rotate_locked()
        else:
            await self._enforce_quota_locked()

    async def _rotate_locked(self) -> None:
        if self.active_bytes <= 0:
            return
        first = self.active_first_epoch or time.time()
        last = self.active_last_epoch or first
        seq = self.next_seq
        self.next_seq += 1
        name = f"seg-{seq:06d}-{int(first * 1000)}-{int(last * 1000)}.log.gz"
        target = str(self.directory / name)
        try:
            size = await self.hass.async_add_executor_job(
                _gzip_rotate, str(self.active_path), target
            )
        except Exception as exc:  # noqa: BLE001
            self.error = str(exc)
            _LOGGER.warning("Unable to rotate diagnostics log for %s: %s", self.dev_id, exc)
            return
        self.segments.append(Segment(name=name, size=size, first_epoch=first, last_epoch=last))
        self.active_bytes = 0
        self.active_first_epoch = None
        self.active_last_epoch = None
        await self._enforce_quota_locked()

    async def _enforce_quota_locked(self) -> None:
        quota = self._quota()
        total = self.used_bytes()
        removed = False
        while self.segments and total > quota:
            seg = self.segments.pop(0)
            await self.hass.async_add_executor_job(_unlink_quiet, str(self.directory / seg.name))
            total -= seg.size
            self.dropped_segments += 1
            removed = True
        retain_days = int(self.recorder.settings.get("retention_days") or 0)
        if retain_days > 0:
            cutoff = time.time() - retain_days * 86400
            while self.segments:
                seg = self.segments[0]
                if seg.last_epoch is not None and seg.last_epoch < cutoff:
                    await self.hass.async_add_executor_job(
                        _unlink_quiet, str(self.directory / seg.name)
                    )
                    self.segments.pop(0)
                    removed = True
                else:
                    break
            if (
                self.active_bytes > 0
                and self.active_last_epoch is not None
                and self.active_last_epoch < cutoff
            ):
                await self.hass.async_add_executor_job(_unlink_quiet, str(self.active_path))
                self.active_bytes = 0
                self.active_first_epoch = None
                self.active_last_epoch = None
                self.last_persist_epoch = (
                    self.segments[-1].last_epoch if self.segments else None
                )
                removed = True

    async def async_enforce_quota(self) -> None:
        await self.async_load()
        async with self._io_lock:
            await self._enforce_quota_locked()

    # --------------------------------------------------------------- recording

    def _notify(self, entry: dict[str, Any]) -> None:
        for listener in list(self.listeners):
            try:
                listener(entry)
            except Exception:  # noqa: BLE001 - a browser listener must not break logging
                _LOGGER.debug("Diagnostics listener failed", exc_info=True)

    def _update_stats(
        self,
        norm: str,
        topic: str,
        payload_bytes: int,
        now: float,
        payload_data: Any,
        direction: str,
    ) -> None:
        stats = self.stats.get(norm)
        if stats is None:
            stats = {
                "topic": norm,
                "example": topic,
                "dir": direction,
                "count": 0,
                "bytes": 0,
                "max_size": 0,
                "first_ts": _local_iso(now),
                "last_ts": _local_iso(now),
                "last_epoch": now,
                "max_gap_s": 0.0,
                "avg_gap_s": 0.0,
                "last_payload": None,
            }
            self.stats[norm] = stats
        gap = now - float(stats["last_epoch"])
        if 0 <= gap < 3600:
            stats["max_gap_s"] = max(float(stats["max_gap_s"]), round(gap, 2))
            n = stats["count"]
            stats["avg_gap_s"] = round(
                (float(stats["avg_gap_s"]) * max(n - 1, 0) + gap) / max(n, 1), 3
            )
        stats["count"] += 1
        stats["bytes"] += payload_bytes
        stats["max_size"] = max(int(stats["max_size"]), payload_bytes)
        stats["last_ts"] = _local_iso(now)
        stats["last_epoch"] = now
        stats["last_payload"] = _data_to_text(payload_data)[:160]

    def record_rx(
        self,
        topic: str,
        text: str,
        retained: bool,
        *,
        now: float | None = None,
    ) -> None:
        """A message read from the broker (device or another client)."""
        now = now if now is not None else time.time()
        data = _payload_data(text)
        self._record(topic, text, data, "rx", retained, now)

    def _record(
        self,
        topic: str,
        text: str,
        data: Any,
        direction: str,
        retained: bool,
        now: float,
        *,
        persist: bool = True,
        source: str | None = None,
    ) -> None:
        if not _is_device_exchange_topic(topic):
            return
        ts = _local_iso(now)
        payload_bytes = len(text.encode("utf-8"))
        norm = _normalise_topic(topic, self.dev_id)
        self._update_stats(norm, topic, payload_bytes, now, data, direction)

        is_quick = topic.endswith("/quick/state") and direction == "rx"
        gap_from_last: float | None = None
        if is_quick:
            if self.last_quick_epoch is not None:
                gap_from_last = now - self.last_quick_epoch
            self.quick_count += 1
            if gap_from_last is not None and 0 <= gap_from_last < 120:
                self.max_quick_gap = max(self.max_quick_gap, round(gap_from_last, 2))
        if direction == "rx":
            self.last_rx_epoch = now
        else:
            self.last_tx_epoch = now

        entry = {
            "ts": ts,
            "epoch": round(now, 3),
            "topic": topic,
            "data": data,
            "dir": direction,
            "retained": bool(retained),
        }
        self.recent.append(entry)
        self._notify(entry)

        if is_quick:
            self._check_confirmations(topic, data, now)
            if persist:
                should = True
                interval = int(self.recorder.settings.get("sample_interval_s") or 0)
                if interval > 0:
                    last = self.last_persisted_quick
                    # Keep the first heartbeat and then at most one every
                    # ``interval`` seconds.  A long outage still stores the first
                    # beat on return because the gap then exceeds the interval.
                    should = last is None or (now - last >= interval)
                if should:
                    self.last_persisted_quick = now
                    self.quick_sampled += 1
                    self._queue_line(ts, topic, data, now, direction)
            self.last_quick_epoch = now
            return

        if direction == "rx":
            self._check_confirmations(topic, data, now)
        if persist:
            self._queue_line(ts, topic, data, now, direction)

    def _queue_line(
        self, ts: str, topic: str, data: Any, now: float, direction: str = "rx"
    ) -> None:
        record: dict[str, Any] = {"ts": ts, "topic": topic, "data": data}
        # Direction is normally derivable from the topic (``/set`` is HA -> device,
        # the rest is device -> HA).  The one exception is a discovery config
        # this integration itself patched and republished: store the direction
        # on those few lines so history does not mislabel them as received.
        if direction == "tx" and _direction(topic) != "tx":
            record["d"] = "tx"
        line = json.dumps(
            record,
            separators=(",", ":"),
            ensure_ascii=False,
        ) + "\n"
        self.pending.append((line, now))
        self.pending_bytes += len(line.encode("utf-8"))
        if self.pending_first_epoch is None:
            self.pending_first_epoch = now
        self.pending_last_epoch = now
        self.last_persist_epoch = now

    # --------------------------------------------------------------- controls

    def note_control(
        self,
        topic: str,
        data: Any,
        *,
        ok: bool,
        source: str | None,
        now: float | None = None,
        repeat_interval: int | None = None,
    ) -> None:
        if not _is_command_topic(topic):
            return
        now = now if now is not None else time.time()
        text = _data_to_text(data)
        label = _action_label(self.dev_id, topic)
        source_text = source or ""
        is_repeat = "repeat" in source_text.lower() or bool(repeat_interval)
        # Coalesce a repeating lease: one row that shows the latest send and
        # how many times it was repeated, instead of 30 rows an hour.
        if self.controls:
            last = self.controls[-1]
            if (
                last.get("topic") == topic
                and last.get("payload_text") == text
                and ok
                and last.get("ok")
                and now - float(last.get("epoch") or 0) <= 180
            ):
                last["epoch"] = round(now, 3)
                last["ts"] = _local_iso(now)
                last["repeats"] = int(last.get("repeats") or 0) + 1
                if source_text:
                    last["source"] = source_text
                if repeat_interval:
                    last["repeat_interval"] = int(repeat_interval)
                return
        record: dict[str, Any] = {
            "ts": _local_iso(now),
            "epoch": round(now, 3),
            "label": label,
            "topic": topic,
            "payload": data,
            "payload_text": text[:400],
            "ok": bool(ok),
            "confirm": None,
            "confirm_ts": None,
            "source": source_text,
            "repeats": 0,
            "repeat": bool(is_repeat),
            "repeat_interval": int(repeat_interval) if repeat_interval else None,
        }
        self.controls.append(record)
        if ok:
            self._pending_cmds.append(record)

    def _check_confirmations(self, topic: str, data: Any, now: float) -> None:
        if not self._pending_cmds:
            return
        keep: list[dict[str, Any]] = []
        for rec in self._pending_cmds:
            if rec.get("confirm") is True:
                continue
            created = float(rec.get("epoch") or 0)
            if now - created > CONFIRM_WINDOW_S or rec.get("ok") is not True:
                continue
            cmd_topic = str(rec.get("topic") or "")
            payload = rec.get("payload")
            matched = False
            if topic.endswith("/event/state") and isinstance(data, dict):
                if cmd_topic.endswith("/ems_mode/command"):
                    matched = str(data.get("ems_mode")) == str(payload).strip()
                elif cmd_topic.endswith("/set"):
                    obj = _topic_object(self.dev_id, cmd_topic) or ""
                    value = data.get(obj)
                    if value is not None:
                        if isinstance(payload, dict) and isinstance(value, dict):
                            common = [k for k in payload if k in value]
                            if common and all(str(value.get(k)) == str(payload.get(k)) for k in common):
                                matched = True
                        else:
                            matched = _values_equal(payload, value)
            elif topic == f"hoymiles/{self.dev_id}/ems_mode/state":
                if cmd_topic.endswith("/ems_mode/command"):
                    matched = str(data).strip() == str(payload).strip()
            if matched:
                rec["confirm"] = True
                rec["confirm_ts"] = _local_iso(now)
            else:
                keep.append(rec)
        self._pending_cmds = keep

    # ------------------------------------------------------------------ query

    def _files_newest_first(self) -> list[tuple[str, str]]:
        files: list[tuple[str, str]] = []
        if self.active_bytes > 0:
            files.append((str(self.active_path), "plain"))
        for seg in reversed(self.segments):
            files.append((str(self.directory / seg.name), "gz"))
        return files

    async def async_query(
        self,
        *,
        limit: int = HISTORY_LIMIT_DEFAULT,
        before: float | None = None,
        direction: str | None = None,
        search: str | None = None,
        since: float | None = None,
        until: float | None = None,
    ) -> dict[str, Any]:
        await self.async_load()
        await self.flush()
        limit = max(1, min(int(limit), EXPORT_LIMIT_MAX))
        keyword = (search or "").strip().lower()
        collected: list[dict[str, Any]] = []
        has_more = False
        for path, _kind in self._files_newest_first():
            lines = await self.hass.async_add_executor_job(_read_lines, path)
            for raw in reversed(lines):
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    row = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                if not isinstance(row, dict):
                    continue
                topic = str(row.get("topic") or "")
                if not _is_device_exchange_topic(topic):
                    continue
                data = row.get("data")
                ts = row.get("ts")
                epoch = _epoch_of_iso(ts)
                if epoch is None:
                    continue
                direction_value = row.get("d") or _direction(topic)
                if direction and direction != "all" and direction_value != direction:
                    continue
                if before is not None and epoch >= before:
                    continue
                if since is not None and epoch < since:
                    continue
                if until is not None and epoch > until:
                    continue
                if keyword:
                    haystack = (topic + " " + _data_to_text(data)).lower()
                    if keyword not in haystack:
                        continue
                collected.append(
                    {
                        "ts": ts,
                        "epoch": round(epoch, 3),
                        "topic": topic,
                        "data": data,
                        "dir": direction_value,
                    }
                )
                if len(collected) >= limit:
                    has_more = True
                    break
            if has_more:
                break
        collected.reverse()
        return {
            "entries": collected,
            "has_more": has_more,
            "count": len(collected),
            "used_bytes": self.used_bytes(),
        }

    async def async_clear(self) -> None:
        await self.async_load()
        async with self._io_lock:
            for seg in list(self.segments):
                await self.hass.async_add_executor_job(_unlink_quiet, str(self.directory / seg.name))
            await self.hass.async_add_executor_job(_unlink_quiet, str(self.active_path))
            self.segments = []
            self.active_bytes = 0
            self.active_first_epoch = None
            self.active_last_epoch = None
            self.pending = []
            self.pending_bytes = 0
            self.pending_first_epoch = None
            self.pending_last_epoch = None
            self.recent.clear()
            self.stats.clear()
            self.quick_count = 0
            self.quick_sampled = 0
            self.last_quick_epoch = None
            self.max_quick_gap = 0.0
            self.last_persisted_quick = None
            self.last_persist_epoch = None
            self.last_rx_epoch = None
            self.last_tx_epoch = None
            self.dropped_segments = 0
            self.error = None


def _values_equal(expected: Any, actual: Any) -> bool:
    try:
        return abs(float(expected) - float(actual)) < 0.05
    except (TypeError, ValueError):
        return str(expected).strip() == str(actual).strip()


# ---------------------------------------------------------------------------
# Dedicated broker sniffer
# ---------------------------------------------------------------------------


class DiagSniffer:
    """A small second MQTT client that watches the whole topic tree.

    Why not subscribe ``homeassistant/#`` through Home Assistant's own MQTT
    integration?  That client dispatches every matching subscription, so a
    wildcard would deliver each message a second time to the integration's
    real handlers.  A separate connection sees the same traffic exactly once
    and never touches the normal callback paths.  It only subscribes; it never
    publishes.
    """

    TOPICS = ("homeassistant/#", "hoymiles/#")

    def __init__(self, hass: HomeAssistant, recorder: "DiagnosticsRecorder") -> None:
        self.hass = hass
        self.recorder = recorder
        self._client: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self.connected = False
        self.error: str | None = None

    def _broker(self) -> dict[str, Any] | None:
        try:
            entries = self.hass.config_entries.async_entries("mqtt")
        except Exception:  # noqa: BLE001
            entries = []
        for entry in entries:
            data = dict(getattr(entry, "data", {}) or {})
            if data.get("broker"):
                return data
        return None

    async def async_start(self) -> None:
        try:
            import paho.mqtt.client as paho  # noqa: PLC0415
        except Exception as exc:  # noqa: BLE001 - paho ships with HA mqtt, but be safe
            self.error = f"paho-mqtt unavailable: {exc}"
            _LOGGER.debug("Diagnostics MQTT sniffer unavailable: %s", exc)
            return
        broker = self._broker()
        if not broker:
            self.error = "MQTT broker configuration not found"
            _LOGGER.debug("Diagnostics MQTT sniffer: %s", self.error)
            return
        self._loop = asyncio.get_running_loop()
        host = str(broker.get("broker"))
        port = int(broker.get("port") or 1883)
        protocol = paho.MQTTv5 if str(broker.get("protocol") or "") == "5" else paho.MQTTv311
        kwargs: dict[str, Any] = {
            "client_id": f"hoymiles-diag-{uuid.uuid4().hex[:10]}",
            "protocol": protocol,
        }
        if protocol != paho.MQTTv5:
            kwargs["clean_session"] = True
        try:
            from paho.mqtt.enums import CallbackAPIVersion  # noqa: PLC0415

            client = paho.Client(CallbackAPIVersion.VERSION2, **kwargs)
        except Exception:
            kwargs.pop("clean_session", None)
            client = paho.Client(**kwargs)
        self._client = client
        username = broker.get("username")
        password = broker.get("password")
        if username:
            client.username_pw_set(str(username), str(password) if password is not None else None)
        transport = str(broker.get("transport") or "tcp")
        if transport == "websockets":
            try:
                client = paho.Client(
                    transport="websockets",
                    **{k: v for k, v in kwargs.items() if k != "client_id"},
                    client_id=kwargs["client_id"],
                )
                self._client = client
                if username:
                    client.username_pw_set(str(username), str(password) if password is not None else None)
            except Exception as exc:  # noqa: BLE001
                _LOGGER.debug("Diagnostics sniffer websocket transport failed: %s", exc)
        if broker.get("certificate"):
            try:
                cert = broker.get("certificate")
                if cert == "auto":
                    client.tls_set()
                else:
                    client.tls_set(ca_certs=str(cert))
                if broker.get("client_cert"):
                    client.tls_set(
                        ca_certs=None if cert == "auto" else str(cert),
                        certfile=str(broker.get("client_cert")),
                        keyfile=str(broker.get("client_key") or ""),
                    )
                if broker.get("tls_insecure"):
                    client.tls_insecure_set(True)
            except Exception as exc:  # noqa: BLE001
                _LOGGER.debug("Diagnostics sniffer TLS setup failed: %s", exc)
        client.reconnect_delay_set(min_delay=2, max_delay=60)

        def _on_connect(client: Any, userdata: Any, flags: Any, rc: Any, *args: Any) -> None:
            ok = rc == 0
            if hasattr(rc, "is_failure"):
                ok = not rc.is_failure
            self.connected = ok
            if ok:
                try:
                    for topic in self.TOPICS:
                        client.subscribe(topic, qos=0)
                    _LOGGER.debug("Diagnostics MQTT sniffer connected to %s:%s", host, port)
                except Exception as exc:  # noqa: BLE001
                    _LOGGER.debug("Diagnostics sniffer subscribe failed: %s", exc)

        def _on_disconnect(client: Any, userdata: Any, *args: Any) -> None:
            self.connected = False

        def _on_message(client: Any, userdata: Any, message: Any) -> None:
            try:
                payload = message.payload
                if isinstance(payload, (bytes, bytearray)):
                    text = bytes(payload).decode("utf-8", errors="replace")
                else:
                    text = str(payload or "")
                loop = self._loop
                if loop is not None and not loop.is_closed():
                    loop.call_soon_threadsafe(
                        self.recorder.on_broker_message,
                        str(message.topic),
                        text,
                        int(getattr(message, "qos", 0) or 0),
                        bool(getattr(message, "retain", False)),
                    )
            except Exception:  # noqa: BLE001 - the sniffer thread must never die
                _LOGGER.debug("Diagnostics sniffer message error", exc_info=True)

        client.on_connect = _on_connect
        client.on_disconnect = _on_disconnect
        client.on_message = _on_message
        try:
            await self.hass.async_add_executor_job(
                lambda: self._connect(client, host, port)
            )
        except Exception as exc:  # noqa: BLE001
            self.error = str(exc)
            _LOGGER.debug("Diagnostics MQTT sniffer could not start: %s", exc)

    @staticmethod
    def _connect(client: Any, host: str, port: int) -> None:
        client.connect_async(host, port, keepalive=60)
        client.loop_start()

    async def async_stop(self) -> None:
        client = self._client
        self._client = None
        if client is None:
            return
        try:
            await self.hass.async_add_executor_job(self._stop_client, client)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Diagnostics sniffer stop failed", exc_info=True)

    @staticmethod
    def _stop_client(client: Any) -> None:
        try:
            client.disconnect()
        finally:
            try:
                client.loop_stop()
            except Exception:  # noqa: BLE001
                pass


# ---------------------------------------------------------------------------
# Recorder singleton
# ---------------------------------------------------------------------------


class DiagnosticsRecorder:
    """The integration-wide recorder: one ring per device + the sniffer."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.base_dir = Path(hass.config.path(STAT_DIR_NAME))
        self.settings: dict[str, Any] = {
            "quota_bytes": DEFAULT_QUOTA_BYTES,
            "sample_interval_s": DEFAULT_SAMPLE_INTERVAL_S,
            "retention_days": 0,
        }
        self._store: Store = Store(hass, STORE_VERSION, STORE_KEY)
        self._loaded = False
        self.devlogs: dict[str, DeviceLog] = {}
        self.known: set[str] = set()
        self._writer_task: asyncio.Task | None = None
        self._sniffer: DiagSniffer | None = None
        self._pending_publishes: dict[int, dict[str, Any]] = {}
        self._publish_seq = 0
        self._echoes: dict[tuple[str, str], deque[float]] = {}
        self._stop_unsub: Any = None
        self._setup_ready = asyncio.Event()

    # ----------------------------------------------------------------- setup

    async def async_wait_ready(self) -> None:
        await self._setup_ready.wait()

    async def async_setup(self) -> None:
        await self._async_load_settings()
        try:
            await self.hass.async_add_executor_job(self.base_dir.mkdir, 0o755, True, True)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Diagnostics directory creation deferred", exc_info=True)
        # Discover every configured device up front so the sniffer can route
        # messages that arrive before each entry's setup finishes.
        try:
            for entry in self.hass.config_entries.async_entries(DOMAIN):
                dev_id = (getattr(entry, "data", {}) or {}).get("dev_id")
                if isinstance(dev_id, str) and dev_id:
                    try:
                        from .const import device_family  # noqa: PLC0415

                        if device_family(dev_id) == "inverter":
                            continue
                    except Exception:  # noqa: BLE001
                        pass
                    self.known.add(dev_id)
        except Exception:  # noqa: BLE001
            pass
        if self._writer_task is None or self._writer_task.done():
            # Long-running loop: must be a background task so it never blocks
            # Home Assistant's startup or orderly shutdown.
            self._writer_task = self.hass.async_create_background_task(
                self._writer_loop(), name="hoymiles_diagnostics_writer"
            )
        if self._sniffer is None:
            sniffer = DiagSniffer(self.hass, self)
            self._sniffer = sniffer
            try:
                await sniffer.async_start()
            except Exception:  # noqa: BLE001
                _LOGGER.debug("Diagnostics sniffer setup failed", exc_info=True)
        try:
            self._stop_unsub = self.hass.bus.async_listen_once(
                "homeassistant_stop", self._async_on_stop
            )
        except Exception:  # noqa: BLE001
            pass

    async def _async_on_stop(self, _event: Any) -> None:
        await self.async_shutdown()

    async def _async_load_settings(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            data = await self._store.async_load()
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Unable to read diagnostics settings", exc_info=True)
            data = None
        if isinstance(data, dict):
            try:
                self.settings["quota_bytes"] = max(
                    MIN_QUOTA_BYTES,
                    min(MAX_QUOTA_BYTES, int(data.get("quota_bytes") or DEFAULT_QUOTA_BYTES)),
                )
            except (TypeError, ValueError):
                pass
            try:
                self.settings["sample_interval_s"] = max(
                    MIN_SAMPLE_INTERVAL_S,
                    min(MAX_SAMPLE_INTERVAL_S, int(data.get("sample_interval_s") or DEFAULT_SAMPLE_INTERVAL_S)),
                )
            except (TypeError, ValueError):
                pass
            try:
                self.settings["retention_days"] = max(0, min(365, int(data.get("retention_days") or 0)))
            except (TypeError, ValueError):
                pass

    async def _async_save_settings(self) -> None:
        try:
            await self._store.async_save(dict(self.settings))
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Unable to save diagnostics settings", exc_info=True)

    async def async_register_device(self, dev_id: str) -> DeviceLog:
        _ = await self._async_load_settings_ready()
        self.known.add(dev_id)
        devlog = self.devlogs.get(dev_id)
        if devlog is None:
            devlog = DeviceLog(self.hass, self, dev_id)
            self.devlogs[dev_id] = devlog
        await devlog.async_load()
        await devlog.async_enforce_quota()
        return devlog

    async def _async_load_settings_ready(self) -> None:
        await self._async_load_settings()

    # ---------------------------------------------------------------- writer

    async def _writer_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(WRITER_INTERVAL_S)
                for devlog in list(self.devlogs.values()):
                    if devlog.pending:
                        try:
                            await devlog.flush()
                        except Exception:  # noqa: BLE001 - loop must keep running
                            _LOGGER.debug("Diagnostics flush failed", exc_info=True)
        except asyncio.CancelledError:
            for devlog in list(self.devlogs.values()):
                if devlog.pending:
                    try:
                        await devlog.flush()
                    except Exception:  # noqa: BLE001
                        pass
            raise

    # ----------------------------------------------------------- MQTT capture

    def _devlog_for(self, dev_id: str | None) -> DeviceLog | None:
        if not dev_id:
            return None
        devlog = self.devlogs.get(dev_id)
        if devlog is None and dev_id in self.known:
            devlog = DeviceLog(self.hass, self, dev_id)
            self.devlogs[dev_id] = devlog
        return devlog

    def _consume_echo(self, topic: str, text: str, now: float) -> bool:
        key = (topic, text)
        entries = self._echoes.get(key)
        if not entries:
            return False
        while entries and entries[0] < now:
            entries.popleft()
        if not entries:
            self._echoes.pop(key, None)
            return False
        entries.popleft()
        if not entries:
            self._echoes.pop(key, None)
        return True

    @callback
    def on_broker_message(self, topic: str, text: str, qos: int, retained: bool) -> None:
        if not _is_device_exchange_topic(topic):
            return
        now = time.time()
        dev_id = _extract_dev(topic, self.known)
        if not dev_id:
            return
        devlog = self._devlog_for(dev_id)
        if devlog is None:
            return
        if retained:
            digest = f"{len(text)}:{hash(text)}"
            if devlog.retained_cache.get(topic) == digest:
                return
            devlog.retained_cache[topic] = digest
        elif self._consume_echo(topic, text, now):
            # Already recorded (with its real source) by on_publish_result.
            return
        direction = _direction(topic)
        data = _payload_data(text)
        if direction == "tx" and _is_command_topic(topic):
            # Published by the frontend, an MQTT entity or another client -
            # not through mqtt_util.async_publish, otherwise the echo ledger
            # above would have matched.
            devlog._record(topic, text, data, "tx", False, now, source="frontend")
            devlog.note_control(topic, data, ok=True, source="frontend", now=now)
            return
        if retained:
            # Retained replay is stored as what it is: the broker's snapshot,
            # read by the subscriber.  On restart a changed retained payload is
            # recorded again; identical ones are skipped above.
            devlog._record(topic, text, data, direction, True, now, persist=True)
            return
        if direction == "tx":
            devlog._record(topic, text, data, "tx", False, now, source="ha")
        else:
            devlog._record(topic, text, data, "rx", False, now)

    def note_publish_start(
        self,
        topic: str,
        text: str,
        *,
        retain: bool = False,
        source: str | None = None,
    ) -> int | None:
        if not _is_device_exchange_topic(topic):
            return None
        dev_id = _extract_dev(topic, self.known)
        if not dev_id:
            return None
        now = time.time()
        entries = self._echoes.setdefault((topic, text), deque())
        while entries and entries[0] < now:
            entries.popleft()
        if len(entries) >= 16:
            entries.popleft()
        entries.append(now + ECHO_TTL_S)
        self._publish_seq += 1
        token = self._publish_seq
        self._pending_publishes[token] = {
            "topic": topic,
            "text": text,
            "retain": bool(retain),
            "source": source,
            "dev_id": dev_id,
            "epoch": now,
        }
        # Bound the token table even if a publish never returns.
        if len(self._pending_publishes) > 512:
            for key in list(self._pending_publishes)[:256]:
                self._pending_publishes.pop(key, None)
        return token

    def note_publish_result(self, token: int | None, ok: bool) -> None:
        if token is None:
            return
        pending = self._pending_publishes.pop(token, None)
        if pending is None:
            return
        topic = pending["topic"]
        text = pending["text"]
        dev_id = pending["dev_id"]
        now = time.time()
        devlog = self._devlog_for(dev_id)
        if devlog is None:
            return
        data = _payload_data(text)
        source = pending.get("source") or "integration"
        if ok:
            devlog._record(topic, text, data, "tx", pending.get("retain", False), now, source=source)
            if _is_command_topic(topic):
                devlog.note_control(topic, data, ok=True, source=source, now=now)
        elif _is_command_topic(topic):
            devlog.note_control(topic, data, ok=False, source=source, now=now)

    # -------------------------------------------------------------- listeners

    def recent_since(self, dev_id: str, since: float) -> list[dict[str, Any]]:
        """Return in-memory entries newer than ``since`` (live resume replay)."""
        devlog = self._devlog_for(dev_id)
        if devlog is None:
            return []
        out: list[dict[str, Any]] = []
        for entry in devlog.recent:
            if not _is_device_exchange_topic(str(entry.get("topic") or "")):
                continue
            try:
                epoch = float(entry.get("epoch") or 0)
            except (TypeError, ValueError):
                continue
            if epoch > since:
                out.append(dict(entry))
        return out

    def async_add_listener(self, dev_id: str, listener: Callable[[dict[str, Any]], None]) -> Callable[[], None]:
        devlog = self._devlog_for(dev_id)
        if devlog is None:
            return lambda: None
        devlog.listeners.add(listener)

        @callback
        def _remove() -> None:
            devlog.listeners.discard(listener)

        return _remove

    # -------------------------------------------------------------- summaries

    def _coordinator(self, dev_id: str) -> Any | None:
        for value in self.hass.data.get(DOMAIN, {}).values():
            if isinstance(value, dict) and value.get("dev_id") == dev_id:
                return value.get("coordinator")
        return None

    def _patcher(self, dev_id: str) -> Any | None:
        for value in self.hass.data.get(DOMAIN, {}).values():
            if isinstance(value, dict) and value.get("dev_id") == dev_id:
                return value.get("patcher")
        return None

    def _device_identity(self, hass: HomeAssistant, dev_id: str) -> dict[str, Any]:
        model = None
        firmware = None
        name = None
        try:
            from homeassistant.helpers import device_registry as dr  # noqa: PLC0415

            registry = dr.async_get(hass)
            entry = registry.async_get_device(identifiers={(DOMAIN, dev_id)})
            if entry is not None:
                model = entry.model
                name = entry.name
            serial = dev_id.rsplit("-", 1)[-1]
            for ident in (("mqtt", serial), ("mqtt", dev_id)):
                mqtt_entry = registry.async_get_device(identifiers={ident})
                if mqtt_entry is not None:
                    firmware = mqtt_entry.sw_version or firmware
                    model = model or mqtt_entry.model
                    if not firmware:
                        firmware = mqtt_entry.sw_version
        except Exception:  # noqa: BLE001 - informational only
            pass
        return {"model": model, "firmware": firmware, "name": name}

    def _active_repeats(self, dev_id: str) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        try:
            from .power_repeat import get_manager as get_power_manager, get_topic_manager  # noqa: PLC0415

            snap = get_power_manager(self.hass).snapshot(dev_id)
            if snap.get("active"):
                rows.append(
                    {
                        "kind": "power_ctrl",
                        "label": _ACTION_LABELS["power_ctrl"],
                        "value": snap.get("value"),
                        "interval": snap.get("interval"),
                        "next_in": snap.get("next_in"),
                        "last_sent": snap.get("last_sent"),
                    }
                )
            tm = get_topic_manager(self.hass)
            for kind in tm.kinds_for(dev_id):
                info = tm.snapshot(dev_id, kind)
                if not info.get("active"):
                    continue
                rows.append(
                    {
                        "kind": kind,
                        "label": _ACTION_LABELS.get(kind, {"en": kind, "zh": kind}),
                        "value": info.get("payload"),
                        "interval": info.get("interval"),
                        "next_in": info.get("next_in"),
                        "last_sent": info.get("last_sent"),
                    }
                )
        except Exception:  # noqa: BLE001 - summaries must always render
            _LOGGER.debug("Unable to read repeat jobs for %s", dev_id, exc_info=True)
        return rows

    async def async_summary(self, dev_id: str) -> dict[str, Any]:
        await self._async_load_settings()
        devlog = self.devlogs.get(dev_id)
        if devlog is None:
            devlog = await self.async_register_device(dev_id)
        await devlog.async_load()
        now = time.time()
        coordinator = self._coordinator(dev_id)
        patcher = self._patcher(dev_id)
        identity = self._device_identity(self.hass, dev_id)
        role = None
        if coordinator is not None:
            try:
                role = coordinator.role or coordinator.event_value("role")
            except Exception:  # noqa: BLE001
                role = None
        online = False
        last_message_epoch = devlog.last_rx_epoch
        if coordinator is not None:
            try:
                online = bool(coordinator.available)
                ms = int(coordinator.last_message_ms or 0)
                if ms:
                    last_message_epoch = max(last_message_epoch or 0.0, ms / 1000.0)
            except Exception:  # noqa: BLE001
                pass
        if last_message_epoch is None:
            last_message_epoch = devlog.last_rx_epoch
        last_quick_epoch = devlog.last_quick_epoch
        if last_quick_epoch is None:
            heartbeat = "unknown"
        else:
            age = now - last_quick_epoch
            heartbeat = "ok" if age <= 5 else ("slow" if age <= 30 else "lost")
        caps: set[str] = set()
        caps_epoch = caps_profile = 0
        caps_ready = False
        if patcher is not None:
            try:
                caps = set(patcher.card_capabilities)
                caps_epoch = int(patcher.capability_epoch)
                caps_profile = int(patcher.profile_epoch)
                caps_ready = bool(patcher.capability_ready)
            except Exception:  # noqa: BLE001
                pass
        features = _features(role, caps)
        oldest = devlog.oldest_epoch
        newest = devlog.newest_epoch
        controls: list[dict[str, Any]] = []
        for rec in list(devlog.controls)[::-1]:
            status = "failed" if not rec.get("ok") else ("confirmed" if rec.get("confirm") else "sent")
            controls.append(
                {
                    "ts": rec.get("ts"),
                    "epoch": rec.get("epoch"),
                    "label": rec.get("label"),
                    "topic": rec.get("topic"),
                    "payload_text": rec.get("payload_text"),
                    "status": status,
                    "source": rec.get("source") or "",
                    "repeats": int(rec.get("repeats") or 0),
                    "repeat_interval": rec.get("repeat_interval"),
                }
            )
        stats = sorted(
            (
                row
                for row in devlog.stats.values()
                if _is_device_exchange_topic(str(row.get("topic") or ""))
            ),
            key=lambda row: float(row.get("last_epoch") or 0),
            reverse=True,
        )
        internal = {
            "caps": sorted(caps),
            "caps_epoch": caps_epoch,
            "caps_profile": caps_profile,
            "caps_ready": caps_ready,
            "role": role,
            "has_meter": getattr(coordinator, "has_meter", None) if coordinator is not None else None,
            "has_pv2": getattr(coordinator, "has_pv2", None) if coordinator is not None else None,
            "has_plug": getattr(coordinator, "has_plug", None) if coordinator is not None else None,
            "last_message_ms": int((last_message_epoch or 0) * 1000),
            "last_quick_epoch": last_quick_epoch,
            "quick_received": devlog.quick_count,
            "quick_persisted": devlog.quick_sampled,
            "max_quick_gap_s": devlog.max_quick_gap,
            "sniffer_connected": bool(self._sniffer and self._sniffer.connected),
            "sniffer_error": self._sniffer.error if self._sniffer else None,
            "log_error": devlog.error,
            "dropped_segments": devlog.dropped_segments,
            "topic_stats": stats,
        }
        return {
            "dev_id": dev_id,
            "known": True,
            "device": {
                "model": identity.get("model"),
                "firmware": identity.get("firmware"),
                "role": role,
                "name": identity.get("name") or dev_id,
            },
            "status": {
                "online": online,
                "last_message_ts": _local_iso(last_message_epoch) if last_message_epoch else None,
                "last_message_age_s": round(max(0.0, now - last_message_epoch), 1)
                if last_message_epoch
                else None,
                "last_quick_ts": _local_iso(last_quick_epoch) if last_quick_epoch else None,
                "last_quick_age_s": round(max(0.0, now - last_quick_epoch), 1)
                if last_quick_epoch
                else None,
                "heartbeat": heartbeat,
            },
            "storage": {
                "used_bytes": devlog.used_bytes(),
                "quota_bytes": int(self.settings.get("quota_bytes") or DEFAULT_QUOTA_BYTES),
                "oldest_ts": _local_iso(oldest) if oldest else None,
                "newest_ts": _local_iso(newest) if newest else None,
                "oldest_epoch": oldest,
                "newest_epoch": newest,
                "segments": len(devlog.segments),
                "sample_interval_s": int(self.settings.get("sample_interval_s") or DEFAULT_SAMPLE_INTERVAL_S),
                "retention_days": int(self.settings.get("retention_days") or 0),
            },
            "features": features,
            "controls": controls,
            "repeats": self._active_repeats(dev_id),
            "internal": internal,
        }

    async def async_log(self, dev_id: str, **kwargs: Any) -> dict[str, Any]:
        if dev_id not in self.devlogs and dev_id not in self.known:
            return {"entries": [], "has_more": False, "count": 0, "used_bytes": 0}
        devlog = self.devlogs.get(dev_id) or await self.async_register_device(dev_id)
        return await devlog.async_query(**kwargs)

    async def async_export(
        self,
        dev_id: str,
        *,
        limit: int = EXPORT_LIMIT_DEFAULT,
        direction: str | None = None,
        search: str | None = None,
        before: float | None = None,
    ) -> dict[str, Any]:
        summary = await self.async_summary(dev_id)
        limit = max(1, min(int(limit), EXPORT_LIMIT_MAX))
        result = await self.async_log(
            dev_id,
            limit=limit,
            direction=direction,
            search=search,
            before=before,
        )
        return {
            "generated_at": _local_iso(),
            "dev_id": dev_id,
            "summary": summary,
            "entries": result.get("entries") or [],
            "entries_limited": bool(result.get("has_more")),
            "entries_count": len(result.get("entries") or []),
        }

    # ---------------------------------------------------------------- actions

    async def async_clear_device(self, dev_id: str) -> None:
        devlog = self.devlogs.get(dev_id) or await self.async_register_device(dev_id)
        await devlog.async_clear()

    async def async_update_settings(
        self,
        *,
        quota_bytes: int | None = None,
        sample_interval_s: int | None = None,
        retention_days: int | None = None,
    ) -> dict[str, Any]:
        await self._async_load_settings()
        if quota_bytes is not None:
            self.settings["quota_bytes"] = max(
                MIN_QUOTA_BYTES, min(MAX_QUOTA_BYTES, int(quota_bytes))
            )
        if sample_interval_s is not None:
            self.settings["sample_interval_s"] = max(
                MIN_SAMPLE_INTERVAL_S, min(MAX_SAMPLE_INTERVAL_S, int(sample_interval_s))
            )
        if retention_days is not None:
            self.settings["retention_days"] = max(0, min(365, int(retention_days)))
        await self._async_save_settings()
        if quota_bytes is not None or retention_days is not None:
            for devlog in list(self.devlogs.values()):
                try:
                    await devlog.async_enforce_quota()
                except Exception:  # noqa: BLE001
                    pass
        return dict(self.settings)

    async def async_shutdown(self) -> None:
        if self._writer_task is not None:
            self._writer_task.cancel()
            try:
                await self._writer_task
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001
                pass
            self._writer_task = None
        sniffer = self._sniffer
        self._sniffer = None
        if sniffer is not None:
            await sniffer.async_stop()


# ---------------------------------------------------------------------------
# Module-level hooks used by mqtt_util.async_publish and the integration
# ---------------------------------------------------------------------------


def get_recorder(hass: HomeAssistant) -> DiagnosticsRecorder | None:
    domain_data = hass.data.get(DOMAIN)
    if not isinstance(domain_data, dict):
        return None
    recorder = domain_data.get(DATA_KEY)
    return recorder if isinstance(recorder, DiagnosticsRecorder) else None


async def async_setup_diagnostics(hass: HomeAssistant) -> DiagnosticsRecorder:
    domain_data = hass.data.setdefault(DOMAIN, {})
    recorder = domain_data.get(DATA_KEY)
    if isinstance(recorder, DiagnosticsRecorder):
        await recorder.async_wait_ready()
        return recorder
    recorder = DiagnosticsRecorder(hass)
    # Publish the singleton before the first await so config entries set up
    # concurrently all share one recorder (and one sniffer / writer).
    domain_data[DATA_KEY] = recorder
    try:
        await recorder.async_setup()
    except Exception:
        if domain_data.get(DATA_KEY) is recorder:
            domain_data.pop(DATA_KEY, None)
        raise
    finally:
        recorder._setup_ready.set()
    return recorder


def on_publish_start(
    hass: HomeAssistant,
    topic: str,
    text: str,
    *,
    retain: bool = False,
    source: str | None = None,
) -> int | None:
    recorder = get_recorder(hass)
    if recorder is None:
        return None
    try:
        return recorder.note_publish_start(topic, text, retain=retain, source=source)
    except Exception:  # noqa: BLE001 - diagnostics never breaks a publish
        return None


def on_publish_result(hass: HomeAssistant, token: int | None, ok: bool) -> None:
    if token is None:
        return
    recorder = get_recorder(hass)
    if recorder is None:
        return
    try:
        recorder.note_publish_result(token, ok)
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Diagnostics publish hook failed", exc_info=True)


__all__ = [
    "DATA_KEY",
    "DEFAULT_QUOTA_BYTES",
    "DEFAULT_SAMPLE_INTERVAL_S",
    "DeviceLog",
    "DiagnosticsRecorder",
    "DiagSniffer",
    "async_setup_diagnostics",
    "get_recorder",
    "on_publish_result",
    "on_publish_start",
]
