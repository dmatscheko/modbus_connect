"""Polling coordinator: plans block reads, caches raw registers, decodes values."""

from __future__ import annotations

import asyncio
import logging
import math
import re
import struct
import time
from collections import deque
from collections.abc import Callable, Iterator
from datetime import time as dt_time
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, TemplateError
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.storage import Store
from homeassistant.helpers.template import Template
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from . import codec
from .client import ModbusBlockClient, ReadError, WriteError
from .const import (
    ALIVE_AFTER,
    BASIC_GROUP,
    CONF_PREFIX,
    CONF_SLAVE_ID,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    HEALTH_WINDOW_SECONDS,
    HOLE_AFTER,
    MAX_BACKOFF_SECONDS,
    OPTION_ENABLED_GROUPS,
    OPTION_MIN_SCAN_INTERVAL,
    OPTION_SHOW_ALL,
    QUARANTINE_AFTER,
    QUARANTINE_RETRY_SECONDS,
    SHOW_ALL_MIN_GROUPS,
    SILENT_READS_BEFORE_CHECK,
)
from .issues import async_clear_quarantined, async_report_quarantined
from .models import (
    TABLE_COIL,
    TYPE_STRING,
    TYPE_TIME,
    DeviceDef,
    EntityDef,
    Span,
    SwitchTarget,
    TemplateDef,
    WriteTarget,
    display_model,
    reverse_value_map,
)
from .planner import bridged_addresses, plan_blocks, spans_in_block

_LOGGER = logging.getLogger(__name__)

type ModbusConnectConfigEntry = ConfigEntry[ModbusConnectCoordinator]

# Home Assistant fires the refreshes one tick apart, give or take event-loop
# latency. An entity is due on the tick its interval lands on, so the due check
# allows this many seconds of that jitter — without it "exactly one interval
# later" is a coin flip, and a missed entity waits a whole extra tick. Below the
# 1 s granularity of intervals, so it never pulls a poll onto an earlier tick.
_DUE_SLACK = 0.5

# A read_register template that is just one key, e.g. "{{ other_key }}". Rendering
# through Jinja would stringify the source value; plain references instead copy it
# as-is, which keeps non-string values (a time readback's datetime.time) intact.
_DIRECT_LINK = re.compile(r"\s*\{\{\s*([A-Za-z_]\w*)\s*\}\}\s*\Z")


def written_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    """Where an entry keeps the last value written to each of its registers
    that are never read (``static_value``): there is no other record of what
    such a register holds, so without it every reload showed the file's
    initial value again."""
    return Store(hass, 1, f"{DOMAIN}.{entry_id}.written")


def _from_stored(defn: EntityDef, stored: Any) -> Any:
    """A stored written value as the entity shows it, or None if it no longer
    fits the entity (the device file changed, or its language did)."""
    if defn.type == TYPE_TIME:
        try:
            return dt_time.fromisoformat(stored) if isinstance(stored, str) else None
        except ValueError:
            return None
    if defn.value_map is not None:
        return stored if stored in defn.value_map.values() else None
    if defn.type == TYPE_STRING:
        return stored if isinstance(stored, str) else None
    return stored if isinstance(stored, (int, float)) else None


def render_over_values(
    template: Template,
    data: dict[str, Any] | None,
    *,
    parse_result: bool = True,
    key_fn: Callable[[str], Any] | None = None,
    on_error: Callable[[TemplateError], None] | None = None,
) -> Any:
    """Render a compiled template over the device's decoded values.

    Each entity key is injected as a plain variable, plus a ``values`` dict for
    keys that are not valid identifiers. Returns None if the template raises
    (``on_error`` is then told why).
    This is the one convention shared by the template: section, ``read_register``,
    and the device-info fields.

    ``key_fn`` is exposed as ``key(name)``: it returns the raw register value
    behind a mapped entity's current option (its ``map:`` key), so a template can
    compare against the stable number instead of the translated label — e.g.
    ``key('operation_status') == 4`` rather than ``operation_status == 'Warmwasser'``.
    """
    values = data or {}
    variables: dict[str, Any] = {**values, "values": values}
    if key_fn is not None:
        variables["key"] = key_fn
    try:
        return template.async_render(variables=variables, parse_result=parse_result)
    except TemplateError as err:
        if on_error is not None:
            on_error(err)
        return None


def resolve_scan_intervals(
    device: DeviceDef, user_min: int = 0
) -> tuple[dict[str, int], int]:
    """Each polling entity's effective poll interval, and the floor applied.

    Cadence resolves per entity: its own ``scan_interval``, else the device's
    ``scan_interval``, else 30 s. The floor is ``max(user_min, device.min_scan_interval
    or the config's lowest cadence)`` — an unset ``min_scan_interval`` imposes no floor
    (it equals the fastest cadence, so nothing is clamped); only ``min_scan_interval``
    or the config-entry option can raise it. Every interval is ``max(floor, cadence)``.
    """
    device_scan = device.scan_interval or DEFAULT_SCAN_INTERVAL
    cadences = {e.key: e.scan_interval or device_scan for e in device.entities if e.polls}
    floor = max(user_min, device.min_scan_interval or min([device_scan, *cadences.values()]))
    return {key: max(floor, cadence) for key, cadence in cadences.items()}, floor


def resolve_enabled_groups(
    device: DeviceDef, options: dict[str, Any] | None
) -> frozenset[str]:
    """Which named entity groups are active for this entry.

    The config-entry option wins when set; otherwise the device file's
    ``default_groups``, and a file that declares none starts with every group
    enabled. The selection is filtered to the file's declared groups, so stale
    names from a previously configured device file drop out. The ``basic``
    group is special: it is always enabled (and gets no toggle switch), so a
    device's baseline entities cannot be hidden.
    """
    chosen = (options or {}).get(OPTION_ENABLED_GROUPS)
    if chosen is None:
        chosen = device.default_groups or device.group_names
    names = set(device.group_names)
    return frozenset(g for g in chosen if g in names) | {BASIC_GROUP}


def wants_show_all_switch(device: DeviceDef) -> bool:
    """Whether the "Enable all entities" switch adds anything for this file.

    It does when entities are tagged into no group — only the bypass can reveal
    them — or when there are at least SHOW_ALL_MIN_GROUPS toggleable groups, so
    enabling everything one switch at a time would be a chore. A file with a
    couple of groups and no untagged entity gets no switch: its group switches
    already reach every entity.
    """
    if not device.group_names:
        return False
    untagged = any(not e.groups for e in device.entities if not e.internal) or any(
        not t.groups for t in device.templates
    )
    toggles = sum(1 for g in device.group_names if g != BASIC_GROUP)
    return untagged or toggles >= SHOW_ALL_MIN_GROUPS


def resolve_show_all(device: DeviceDef, options: dict[str, Any] | None) -> bool:
    """Whether group handling is bypassed so every entity shows.

    Permanently on for a device file that uses no groups — there is nothing to
    toggle, so no switch exists either. Permanently off for a file that gets no
    show-all switch (see wants_show_all_switch): its group switches alone decide,
    and a stale option from an earlier file is ignored. Otherwise the show-all
    option wins when set (the "Enable all entities" switch). With nothing chosen
    anywhere, a file that declares no ``default_groups`` starts with everything
    visible.
    """
    if not device.group_names:
        return True
    if not wants_show_all_switch(device):
        return False
    options = options or {}
    flag = options.get(OPTION_SHOW_ALL)
    if flag is not None:
        return bool(flag)
    return OPTION_ENABLED_GROUPS not in options and not device.default_groups


def is_group_visible(groups: tuple[str, ...], enabled: frozenset[str]) -> bool:
    """Whether an item tagged ``groups`` is shown under the ``enabled`` groups.

    Any overlap with the item's own groups suffices. An untagged item is in no
    group at all, so in a grouped device file it only appears through the
    show-all bypass (see resolve_show_all); in a file without groups the bypass
    is permanently on and everything shows.
    """
    return bool(enabled.intersection(groups))


def _key_pattern(keys: set[str]) -> re.Pattern[str]:
    """Matches any of ``keys`` as a whole word in a Jinja source (longest first)."""
    return re.compile(
        r"\b(" + "|".join(re.escape(k) for k in sorted(keys, key=len, reverse=True)) + r")\b"
    )


def _sources_first(linked: list[EntityDef], named: dict[str, set[str]]) -> list[EntityDef]:
    """read_register entities in the order to render them: each after the ones
    its own template names (a circle keeps the order of the file)."""
    by_key = {e.key: e for e in linked}
    ordered: dict[str, EntityDef] = {}
    visited: set[str] = set()

    def visit(defn: EntityDef) -> None:
        if defn.key in visited:
            return
        visited.add(defn.key)
        for key in by_key:
            if key in named[defn.key]:
                visit(by_key[key])
        ordered[defn.key] = defn

    for defn in linked:
        visit(defn)
    return list(ordered.values())


def referenced_read_keys(
    device: DeviceDef,
    visible_entities: list[EntityDef],
    visible_templates: list[TemplateDef],
) -> set[str]:
    """Keys whose registers must stay polled to serve the visible items.

    A shown template or ``read_register`` entity reads other keys through Jinja —
    and those source entities may themselves be hidden (e.g. a basic ``grid_import``
    template reading a hidden ``measured_power`` sensor). Write-time templates read
    too: a button's ``write_value`` and an action's ``by:`` selector render over the
    current values. This returns the transitive closure of all such references,
    seeded from the visible items and from the device-info templates (which always
    render), so nothing a shown value depends on gets pruned from the read plan.
    """
    sources: dict[str, list[str]] = {}
    for e in device.entities:
        if e.read_register is not None:
            sources.setdefault(e.key, []).append(e.read_register)
        if isinstance(e.write_value, str):
            sources.setdefault(e.key, []).append(e.write_value)
        elif isinstance(e.write_value, tuple):
            sources.setdefault(e.key, []).extend(
                item for item in e.write_value if isinstance(item, str)
            )
    for t in device.templates:
        strings = [v for v in t.config.values() if isinstance(v, str)]
        for v in t.config.values():
            if isinstance(v, SwitchTarget):
                strings.append(v.selector)
                strings += [case.template for case in v.cases.values() if case.template]
            elif isinstance(v, WriteTarget) and v.template:
                strings.append(v.template)
        if strings:
            sources.setdefault(t.key, []).extend(strings)

    all_keys = {e.key for e in device.entities} | {t.key for t in device.templates}
    if not all_keys:
        return set()
    pattern = _key_pattern(all_keys)

    referenced: set[str] = set()
    stack: list[str] = []

    def visit(texts: list[str]) -> None:
        for text in texts:
            for key in pattern.findall(text):
                if key not in referenced:
                    referenced.add(key)
                    stack.append(key)

    for info in (device.sw_version, device.hw_version, device.serial_number):
        if info:
            visit([info])
    for key in (
        *(e.key for e in visible_entities),
        *(t.key for t in visible_templates),
    ):
        visit(sources.get(key, []))
    while stack:
        visit(sources.get(stack.pop(), []))
    return referenced


class ModbusConnectCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """One coordinator per configured device (gateway + Modbus device id).

    Each refresh collects the address spans of all entities that are due,
    merges them into as few Modbus reads as possible, stores the raw words in
    a sparse cache and decodes every due entity from it. ``data`` maps entity
    key -> decoded value (``None`` = unreadable, entity unavailable).
    """

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ModbusConnectConfigEntry,
        client: ModbusBlockClient,
        device: DeviceDef,
    ) -> None:
        self.client = client
        self.device_def = device
        self.device_id: int = entry.data[CONF_SLAVE_ID]
        self.entry = entry
        self.entry_id = entry.entry_id

        # Group visibility. Only entities/templates in an enabled group are created,
        # and only the registers those (and their data dependencies) need are polled.
        # The show-all bypass ignores the group selection entirely (and is
        # permanently on for files without groups). See resolve_enabled_groups /
        # resolve_show_all / referenced_read_keys.
        self.enabled_groups = resolve_enabled_groups(device, dict(entry.options))
        self.show_all = resolve_show_all(device, dict(entry.options))
        self.show_all_switch = wants_show_all_switch(device)
        self.all_groups = device.group_names
        # Internal entities never become HA entities; they are read only when a
        # visible item depends on them (via the closure below), so a readback for a
        # now-hidden setting is not polled. Non-internal entities show per their group.
        self.visible_entities = tuple(
            e
            for e in device.entities
            if not e.internal
            and (self.show_all or is_group_visible(e.groups, self.enabled_groups))
        )
        self.visible_templates = tuple(
            t
            for t in device.templates
            if self.show_all or is_group_visible(t.groups, self.enabled_groups)
        )
        needed = {e.key for e in self.visible_entities} | referenced_read_keys(
            device, list(self.visible_entities), list(self.visible_templates)
        )

        # Buttons never read; read_register entities read via another entity's value
        # (rendered below), not from their own (write) register; static_value entities
        # are write-only command registers. optimistic_default entities do read (with
        # a fallback), so they stay in _readers. Each is kept only when a visible item
        # (or a data dependency of one) needs its key.
        self._readers = [e for e in device.entities if e.polls and e.key in needed]
        self._linked = [
            e for e in device.entities if e.read_register is not None and e.key in needed
        ]
        self._static = [
            e for e in device.entities if e.static_value is not None and e.key in needed
        ]
        # What was last written to them (and to the ones hidden now, which show
        # it again when their group is back): kept across reloads and restarts.
        self._written: dict[str, Any] = {}
        self._written_changed = False
        self._written_store = written_store(hass, entry.entry_id) if self._static else None
        # Per read_register entity: the polled keys its template reads, and whether
        # it reads nothing else (then its value can only change when one of those
        # is re-read — see _async_update_data and missing).
        self._link_sources: dict[str, tuple[frozenset[str], bool]] = {}
        if self._linked:
            polled = {e.key for e in self._readers}
            pattern = _key_pattern({e.key for e in device.entities})
            named: dict[str, set[str]] = {}
            for e in self._linked:
                refs = named[e.key] = set(pattern.findall(e.read_register or ""))
                self._link_sources[e.key] = (frozenset(refs & polled), refs <= polled)
            self._linked = _sources_first(self._linked, named)
        # Compiled Jinja per source string (see render): every template the
        # device file holds compiles once, whichever entity renders it.
        self._templates: dict[str, Template] = {}
        # Per value template of an action: the polled keys it names.
        self._fresh_keys: dict[str, tuple[list[str], list[str]]] = {}
        # Templates whose failure was logged (once each), and per template the
        # entity keys it names.
        self._failed_templates: set[str] = set()
        self._template_keys: dict[str, list[str]] = {}
        # Per-refresh hooks (see async_add_refresh_callback). Separate from the
        # coordinator listeners, which always_update=False skips on unchanged data.
        self._refresh_callbacks: list[Callable[[dict[str, Any]], None]] = []
        self.entity_defs = {e.key: e for e in device.entities}
        # value label -> raw map key, per mapped entity, for the template key()
        # helper. Built once (maps never change at runtime); a translated map
        # reverses just the same, so key() stays language-independent.
        self._value_reverse: dict[str, dict[str, int]] = {
            e.key: reverse_value_map(e.value_map)
            for e in device.entities
            if e.value_map is not None
        }
        user_min: int = entry.options.get(OPTION_MIN_SCAN_INTERVAL) or 0
        interval_for, floor = resolve_scan_intervals(device, user_min)
        self._interval_for = {e.key: interval_for[e.key] for e in self._readers}
        self._tick: int = min(self._interval_for.values(), default=floor)
        # Every poll runs on the shared tick (the fastest interval), batching all
        # due registers into as few reads as possible. An interval that is no
        # multiple of it therefore polls at the next multiple: 45 s next to a
        # 30 s entity polls every 60 s. Reported, not "fixed" by extra wake-ups.
        self.rounded_intervals: dict[str, tuple[int, int]] = {
            key: (interval, math.ceil(interval / self._tick) * self._tick)
            for key, interval in self._interval_for.items()
            if interval % self._tick
        }
        self._next_due: dict[str, float] = dict.fromkeys(self._interval_for, 0.0)
        # read_register entities written since the current refresh began, and the
        # polled keys to read again for them (see _write, _async_update_data).
        self._cycle_written: set[str] = set()
        self._cycle_reread: set[str] = set()
        # Device-declared dead registers seed the same set the planner grows from
        # failed reads, so no read is ever bridged across them.
        self.holes: set[tuple[str, int]] = set(device.bad_addresses)
        # Consecutive misses per set of bridged filler addresses (see _learn_holes).
        self._bridge_strikes: dict[frozenset[tuple[str, int]], int] = {}
        self._cache: dict[tuple[str, int], int | bool] = {}
        # Keys whose last read failed and that already got their one quick retry;
        # see _async_update_data.
        self._retried: set[str] = set()
        self._full_plan_cache: tuple[tuple[int, frozenset[str]], int] | None = None
        self.consecutive_failures = 0
        # Read efficiency (diagnostic): block merging lets one Modbus read cover many
        # entities, so these are typically far below read_entity_count.
        self.last_read_count = 0    # block reads issued in the last refresh
        self.last_polled_count = 0  # entities that refresh actually covered
        # Read health (diagnostic): unrecovered polling failures — failed read
        # transactions and failed connection attempts. The deque feeds the
        # "failed in the last 5 minutes" indicator, the total its counter, and
        # the per-key counts (in diagnostics) point at the entity whose register
        # the device refuses to serve.
        self.failed_read_total = 0
        self._failure_times: deque[float] = deque()
        self.failed_reads_by_key: dict[str, int] = {}
        # Registers the device keeps refusing (while answering everything else)
        # are quarantined out of the read plan and re-probed on a slow cadence:
        # entity key → monotonic time of the next probe. Runtime state — a
        # reload clears it, like the learned holes above.
        self.quarantined: dict[str, float] = {}
        self._fail_streak: dict[str, int] = {}
        self._cycle_illegal: set[str] = set()
        # The outage check of one refresh (see _read): reads in a row without
        # an answer, whether anything answered, whether the check was made and
        # found the device silent, and the reads that were then not sent.
        self._silent: list[Span] = []
        self._cycle_answered = False
        self._cycle_checked = False
        self._cycle_dead = False
        self._skipped: set[Span] = set()
        self._cycle_read_offset = 0
        # Keys the device answered on ALIVE_AFTER consecutive polls. Quarantine
        # exists to park registers a device file gets wrong; a register that has
        # already been served is not one of those, so an alive key is never
        # quarantined: a power-cycled device — timing out, then refusing reads
        # while it boots — is polled again as soon as it answers. Runtime state
        # like the quarantine (a reload starts over).
        self.alive: set[str] = set()
        self._alive_streak: dict[str, int] = {}

        # The prefix drives entity ids; the name is the device/entry title.
        # Old entries stored their device name in CONF_PREFIX.
        self.entity_id_prefix: str = entry.data.get(CONF_PREFIX) or ""
        name = (
            entry.data.get(CONF_NAME)
            or self.entity_id_prefix
            or f"{device.manufacturer} {device.model}"
        )
        # HA's device-info card has no free-form rows, so fold the connection
        # (gateway or serial port, and Modbus id) into model_id — it renders
        # right after the model as "<model> (<target · ID N>)".
        connection = f"{client.target} · ID {self.device_id}"
        self.device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=name,
            manufacturer=device.manufacturer,
            model=display_model(device.model, device.untested, hass.config.language),
            model_id=connection,
        )
        # Meta entities (group toggles, read diagnostics) live on their own
        # service device so the real device shows only the device's entities.
        # Its "Connected via" link to the main device is made by registry id in
        # async_setup_entry — DeviceInfo's identifier-based ``via_device`` is
        # deprecated since HA 2026.9 (removed from the TypedDict).
        self.meta_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry.entry_id}_meta")},
            name=f"{name} Configuration",
            manufacturer=device.manufacturer,
            entry_type=DeviceEntryType.SERVICE,
        )

        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {name}",
            update_interval=timedelta(seconds=self._tick),
            # Skip listener/state updates on cycles where no value changed.
            always_update=False,
        )
        if self.rounded_intervals:
            _LOGGER.warning(
                "%s: all polls run on a %d s tick (the fastest interval), so %s "
                "poll later than configured. Use multiples of %d s in the device "
                "file's scan_interval values to poll them exactly",
                self.name,
                self._tick,
                ", ".join(
                    f"{key} ({configured} s -> every {effective} s)"
                    for key, (configured, effective) in sorted(self.rounded_intervals.items())
                ),
                self._tick,
            )

    @property
    def read_entity_count(self) -> int:
        """Total entities that poll — the denominator for ``last_read_count``."""
        return len(self._readers)

    def _record_read_failure(
        self, span: Span | None = None, *, illegal: bool = False, probe: bool = False
    ) -> None:
        """Count one unrecovered failed read.

        With a ``span``, the failure covered entity registers (not just bridged
        filler), so it is also attributed to the entities in that range — the
        pointer needed to find a register the device genuinely does not serve.
        ``illegal`` (the device explicitly refused the address) fast-tracks
        those entities into quarantine. ``probe`` failures — scheduled re-probes
        of already quarantined registers — stay out of the 5-minute health
        window, so a known-bad register does not keep the problem indicator lit.
        """
        if span in self._skipped:
            return  # not sent: the device was found offline earlier in this refresh
        self.failed_read_total += 1
        # Trim on write, not only on read: the window must stay bounded even
        # when nothing polls the health indicator (its entity can be disabled).
        self._trim_failure_window()
        if not probe:
            self._failure_times.append(time.monotonic())
        if span is None:
            return
        keys = sorted(
            e.key
            for e in self._readers
            if e.table == span.table
            and e.span.start < span.end
            and e.span.end > span.start
        )
        for key in keys:
            self.failed_reads_by_key[key] = self.failed_reads_by_key.get(key, 0) + 1
        if illegal:
            self._cycle_illegal.update(keys)
        if keys:
            _LOGGER.debug(
                "Unrecovered read failure %s; affected entities: %s",
                span,
                ", ".join(keys),
            )

    def _track_failure_streak(self, defn: EntityDef, now: float) -> None:
        """Count an entity's consecutive unread cycles; quarantine when hopeless.

        Only reached while the device answers — a cycle where nothing does
        raises before decoding, so an unreachable device or gateway never
        quarantines anything. An explicit illegal-address answer skips the streak: the
        device itself said the register does not exist.
        """
        key = defn.key
        if key in self.alive:
            # The device has served this register before: an outage or a
            # rebooting device, not a wrong address — keep polling it.
            _LOGGER.debug("%s: known-alive %s unread; not quarantining", self.name, key)
            return
        self._alive_streak.pop(key, None)  # alive takes consecutive answers
        streak = self._fail_streak[key] = self._fail_streak.get(key, 0) + 1
        if streak < QUARANTINE_AFTER and key not in self._cycle_illegal:
            return
        reason = (
            "is an illegal address for the device"
            if key in self._cycle_illegal
            else f"failed {streak} consecutive polls"
        )
        self._fail_streak.pop(key, None)
        self.quarantined[key] = now + QUARANTINE_RETRY_SECONDS
        async_report_quarantined(
            self.hass,
            self.entry_id,
            str(self.device_info.name),
            self.device_def.filename,
            defn,
        )
        _LOGGER.warning(
            "%s: %s (%s) %s while the device answers other reads; pausing "
            "it and re-probing every %d s. If it never recovers, fix or remove "
            "the entity in the device file",
            self.name,
            key,
            defn.span,
            reason,
            QUARANTINE_RETRY_SECONDS,
        )

    def _track_alive(self, key: str) -> None:
        """Count an entity's consecutive answered polls; mark it alive at ALIVE_AFTER."""
        if key in self.alive:
            return
        streak = self._alive_streak[key] = self._alive_streak.get(key, 0) + 1
        if streak >= ALIVE_AFTER:
            self.alive.add(key)
            del self._alive_streak[key]

    def _trim_failure_window(self) -> None:
        """Drop failure timestamps older than the health window from the deque."""
        cutoff = time.monotonic() - HEALTH_WINDOW_SECONDS
        while self._failure_times and self._failure_times[0] < cutoff:
            self._failure_times.popleft()

    @property
    def read_failures_in_window(self) -> int:
        """Unrecovered read failures within the last HEALTH_WINDOW_SECONDS."""
        self._trim_failure_window()
        return len(self._failure_times)

    @property
    def quarantine_status(self) -> dict[str, int]:
        """Quarantined entity keys → seconds until their next re-probe."""
        now = time.monotonic()
        return {k: max(0, round(t - now)) for k, t in sorted(self.quarantined.items())}

    @property
    def not_yet_alive(self) -> list[str]:
        """Polled entity keys the device has not answered on ALIVE_AFTER consecutive
        polls yet — the only ones a run of failures can still quarantine."""
        return sorted(e.key for e in self._readers if e.key not in self.alive)

    def monotonic_time(self) -> float:
        """The clock the integrating template sensors measure refresh intervals
        with — a seam so a sensor shares the coordinator's clock. The coordinator's
        own scheduling/health code calls ``time.monotonic()`` directly; tests patch
        the whole ``coordinator.time`` module, so both resolve to one clock."""
        return time.monotonic()

    def entities_for(self, platform: str) -> Iterator[EntityDef]:
        """Visible register-backed entities of one platform (the per-platform
        ``async_setup_entry`` filter, in one place)."""
        return (e for e in self.visible_entities if e.platform == platform)

    def templates_for(self, platform: str) -> Iterator[TemplateDef]:
        """Visible template entities of one platform."""
        return (t for t in self.visible_templates if t.platform == platform)

    @property
    def mirrored_entities(self) -> Iterator[EntityDef]:
        """Visible writable entities that also get a read-only sensor twin
        (``duplicate_as_sensor``)."""
        return (
            e for e in self.visible_entities if e.duplicate_as_sensor and e.platform != "sensor"
        )

    @property
    def group_switch_names(self) -> tuple[str, ...]:
        """The named groups that get a toggle switch (the always-on ``basic``
        gets none). The show-all switch is separate — see wants_show_all_switch
        for when a file gets one."""
        return tuple(g for g in self.all_groups if g != BASIC_GROUP)

    @property
    def provided_entities(self) -> set[tuple[str, str]]:
        """(platform, unique id) of every entity the current configuration provides.

        The registry-cleanup button keeps exactly these; any other registry
        entry of this config entry is a leftover — a group-hidden entity, or a
        stale key or platform from an earlier device file — and may be removed.
        Must cover every entity any platform module creates.
        """
        provided = {(e.platform, e.key) for e in self.visible_entities}
        provided.update(("sensor", f"{e.key}_sensor") for e in self.mirrored_entities)
        provided.update((t.platform, t.key) for t in self.visible_templates)
        provided.update(("switch", f"group_{group}") for group in self.group_switch_names)
        if self.show_all_switch:
            provided.add(("switch", "show_all_entities"))
        provided.add(("sensor", "reads_per_refresh"))
        provided.add(("button", "remove_hidden_entities"))
        provided.add(("binary_sensor", "read_failures"))
        provided.add(("sensor", "failed_reads"))
        return {(platform, f"{self.entry_id}_{suffix}") for platform, suffix in provided}

    def _plan(self, spans: set[Span]) -> list[Span]:
        """Plan read blocks with this device's read limits and current holes.

        The two full-refresh planners; the unbridged per-span fallback in
        ``_read_with_fallback`` deliberately calls ``plan_blocks`` with only
        ``max_read`` (no gap bridging), so it is not routed through here.

        A quarantined entity's registers count as holes for as long as it is
        quarantined: the device refuses them, so a block bridged across them
        between two healthy neighbours would fail on every single cycle.
        """
        holes = self.holes
        if self.quarantined:
            holes = holes | {
                (defn.table, address)
                for defn in map(self.entity_defs.__getitem__, self.quarantined)
                for address in range(defn.span.start, defn.span.end)
            }
        return plan_blocks(
            spans,
            max_read=self.device_def.max_read,
            max_gap=self.device_def.max_gap,
            holes=holes,
            boundaries=self.device_def.boundaries,
        )

    @property
    def full_refresh_read_count(self) -> int:
        """Modbus block reads a complete refresh issues — every reader due at once
        (quarantined ones excepted: a refresh does not read those).

        Block merging keeps this well below :attr:`read_entity_count`. Unlike
        ``last_read_count`` (which dips on cycles where only the fast entities are
        due), it is stable — it shifts only when the read plan does: a config
        reload, a rejected bridge address teaching the planner a new hole, or a
        register entering or leaving quarantine. That
        stability is what keeps the diagnostic sensor cheap for the recorder.
        """
        if not self._readers:
            return 0
        # The plan only shifts when a hole is learned or a quarantine changes;
        # cache on both so the sensor's state reads don't re-plan every cycle.
        plan_key = (len(self.holes), frozenset(self.quarantined))
        if self._full_plan_cache is None or self._full_plan_cache[0] != plan_key:
            blocks = self._plan(
                {e.span for e in self._readers if e.key not in self.quarantined}
            )
            self._full_plan_cache = (plan_key, len(blocks))
        return self._full_plan_cache[1]

    # --- device info ----------------------------------------------------------

    def apply_device_info(self) -> None:
        """Fold firmware/hardware/serial into the device info.

        The ``device:`` block may template these from register values (usually
        ``internal`` ones). Rendered once from the first read, before entities —
        and thus the device registry entry — are created.
        """
        if (v := self._render_info(self.device_def.sw_version)) is not None:
            self.device_info.sw_version = v
        if (v := self._render_info(self.device_def.hw_version)) is not None:
            self.device_info.hw_version = v
        if (v := self._render_info(self.device_def.serial_number)) is not None:
            self.device_info.serial_number = v

    def render(
        self, source: str, data: dict[str, Any] | None = None, *, parse_result: bool = True
    ) -> Any:
        """Render a Jinja source over ``data`` (default: the current values).

        The one entry point for every template a device file holds — template:
        entities, ``read_register``, button ``write_value``, action selectors,
        and the device-info fields — so each source compiles once and all of
        them see the same variables (see render_over_values).
        """
        template = self._templates.get(source)
        if template is None:
            template = self._templates[source] = Template(source, self.hass)
        if data is None:
            data = self.data
        return render_over_values(
            template,
            data,
            parse_result=parse_result,
            key_fn=self._key_lookup(data),
            on_error=lambda err: self._template_failed(source, data, err),
        )

    def _template_failed(
        self, source: str, data: dict[str, Any] | None, err: TemplateError
    ) -> None:
        """Log a template that raised: once, and only when every value it names
        is there. Before the first read, and while a register is unread, a
        template that calculates with it fails as a matter of course."""
        if source in self._failed_templates:
            return
        names = self._template_keys.get(source)
        if names is None:
            keys = set(self.entity_defs)
            names = self._template_keys[source] = (
                sorted(set(_key_pattern(keys).findall(source))) if keys else []
            )
        values = data or {}
        if any(values.get(name) is None for name in names):
            _LOGGER.debug("%s: template %r failed on a missing value: %s", self.name, source, err)
            return
        self._failed_templates.add(source)
        _LOGGER.warning(
            "%s: the template %r of device file %s failed: %s. Its result counts as "
            "unknown. This is logged once",
            self.name,
            source,
            self.device_def.filename,
            err,
        )

    async def _read_fresh(self, source: str) -> tuple[dict[str, Any], set[str]]:
        """Read again the registers an action's ``value`` template names (the
        client lock is held and connected).

        What is written is computed from other registers (a scale the device
        keeps in a register), and a value from the last poll may be stale. A
        ``read_register`` entity the template names has no register of its own
        to read: the polled registers it is computed from are read, and it is
        computed anew.

        Returns the values to render over and the keys that were read (see
        _published). A register that cannot be read counts as missing in the
        first, so a template that checks its inputs writes nothing, and is left
        out of the second: the entities keep what the last poll brought.
        """
        names = self._fresh_keys.get(source)
        if names is None:
            named = set(_key_pattern(set(self.entity_defs)).findall(source))
            links = sorted(key for key in named if key in self._link_sources)
            polled = {key for key in named if self.entity_defs[key].polls}
            for key in links:
                polled |= self._link_sources[key][0]
            names = self._fresh_keys[source] = (sorted(polled), links)
        values: dict[str, Any] = {}
        read: set[str] = set()
        for name in names[0]:
            defn = self.entity_defs[name]
            try:
                self._store(defn.span, await self.client.read_block(self.device_id, defn.span))
            except ReadError as err:
                _LOGGER.debug("%s: pre-write read of %s failed: %s", self.name, name, err)
                values[name] = None
            else:
                read.add(name)
                # Not the optimistic default: what is written must come from
                # what the device holds, not from a guess.
                values[name] = self._decode(defn)
        data = {**(self.data or {}), **values}
        for name in names[1]:
            values[name] = self._render_link(self.entity_defs[name], data)
        return values, read

    def _published(self, read: set[str]) -> dict[str, Any]:
        """The current data with what was just read for a write, as a poll of
        those registers would show it: with the optimistic default, through the
        max_change and never_resets filters, and with the read_register
        entities that take their value from them."""
        data = dict(self.data) if self.data else {}
        for key in read:
            defn = self.entity_defs[key]
            data[key] = self._postprocess(defn, data.get(key), self._decoded_or_default(defn))
        for defn in self._linked:
            if not self._link_sources[defn.key][0].isdisjoint(read):
                data[defn.key] = self._render_link(defn, data)
        return data

    def _render_info(self, source: str | None) -> str | None:
        """Render one device-info template; None if absent, failing, or still
        referencing an unread (None) register."""
        if source is None:
            return None
        value = self.render(source, parse_result=False)
        if value is None:
            return None
        value = str(value).strip()
        return value if value and "None" not in value else None

    # --- reading -------------------------------------------------------------

    def _seeded_data(self) -> dict[str, Any]:
        """A mutable copy of the current data, with write-only statics seeded
        so they are available before the first write."""
        data: dict[str, Any] = dict(self.data) if self.data else {}
        for defn in self._static:
            data.setdefault(defn.key, self._written.get(defn.key, defn.static_value))
        return data

    async def async_restore_written(self) -> None:
        """Bring back what was last written to the never-read registers; call
        before the first refresh."""
        if self._written_store is None:
            return
        stored = await self._written_store.async_load() or {}
        for defn in self.device_def.entities:
            if defn.static_value is None:
                continue
            value = _from_stored(defn, stored.get(defn.key))
            if value is not None:
                self._written[defn.key] = value

    def _remember_written(self, defn: EntityDef, value: Any) -> None:
        if self._written_store is None or defn.static_value is None or value is None:
            return
        self._written[defn.key] = value
        self._written_changed = True
        self._written_store.async_delay_save(self._written_record, 1)

    def _written_record(self) -> dict[str, Any]:
        return {
            key: val.isoformat() if isinstance(val, dt_time) else val
            for key, val in self._written.items()
        }

    async def async_save_written(self) -> None:
        """Save now instead of in a moment, and wait for a save under way: what
        loads the entry next reads the record at once. Call on unload."""
        if self._written_store is not None and self._written_changed:
            await self._written_store.async_save(self._written_record())

    def async_add_refresh_callback(
        self, refresh_callback: Callable[[dict[str, Any]], None]
    ) -> Callable[[], None]:
        """Register a hook called with the fresh data after every successful
        refresh — including one where no value changed, which (because of
        ``always_update=False``) never reaches the coordinator listeners. The
        integrating sensors sample time from it: a constant 50 W accumulates
        energy all the same. Returns the unsubscriber."""
        self._refresh_callbacks.append(refresh_callback)

        def _unsubscribe() -> None:
            self._refresh_callbacks.remove(refresh_callback)

        return _unsubscribe

    def _notify_refresh(self, data: dict[str, Any]) -> None:
        for refresh_callback in list(self._refresh_callbacks):
            refresh_callback(data)

    async def _async_update_data(self) -> dict[str, Any]:
        now = time.monotonic()
        self._cycle_illegal.clear()
        self._cycle_read_offset = 0
        self._silent.clear()
        self._cycle_answered = self._cycle_checked = self._cycle_dead = False
        self._skipped.clear()
        self._cycle_written.clear()
        self._cycle_reread.clear()
        self.always_update = False  # see _write
        due = [
            e
            for e in self._readers
            if e.key not in self.quarantined and self._next_due[e.key] <= now + _DUE_SLACK
        ]
        probes = sorted(k for k, t in self.quarantined.items() if t <= now)
        if not due and not probes:
            data = self._seeded_data()
            self._notify_refresh(data)
            return data

        spans = {e.span for e in due}
        blocks = self._plan(spans)
        async with self.client.lock:
            if not await self.client.ensure_connected():
                self._record_read_failure()
                self._register_failure()
                raise UpdateFailed(
                    f"cannot connect to {self.client.target}",
                    translation_domain=DOMAIN,
                    translation_key="cannot_connect",
                    translation_placeholders={"target": self.client.target},
                )
        ok_blocks = 0
        reads = 0
        # The lock is taken per block, not around the whole refresh, so a user
        # write never waits behind a long (or timing-out) poll cycle.
        for block in blocks:
            async with self.client.lock:
                yielded, n = await self._read_with_fallback(block, spans)
            ok_blocks += yielded
            reads += n
        # Quarantined registers re-probe standalone on their own slow cadence,
        # never inside the healthy blocks; a recovered entity rejoins ``due``
        # and decodes below like any other.
        for key in probes:
            if self._cycle_dead:
                break  # they stay due
            if await self._probe_quarantined(key, now):
                ok_blocks += 1
                due.append(self.entity_defs[key])
            reads += 1
        # Nothing answered, but only registers that never did were asked: one
        # read of a register the device has served tells a wrong address in
        # the device file from an outage. Without it every cycle in which only
        # such a register is due would take the whole device down.
        if (
            blocks
            and not ok_blocks
            and not self._cycle_dead
            and (witness := self._witness(due)) is not None
        ):
            reads += 1
            if await self._answers(witness):
                ok_blocks = 1
        self.last_read_count = reads + self._cycle_read_offset
        self.last_polled_count = len(due)

        # Failing probes alone are no outage: with no regular block due, the
        # cycle leaves the device's health untouched.
        if blocks and not ok_blocks:
            self._register_failure()
            raise UpdateFailed(
                f"device {self.device_id} did not answer any read",
                translation_domain=DOMAIN,
                translation_key="device_no_answer",
                translation_placeholders={"device_id": str(self.device_id)},
            )
        if ok_blocks:
            self._register_success()

        # Copied only now: a write can interleave between the block reads above
        # and push its confirmed value into self.data — a copy taken at refresh
        # start would revert that value for every entity not due this cycle.
        data = self._seeded_data()
        for defn in due:
            value = self._decode(defn)
            unread = value is None and self.missing(defn)
            if unread:
                self._track_failure_streak(defn, now)  # may quarantine the key
            else:
                self._fail_streak.pop(defn.key, None)
                self._track_alive(defn.key)
            if value is None and defn.optimistic_default is not None:
                value = defn.optimistic_default  # keep the control usable
            data[defn.key] = self._postprocess(defn, data.get(defn.key), value)
            # An entity whose block read failed gets one quick retry on the next
            # tick instead of waiting out its whole interval (which can be long);
            # if the retry fails too, it falls back to the normal cadence. A
            # just-quarantined key gets neither: the slow probe owns it now.
            if defn.key in self.quarantined:
                self._retried.discard(defn.key)
            elif unread and defn.key not in self._retried:
                self._retried.add(defn.key)
            else:
                self._retried.discard(defn.key)
                if defn.key not in self._cycle_reread:  # else it stays due
                    self._next_due[defn.key] = now + self._interval_for[defn.key]
        # read_register entities take their value from other (just-decoded) values.
        # Only from sources read this cycle, though: between their polls the
        # value cannot change — except by a write, whose echoed value must stand
        # until the device's own read-back replaces it (re-rendering from the
        # not-yet-re-read source would flip the entity back to the old value).
        # A source read before a write of this very refresh is not that read-back.
        due_keys = {e.key for e in due}
        for defn in self._linked:
            if defn.key in self._cycle_written:
                continue
            sources, only_polled = self._link_sources[defn.key]
            if (
                not only_polled
                or not sources
                or defn.key not in data
                or not sources.isdisjoint(due_keys)
            ):
                data[defn.key] = self._render_link(defn, data)
        self._notify_refresh(data)
        return data

    def missing(self, defn: EntityDef) -> bool:
        """Whether any of the entity's addresses is absent from the raw cache
        (i.e. its last block read failed, as opposed to a decode error).

        Public: entity availability uses this to tell a real outage apart
        from an answered read whose value merely fails to decode or map.

        A read_register entity never polls its own (write) register; it is
        unread when one of the polled entities it reads from is."""
        if defn.read_register is not None:
            sources, _ = self._link_sources.get(defn.key, (frozenset(), True))
            return any(self.missing(self.entity_defs[key]) for key in sources)
        return any(
            (defn.table, a) not in self._cache
            for a in range(defn.span.start, defn.span.end)
        )

    def _key_lookup(self, data: dict[str, Any] | None) -> Callable[[str], Any]:
        """Build the template ``key(name)`` helper bound to ``data``.

        ``key('mode')`` returns the raw register value behind a mapped entity's
        current option (its ``map:`` key) — a stable number that does not move
        when the option label is translated. A non-mapped (or unknown) entity
        yields its plain value, so ``key(x)`` is always safe to write.
        """
        reverse = self._value_reverse
        values = data or {}

        def key(name: str) -> Any:
            entry = reverse.get(name)
            value = values.get(name)
            if entry is None or value is None:
                return value
            return entry.get(value)  # label -> raw register value

        return key

    def _render_link(self, defn: EntityDef, data: dict[str, Any]) -> Any:
        """Render a read_register template to this entity's current value."""
        source = defn.read_register
        if source is None:
            return None
        direct = _DIRECT_LINK.match(source)
        if direct is not None:
            return data.get(direct.group(1))
        return self.render(source, data)

    async def _read_with_fallback(self, block: Span, spans: set[Span]) -> tuple[int, int]:
        """Read one block; on failure retry its spans without gap bridging.

        Returns ``(yielded, reads)``: ``yielded`` is 1 if anything was read (else
        0), and ``reads`` is how many Modbus read transactions were issued. If the
        block only failed because of bridged filler addresses, remember those as
        holes so future plans avoid them. A failing retry that still covers
        several spans is isolated once more into one read per span, so a single
        dead register cannot take its readable neighbours down with it.
        """
        try:
            self._store(block, await self._read(block))
            if self._bridge_strikes:  # a bridged read that works forgives earlier misses
                covered = {(block.table, a) for a in range(block.start, block.end)}
                self._bridge_strikes = {
                    f: n for f, n in self._bridge_strikes.items() if not f <= covered
                }
            return 1, 1
        except ReadError as err:
            # Drop the failed range before retrying: successful sub-reads
            # re-store their part, and whatever stays failed must not decode from
            # a previous cycle's words (a mixed-generation value). Bridged filler
            # keeps its words — it may belong to an entity that is not due this
            # cycle, whose last value is still valid (and keeps it available).
            self._clear(block, keep=bridged_addresses(block, spans))
            block_illegal = err.illegal_address
            _LOGGER.debug("Block %s failed (%s), retrying unbridged", block, err)

        needed = spans_in_block(block, spans)
        sub_blocks = plan_blocks(needed, max_read=self.device_def.max_read)
        # No unbridged sub-plan to fall back to: the block was a single span, a
        # run of adjacent spans that merge straight back into it, or a
        # max_read-sized chunk of a larger span (no span fully inside it).
        if not sub_blocks or sub_blocks == [block]:
            if len(needed) > 1:
                any_ok, n = await self._read_spans_isolated(needed)
                return (1 if any_ok else 0), 1 + n
            self._record_read_failure(block, illegal=block_illegal)
            _LOGGER.debug("No fallback for failed block %s", block)
            return 0, 1  # the failed read still hit the wire

        all_ok = True
        any_ok = False
        reads = 1 + len(sub_blocks)  # initial try + each sub-read
        for sub in sub_blocks:
            try:
                self._store(sub, await self._read(sub))
                any_ok = True
            except ReadError as err:
                all_ok = False
                _LOGGER.debug("Fallback read %s failed: %s", sub, err)
                inner = spans_in_block(sub, needed)
                if len(inner) > 1:
                    sub_ok, n = await self._read_spans_isolated(inner)
                    any_ok = any_ok or sub_ok
                    reads += n
                else:
                    self._record_read_failure(sub, illegal=err.illegal_address)

        if any_ok and all_ok:
            # Every real span read fine on retry: the initial failure was only
            # bridged filler (or a transient) — a planning artifact, not a device
            # problem, so it is not recorded; _learn_holes decides whether to
            # stop bridging.
            self._learn_holes(block, needed)
        return (1 if any_ok else 0), reads

    def _learn_holes(self, block: Span, needed: list[Span]) -> None:
        """A bridged block failed while every span in it then read fine on its own:
        remember its filler addresses as holes — but only on the HOLE_AFTER-th
        consecutive miss of the same filler (a single miss is as likely a transient
        timeout, and a fragmented plan costs a read on every later cycle), and never
        for filler the device has served before (_clear keeps its words): then
        the miss cannot be a rejected address."""
        filler = frozenset(bridged_addresses(block, needed))
        if not filler:
            return
        if filler <= self._cache.keys():
            self._bridge_strikes.pop(filler, None)
            _LOGGER.debug(
                "%s: bridged read %s failed, but its filler was served before; "
                "keeping the bridge",
                self.name,
                block,
            )
            return
        strikes = self._bridge_strikes[filler] = self._bridge_strikes.get(filler, 0) + 1
        if strikes < HOLE_AFTER:
            return
        del self._bridge_strikes[filler]
        self.holes |= filler
        _LOGGER.info(
            "%s: device rejects %d bridged filler address(es) in the %s table "
            "(%d reads in a row); not bridging them again",
            self.name,
            len(filler),
            block.table,
            strikes,
        )

    async def _read_spans_isolated(self, needed: list[Span]) -> tuple[bool, int]:
        """Read each span on its own to tell a dead register from its neighbours.

        The last resort for a failed unbridged read covering several spans:
        adjacent spans always plan into one block, so only reading them one by
        one can pinpoint which register the device actually refuses.
        """
        any_ok = False
        for span in needed:
            try:
                self._store(span, await self._read(span))
                any_ok = True
            except ReadError as err:
                self._record_read_failure(span, illegal=err.illegal_address)
                _LOGGER.debug("Isolated read %s failed: %s", span, err)
        return any_ok, len(needed)

    async def _read(self, span: Span) -> list[int] | list[bool]:
        """One read of a refresh (lock held), with the outage check.

        A device that is offline would otherwise be asked for every block, then
        for every part of it, each read waiting out its timeout and retries.
        So after SILENT_READS_BEFORE_CHECK reads without an answer, and none
        with one, a register that is known alive is asked once. If it is
        silent too, the remaining reads of the refresh are not sent. A device
        that only leaves some addresses unanswered passes that check and is
        read in full; while no register is known alive there is nothing to ask
        and the refresh runs as planned.
        """
        if self._cycle_dead:
            self._skipped.add(span)
            self._cycle_read_offset -= 1
            raise ReadError(f"{span}: not read, the device does not answer", no_answer=True)
        try:
            values = await self.client.read_block(self.device_id, span)
        except ReadError as err:
            if not err.no_answer:
                self._cycle_answered = True  # an error answer is an answer
            elif not self._cycle_answered and not self._cycle_checked:
                self._silent.append(span)
                if len(self._silent) >= SILENT_READS_BEFORE_CHECK:
                    self._cycle_checked = True
                    self._cycle_dead = not await self._alive_register_answers()
            raise
        self._cycle_answered = True
        return values

    async def _alive_register_answers(self) -> bool:
        """Ask the cheapest register that is known alive and was not part of
        a silent read of this refresh (lock held). True when it answers, and
        when there is none to ask."""
        known = [
            e
            for e in self._readers
            if e.key in self.alive
            and e.key not in self.quarantined
            and not any(
                e.table == s.table and e.span.start < s.end and e.span.end > s.start
                for s in self._silent
            )
        ]
        if not known:
            return True
        defn = min(known, key=lambda e: e.span.count)
        self._cycle_read_offset += 1
        try:
            self._store(defn.span, await self.client.read_block(self.device_id, defn.span))
        except ReadError as err:
            if err.no_answer:
                _LOGGER.debug(
                    "%s: known-alive %s is silent too; not reading the rest of this refresh",
                    self.name, defn.key,
                )
                return False
        self._cycle_answered = True
        return True

    def _witness(self, due: list[EntityDef]) -> EntityDef | None:
        """A register outside this cycle that the device has served, to ask
        when none of the due ones answered. None if a due register is known
        alive (its silence is an outage) or nothing has been served yet."""
        due_keys = {e.key for e in due}
        if due_keys & self.alive:
            return None
        served = [
            e
            for e in self._readers
            if e.key not in due_keys and e.key not in self.quarantined and not self.missing(e)
        ]
        # Known alive first, then the cheapest read.
        return min(served, key=lambda e: (e.key not in self.alive, e.span.count), default=None)

    async def _answers(self, defn: EntityDef) -> bool:
        """One read of the entity's registers; whether the device served it."""
        async with self.client.lock:
            try:
                self._store(defn.span, await self.client.read_block(self.device_id, defn.span))
            except ReadError as err:
                _LOGGER.debug("%s: %s did not answer either: %s", self.name, defn.key, err)
                return False
        return True

    async def _probe_quarantined(self, key: str, now: float) -> bool:
        """One standalone re-probe of a quarantined register; True on recovery.

        Kept out of the regular plan so the known-bad span never drags a healthy
        block down. Success lifts the quarantine; failure schedules the next
        probe and stays out of the health window (see _record_read_failure).
        """
        span = self.entity_defs[key].span
        async with self.client.lock:
            try:
                self._store(span, await self.client.read_block(self.device_id, span))
            except ReadError as err:
                self.quarantined[key] = now + QUARANTINE_RETRY_SECONDS
                self._record_read_failure(span, probe=True)
                _LOGGER.debug("Re-probe of quarantined %s failed: %s", key, err)
                return False
        del self.quarantined[key]
        async_clear_quarantined(self.hass, self.entry_id, key)
        _LOGGER.info("%s: %s reads again; lifting its quarantine", self.name, key)
        return True

    def _store(self, block: Span, values: list[int] | list[bool]) -> None:
        for i, addr in enumerate(range(block.start, block.end)):
            self._cache[(block.table, addr)] = values[i]

    def _clear(self, block: Span, keep: set[tuple[str, int]]) -> None:
        """Drop a block's cached words, except the ``keep`` addresses."""
        for addr in range(block.start, block.end):
            if (block.table, addr) not in keep:
                self._cache.pop((block.table, addr), None)

    def _decode(self, defn: EntityDef) -> Any:
        raw = [
            self._cache.get((defn.table, a))
            for a in range(defn.span.start, defn.span.end)
        ]
        if any(v is None for v in raw):
            return None
        try:
            return codec.decode(defn, raw)  # type: ignore[arg-type]
        except (codec.CodecError, ValueError, struct.error) as err:
            _LOGGER.debug("Decoding %s failed: %s", defn.key, err)
            return None

    def _postprocess(self, defn: EntityDef, old: Any, new: Any) -> Any:
        """Value sanity filters: max_change spike rejection, never_resets guard."""
        if (
            new is None
            or old is None
            or isinstance(new, (bool, str))
            or not isinstance(new, (int, float))
            or not isinstance(old, (int, float))
        ):
            return new
        if defn.max_change is not None and abs(new - old) > defn.max_change:
            _LOGGER.debug(
                "%s: change %s -> %s exceeds max_change %s, keeping old value",
                defn.key,
                old,
                new,
                defn.max_change,
            )
            return old
        if defn.never_resets and new < old:
            return old
        return new

    # --- backoff ---------------------------------------------------------------

    def _register_failure(self) -> None:
        self.consecutive_failures += 1
        delay = min(self._tick * 2**self.consecutive_failures, MAX_BACKOFF_SECONDS)
        self.update_interval = timedelta(seconds=max(self._tick, delay))

    def _register_success(self) -> None:
        if self.consecutive_failures:
            self.consecutive_failures = 0
            self.update_interval = timedelta(seconds=self._tick)

    # --- writing ---------------------------------------------------------------

    def _render_write_words(self, defn: EntityDef, items: tuple[Any, ...]) -> list[int]:
        """Render a button's list write_value into consecutive register words.

        Each item is a number or a Jinja template, rendered over the current values
        (so it can use now()/utcnow() or other entity keys). Each must resolve to a
        16-bit integer; negatives are written two's-complement.
        """
        words: list[int] = []
        for item in items:
            rendered = self.render(item) if isinstance(item, str) else item
            if (
                isinstance(rendered, bool)
                or not isinstance(rendered, (int, float))
                or not math.isfinite(rendered)
            ):
                raise WriteError(
                    f"{defn.key}: write_value item {item!r} rendered to {rendered!r}, "
                    "expected a finite number"
                )
            num = round(rendered)
            if not -0x8000 <= num <= 0xFFFF:
                raise WriteError(
                    f"{defn.key}: write_value {num} is out of 16-bit register range"
                )
            words.append(num & 0xFFFF)
        return words

    async def _perform_write(self, defn: EntityDef, value: Any) -> tuple[Any, bool]:
        """Write ``value`` for ``defn``; the client lock is held and connected.

        Returns the value to confirm with — a single-template button resolves its
        template here so the caller can echo the rendered value back — and
        whether anything was written: a payload the register already holds is
        skipped (see EntityDef.skips_unchanged_writes), its fresh read cached.
        """
        if isinstance(value, tuple):
            # button list write_value: render each item to a register word and
            # write them to consecutive registers in one FC16 transaction.
            words = self._render_write_words(defn, value)
            await self.client.write_registers(
                self.device_id, defn.address, words, multiple=True
            )
            return value, True
        if defn.platform == "button" and isinstance(value, str):
            # a single Jinja template write_value: render it, then encode through
            # the codec below (honouring the entity's type/map/etc.).
            value = self.render(value)
            if value is None:
                raise WriteError(
                    f"{defn.key}: write_value template rendered to nothing"
                )
        # A mask, or a type narrower than the register: merged into its other bits.
        merged = defn.read_modify_write
        current = await self._read_before_write(defn, required=merged)
        payload = codec.encode(
            defn, value, current_raw=int(current[0]) if merged and current else None
        )
        if current is not None and defn.skips_unchanged_writes and (
            bool(payload) == bool(current[0])
            if defn.table == TABLE_COIL
            else payload == [int(word) for word in current]
        ):
            # Reads cost the device nothing; writes may wear its EEPROM/flash.
            _LOGGER.debug("%s: %s already holds %r; not writing", self.name, defn.key, value)
            self._store(defn.span, current)
            return value, False
        # `== TABLE_COIL`, not `in BIT_TABLES`: coil is the only writable bit table
        # (discrete inputs are read-only), so the else-branch is always holding.
        if defn.table == TABLE_COIL:
            await self.client.write_coil(self.device_id, defn.address, bool(payload))
        else:
            assert isinstance(payload, list)
            await self.client.write_registers(
                self.device_id, defn.address, payload, multiple=defn.write_multiple
            )
        return value, True

    async def _read_before_write(
        self, defn: EntityDef, *, required: bool
    ) -> list[int] | list[bool] | None:
        """The register's current content ahead of a write (lock held), or None.

        Needed by a read-modify-write (``required``: a failed read fails
        the write) and by the unchanged-write check (best effort: a failed read
        just means the write goes ahead).
        """
        if not (required or defn.skips_unchanged_writes):
            return None
        try:
            return await self.client.read_block(self.device_id, defn.span)
        except ReadError as err:
            if required:
                raise
            _LOGGER.debug("%s: pre-write read of %s failed: %s", self.name, defn.key, err)
            return None

    def _cannot_connect(self) -> HomeAssistantError:
        """The error of an action that found the connection down."""
        return HomeAssistantError(
            f"Cannot connect to {self.client.target}",
            translation_domain=DOMAIN,
            translation_key="cannot_connect",
            translation_placeholders={"target": self.client.target},
        )

    def _decoded_or_default(self, defn: EntityDef) -> Any:
        """The entity's value decoded from the cache, else its optimistic default."""
        value = self._decode(defn)
        if value is None and defn.optimistic_default is not None:
            return defn.optimistic_default
        return value

    async def _confirm_write(self, defn: EntityDef, value: Any) -> Any:
        """Read a just-written non-button entity back to confirm it (lock held).

        Entities with no own read-back (read_register / static_value) echo the
        written value instead.
        """
        if defn.read_register is not None or defn.static_value is not None:
            return value  # no read-back; read elsewhere or not at all
        if defn.confirm_delay is not None:
            # The device is still applying the write; holding the lock keeps
            # the bus quiet until the read-back.
            await asyncio.sleep(defn.confirm_delay)
        self._store(defn.span, await self.client.read_block(self.device_id, defn.span))
        return self._decoded_or_default(defn)

    async def async_write(self, defn: EntityDef, value: Any) -> None:
        """Encode and write a value, then read it back to confirm.

        A value the register already holds is not written again (unless the
        entity sets ``write_always``) — the read that found it is the
        confirmation.

        A write the device rejects (or that cannot be encoded or sent) raises. A
        write the device took whose confirming read-back then fails is a read
        problem, not a write failure: it is logged and counted as a failed read,
        and the written value shows until the next poll verifies it.
        """
        await self._write(defn, value, None)

    async def async_write_rendered(
        self, defn: EntityDef, source: str, variables: dict[str, Any]
    ) -> bool:
        """Write what an action's ``value`` template yields, like async_write.

        The registers the template names are read again first, in the same
        hold of the bus as the write: nothing else can change them in between.
        ``variables`` are added to the values (``value``, the UI value). Returns
        False, with nothing written, when the template yields nothing.
        """
        return await self._write(defn, None, (source, variables))

    async def _write(
        self, defn: EntityDef, value: Any, rendered: tuple[str, dict[str, Any]] | None
    ) -> bool:
        confirmed: Any = None
        written = False
        read: set[str] = set()
        try:
            async with self.client.lock:
                if not await self.client.ensure_connected():
                    raise self._cannot_connect()
                if rendered is not None:
                    values, read = await self._read_fresh(rendered[0])
                    value = self.render(
                        rendered[0], {**(self.data or {}), **values, **rendered[1]}
                    )
                if value is not None or rendered is None:
                    value, wrote = await self._perform_write(defn, value)
                    written = True
                    if defn.key in self._link_sources:
                        self._cycle_written.add(defn.key)
                    if wrote and defn.key in self._link_sources:
                        # Fetch the device's own read-back on the next tick rather
                        # than whenever its (possibly slow) interval comes round.
                        for key in self._link_sources[defn.key][0]:
                            self._next_due[key] = 0.0
                            self._cycle_reread.add(key)
                    if not wrote:
                        confirmed = self._decoded_or_default(defn)  # just read
                    elif defn.platform != "button":
                        confirmed = await self._confirm_write(defn, value)
        except (ReadError, WriteError, codec.CodecError) as err:
            if not written:
                raise HomeAssistantError(
                    f"Writing {defn.key} failed: {err}",
                    translation_domain=DOMAIN,
                    translation_key="write_failed",
                    translation_placeholders={"key": defn.key, "error": str(err)},
                ) from err
            self._record_read_failure(defn.span)
            _LOGGER.warning(
                "%s: %s was written but could not be read back (%s); showing the "
                "written value until the next poll",
                self.name,
                defn.key,
                err,
            )
            confirmed = value

        publish = written and defn.platform != "button"
        if publish or read:
            # What was read for the template is shown at once as well.
            data = self._published(read)
            if publish:
                data[defn.key] = confirmed
                self._remember_written(defn, confirmed)
            # Not async_set_updated_data: that also reschedules the next poll,
            # so writes arriving faster than the poll interval (an automation
            # steering a setpoint) would postpone polling indefinitely.
            self.data = data
            # A refresh that is under way compares its result with the data from
            # before this write, and would tell nobody when it takes it back.
            self.always_update = True
            self.async_update_listeners()
        return written
