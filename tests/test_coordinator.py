"""Coordinator behavior tests with a fake client (no network)."""

import asyncio
from datetime import time as dt_time

import pytest
from homeassistant.helpers import issue_registry as ir

from custom_components.modbus_connect.const import (
    DOMAIN,
    OPTION_ENABLED_GROUPS,
    OPTION_SHOW_ALL,
)
from custom_components.modbus_connect.coordinator import (
    is_group_visible,
    resolve_enabled_groups,
    resolve_show_all,
    wants_show_all_switch,
)
from custom_components.modbus_connect.models import (
    EntityDef,
    Span,
    SwitchTarget,
    TemplateDef,
    WriteTarget,
)

from .fakes import FakeClient, FakeTime, make_coordinator, make_device, sensor


def quarantine_issue(hass, coordinator, key):
    return ir.async_get(hass).async_get_issue(
        DOMAIN, f"{coordinator.entry_id}_quarantined_{key}"
    )


async def test_adjacent_entities_one_read(hass, monkeypatch):
    client = FakeClient({0: 100, 1: 200, 2: 300})
    device = make_device(sensor("a", 0), sensor("b", 1), sensor("c", 2))
    coordinator = await make_coordinator(hass, device, client, monkeypatch, FakeTime())

    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert client.reads == [Span("holding", 0, 3)]
    assert coordinator.data == {"a": 100, "b": 200, "c": 300}


async def test_device_info_shows_connection(hass, monkeypatch):
    """host:port and the Modbus id are surfaced via model_id."""
    client = FakeClient({0: 1})
    device = make_device(sensor("a", 0))
    coordinator = await make_coordinator(hass, device, client, monkeypatch, FakeTime())

    info = coordinator.device_info
    assert info.model == "X1"
    assert info.model_id == "127.0.0.1:502 · ID 1"


async def test_device_info_marks_an_untested_device_file(hass, monkeypatch):
    """The device page shows that the device file is untested; the plain model
    (which seeds the default title and entity-ID prefix) stays clean."""
    device = make_device(sensor("a", 0), untested=True)
    coordinator = await make_coordinator(hass, device, FakeClient({0: 1}), monkeypatch, FakeTime())
    assert coordinator.device_info.model == "X1 (untested)"
    assert device.model == "X1"


async def test_interval_off_the_tick_is_reported(hass, monkeypatch, caplog):
    # polls share the fastest interval's tick; 45 s next to 30 s therefore polls
    # every 60 s — warned about (with the effective cadence), not silently
    device = make_device(
        sensor("fast", 0), sensor("odd", 1, scan_interval=45), sensor("even", 2, scan_interval=90)
    )
    coordinator = await make_coordinator(hass, device, FakeClient(), monkeypatch, FakeTime())
    assert coordinator.rounded_intervals == {"odd": (45, 60)}
    assert "odd (45 s -> every 60 s)" in caplog.text

    caplog.clear()
    aligned = make_device(sensor("fast", 0), sensor("even", 2, scan_interval=90))
    coordinator = await make_coordinator(hass, aligned, FakeClient(), monkeypatch, FakeTime())
    assert coordinator.rounded_intervals == {}
    assert "tick" not in caplog.text


async def test_scan_interval_buckets(hass, monkeypatch):
    faketime = FakeTime()
    client = FakeClient({0: 1, 50: 2})
    device = make_device(sensor("fast", 0), sensor("slow", 50, scan_interval=300))
    coordinator = await make_coordinator(hass, device, client, monkeypatch, faketime)

    await coordinator.async_refresh()  # both due initially
    assert len(client.reads) == 2  # gap of 49 > max_gap: two blocks

    client.reads.clear()
    faketime.now += 60  # only "fast" (30 s default) is due
    await coordinator.async_refresh()
    assert client.reads == [Span("holding", 0, 1)]
    assert coordinator.data["slow"] == 2  # kept from previous cycle


async def test_entity_is_due_despite_scheduling_jitter(hass, monkeypatch):
    # Home Assistant fires refreshes one tick apart give or take event-loop
    # latency; a refresh that starts a hair early must still poll the entity
    # whose interval lands on it, not skip it for a whole extra tick.
    faketime = FakeTime()
    client = FakeClient({0: 1, 50: 2})
    device = make_device(sensor("fast", 0), sensor("slow", 50, scan_interval=90))
    coordinator = await make_coordinator(hass, device, client, monkeypatch, faketime)
    faketime.now += 0.3  # this refresh started 300 ms late
    await coordinator.async_refresh()

    client.reads.clear()
    faketime.now += 30 - 0.25  # the next one only 50 ms late: 29.75 s apart
    await coordinator.async_refresh()
    assert client.reads == [Span("holding", 0, 1)]

    # ... while an interval that is not due yet stays on its own (later) tick
    client.reads.clear()
    faketime.now += 30
    await coordinator.async_refresh()
    assert client.reads == [Span("holding", 0, 1)]
    client.reads.clear()
    faketime.now += 30  # 89.75 s after the first read: slow's tick
    await coordinator.async_refresh()
    assert len(client.reads) == 2


async def test_last_read_count_reports_block_merge(hass, monkeypatch):
    # three adjacent registers merge into a single block -> one read covers three entities
    client = FakeClient({0: 1, 1: 2, 2: 3})
    device = make_device(sensor("a", 0), sensor("b", 1), sensor("c", 2))
    coordinator = await make_coordinator(hass, device, client, monkeypatch, FakeTime())
    await coordinator.async_refresh()
    assert coordinator.last_read_count == 1  # one block covered all three
    assert coordinator.last_polled_count == 3
    assert coordinator.read_entity_count == 3
    assert len(client.reads) == 1  # a single Modbus transaction


async def test_last_read_count_counts_separate_blocks(hass, monkeypatch):
    # a gap wider than max_gap forces two separate reads
    client = FakeClient({0: 1, 100: 2})
    device = make_device(sensor("a", 0), sensor("b", 100), max_gap=8)
    coordinator = await make_coordinator(hass, device, client, monkeypatch, FakeTime())
    await coordinator.async_refresh()
    assert coordinator.last_read_count == 2
    assert coordinator.last_polled_count == 2
    assert len(client.reads) == 2


async def test_last_polled_count_tracks_due_subset(hass, monkeypatch):
    # when only the fast entity is due, both counts drop to that subset
    faketime = FakeTime()
    client = FakeClient({0: 1, 50: 2})
    device = make_device(sensor("fast", 0), sensor("slow", 50, scan_interval=300))
    coordinator = await make_coordinator(hass, device, client, monkeypatch, faketime)
    await coordinator.async_refresh()  # both due
    assert coordinator.last_polled_count == 2
    assert coordinator.last_read_count == 2  # gap > max_gap -> two blocks

    faketime.now += 60  # only "fast" is due now
    await coordinator.async_refresh()
    assert coordinator.last_polled_count == 1
    assert coordinator.last_read_count == 1
    assert coordinator.read_entity_count == 2  # total is constant


async def test_read_count_sensor_reports_stable_full_refresh(hass, monkeypatch):
    from homeassistant.const import EntityCategory

    from custom_components.modbus_connect.sensor import ModbusConnectReadCountSensor

    faketime = FakeTime()
    client = FakeClient({0: 1, 1: 2, 50: 3})
    # two adjacent fast entities (one merged block) + a distant slow one (a second)
    device = make_device(
        sensor("a", 0), sensor("b", 1), sensor("slow", 50, scan_interval=300)
    )
    coordinator = await make_coordinator(hass, device, client, monkeypatch, faketime)
    await coordinator.async_refresh()  # all due -> two blocks

    entity = ModbusConnectReadCountSensor(coordinator)
    assert entity.native_value == 2  # full refresh: a+b in one block, slow in another
    assert entity.extra_state_attributes == {"read_entities": 3}
    assert entity.entity_category == EntityCategory.DIAGNOSTIC
    assert entity.unique_id.endswith("_reads_per_refresh")
    # diagnostic gauge -> no long-term statistics
    assert entity.state_class is None

    # a partial cycle (only the fast block due) leaves the reported figure put,
    # so it does not churn the recorder even though fewer reads actually happened
    faketime.now += 60
    await coordinator.async_refresh()
    assert coordinator.last_read_count == 1  # only the fast block was issued
    assert entity.native_value == 2  # ...but the full-refresh figure is unchanged


# --- entity groups -----------------------------------------------------------


def test_is_group_visible_overlap_only():
    # any overlap with the item's own groups suffices
    assert is_group_visible(("basic",), frozenset({"basic"})) is True
    assert is_group_visible(("advanced",), frozenset({"basic"})) is False
    # an untagged item is in no group: only the show-all bypass reveals it
    assert is_group_visible((), frozenset({"basic", "advanced"})) is False
    assert is_group_visible((), frozenset()) is False


def test_resolve_enabled_groups_precedence():
    dev = make_device(
        sensor("a", 0, groups=("basic",)),
        sensor("b", 1, groups=("advanced",)),
        default_groups=("basic",),
    )
    # option wins; 'basic' is always enabled on top of whatever is chosen
    assert resolve_enabled_groups(dev, {OPTION_ENABLED_GROUPS: ["advanced"]}) == frozenset(
        {"advanced", "basic"}
    )
    # else the device default
    assert resolve_enabled_groups(dev, None) == frozenset({"basic"})
    assert resolve_enabled_groups(dev, {}) == frozenset({"basic"})
    # names the file does not declare (stale selections from another device
    # file) are filtered out
    assert resolve_enabled_groups(dev, {OPTION_ENABLED_GROUPS: ["advanced", "gone"]}) == (
        frozenset({"advanced", "basic"})
    )
    # an explicitly emptied selection still cannot disable basic
    assert resolve_enabled_groups(dev, {OPTION_ENABLED_GROUPS: []}) == frozenset({"basic"})


def test_resolve_show_all_precedence():
    # an untagged entity makes the bypass exist at all (see the next test)
    dev = make_device(sensor("a", 0, groups=("basic",)), sensor("u", 1), default_groups=("basic",))
    # the option wins when set
    assert resolve_show_all(dev, {OPTION_SHOW_ALL: True}) is True
    assert resolve_show_all(dev, {OPTION_SHOW_ALL: False}) is False
    # nothing chosen anywhere: default_groups keeps the bypass off ...
    assert resolve_show_all(dev, None) is False
    # ... while a grouped file without default_groups starts with everything:
    # every group enabled, and the bypass on where it has untagged entities to show
    dev2 = make_device(sensor("a", 0, groups=("x",)), sensor("b", 1))
    assert resolve_enabled_groups(dev2, None) == frozenset({"x", "basic"})
    assert resolve_show_all(dev2, None) is True
    assert resolve_show_all(dev2, {OPTION_ENABLED_GROUPS: ["x"]}) is False
    # a file without any groups always shows everything, whatever the options say
    dev3 = make_device(sensor("a", 0))
    assert resolve_show_all(dev3, {OPTION_SHOW_ALL: False}) is True
    # a file whose group switches already reach every entity gets no bypass at
    # all: even a stale option cannot switch it on
    dev4 = make_device(sensor("a", 0, groups=("x",)), sensor("b", 1, groups=("y",)))
    assert resolve_show_all(dev4, {OPTION_SHOW_ALL: True}) is False


def test_show_all_switch_only_where_it_adds_something():
    assert wants_show_all_switch(make_device(sensor("a", 0))) is False  # no groups
    few = make_device(sensor("a", 0, groups=("x",)), sensor("b", 1, groups=("y",)))
    assert wants_show_all_switch(few) is False  # two switches reach everything
    untagged = make_device(sensor("a", 0, groups=("x",)), sensor("b", 1))
    assert wants_show_all_switch(untagged) is True  # only the bypass shows b
    internal = make_device(sensor("a", 0, groups=("x",)), sensor("i", 1, platform="internal"))
    assert wants_show_all_switch(internal) is False  # internal never becomes an entity
    many = make_device(*(sensor(f"e{n}", n, groups=(f"g{n}",)) for n in range(4)))
    assert wants_show_all_switch(many) is True  # four switches: one master is a help


async def test_no_show_all_switch_means_no_bypass_entity(hass, monkeypatch):
    client = FakeClient({0: 1, 1: 2})
    device = make_device(
        sensor("a", 0, groups=("x",)), sensor("b", 1, groups=("y",)), default_groups=("x",)
    )
    coordinator = await make_coordinator(
        hass, device, client, monkeypatch, FakeTime(), options={OPTION_SHOW_ALL: True}
    )
    assert coordinator.show_all_switch is False
    assert coordinator.show_all is False  # the stale option is ignored
    assert {e.key for e in coordinator.visible_entities} == {"a"}
    assert ("switch", f"{coordinator.entry_id}_show_all_entities") not in (
        coordinator.provided_entities
    )


def test_group_named_all_is_an_ordinary_group():
    # nothing reserved about the name: a declared "all" group toggles like any other
    dev = make_device(sensor("a", 0, groups=("all",)), default_groups=("all",))
    assert resolve_enabled_groups(dev, {OPTION_ENABLED_GROUPS: ["all"]}) == frozenset(
        {"all", "basic"}
    )
    assert resolve_show_all(dev, {OPTION_ENABLED_GROUPS: ["all"]}) is False


async def test_groups_hide_and_prune_hidden_reads(hass, monkeypatch):
    client = FakeClient({0: 1, 2: 3, 100: 2})
    device = make_device(
        sensor("core", 0, groups=("basic",)),
        sensor("untagged", 2),  # only in the implicit all group -> hidden under basic
        sensor("extra", 100, groups=("advanced",)),  # hidden under basic
        default_groups=("basic",),
    )
    coordinator = await make_coordinator(hass, device, client, monkeypatch, FakeTime())

    assert coordinator.enabled_groups == frozenset({"basic"})
    assert coordinator.all_groups == ("basic", "advanced")  # first-seen order
    assert coordinator.group_switch_names == ("advanced",)  # basic gets no switch
    assert coordinator.show_all is False
    assert {e.key for e in coordinator.visible_entities} == {"core"}
    assert coordinator.read_entity_count == 1  # neither hidden entity is polled

    await coordinator.async_refresh()
    assert set(coordinator.data) == {"core"}
    read_addrs = {a for span in client.reads for a in range(span.start, span.end)}
    assert 100 not in read_addrs  # the advanced-only block is pruned entirely
    assert 2 not in read_addrs  # so is the untagged (all-only) register


async def test_enabling_group_via_option_shows_and_reads(hass, monkeypatch):
    client = FakeClient({0: 1, 100: 2})
    device = make_device(
        sensor("core", 0, groups=("basic",)),
        sensor("extra", 100, groups=("advanced",)),
        default_groups=("basic",),
    )
    coordinator = await make_coordinator(
        hass, device, client, monkeypatch, FakeTime(),
        options={OPTION_ENABLED_GROUPS: ["basic", "advanced"]},
    )
    assert {e.key for e in coordinator.visible_entities} == {"core", "extra"}
    await coordinator.async_refresh()
    read_addrs = {a for span in client.reads for a in range(span.start, span.end)}
    assert 100 in read_addrs
    assert coordinator.data == {"core": 1, "extra": 2}


async def test_show_all_reveals_untagged_entities(hass, monkeypatch):
    # the show-all bypass: every non-internal entity becomes visible and read
    client = FakeClient({0: 1, 2: 3, 100: 2})
    device = make_device(
        sensor("core", 0, groups=("basic",)),
        sensor("untagged", 2),
        sensor("extra", 100, groups=("advanced",)),
        default_groups=("basic",),
    )
    coordinator = await make_coordinator(
        hass, device, client, monkeypatch, FakeTime(),
        options={OPTION_SHOW_ALL: True},
    )
    assert coordinator.show_all is True
    assert {e.key for e in coordinator.visible_entities} == {"core", "untagged", "extra"}
    await coordinator.async_refresh()
    assert coordinator.data == {"core": 1, "untagged": 3, "extra": 2}


async def test_ungrouped_device_shows_everything_and_offers_no_switches(hass, monkeypatch):
    client = FakeClient({0: 1, 2: 3})
    device = make_device(sensor("a", 0), sensor("b", 2))
    coordinator = await make_coordinator(hass, device, client, monkeypatch, FakeTime())
    assert coordinator.group_switch_names == ()
    assert coordinator.show_all is True  # nothing to toggle; everything shows
    assert {e.key for e in coordinator.visible_entities} == {"a", "b"}


async def test_group_closure_keeps_hidden_template_source_polled(hass, monkeypatch):
    # A basic template reads a sensor that is itself advanced-only (hidden). The
    # closure must keep that source register polled even though its entity is gone.
    client = FakeClient({0: 5})
    device = make_device(
        sensor("measured_power", 0, groups=("advanced",)),
        default_groups=("basic",),
        templates=(
            TemplateDef(
                key="grid_import",
                platform="sensor",
                ha={"name": "Grid import"},
                config={"state": "{{ [-(measured_power or 0), 0] | max }}"},
                groups=("basic",),
            ),
        ),
    )
    coordinator = await make_coordinator(hass, device, client, monkeypatch, FakeTime())

    assert {t.key for t in coordinator.visible_templates} == {"grid_import"}
    assert coordinator.visible_entities == ()  # measured_power is hidden
    assert "measured_power" in {e.key for e in coordinator._readers}  # kept by closure

    await coordinator.async_refresh()
    assert coordinator.data["measured_power"] == 5  # polled despite being hidden


async def test_group_closure_keeps_device_info_source_polled(hass, monkeypatch):
    # sw_version templates an advanced-only internal register; device-info always
    # renders, so the seed must keep that register in the read plan under basic.
    client = FakeClient({0: 1, 10: 42})
    device = make_device(
        sensor("core", 0, groups=("basic",)),
        EntityDef(key="fw", platform="internal", address=10, groups=("advanced",)),
        default_groups=("basic",),
        sw_version="{{ fw }}",
    )
    coordinator = await make_coordinator(hass, device, client, monkeypatch, FakeTime())
    assert "fw" in {e.key for e in coordinator._readers}

    await coordinator.async_refresh()
    coordinator.apply_device_info()
    assert coordinator.device_info.sw_version == "42"


async def test_hidden_fast_entity_does_not_speed_up_tick(hass, monkeypatch):
    client = FakeClient({0: 1, 100: 2})
    device = make_device(
        sensor("slow", 0, groups=("basic",), scan_interval=300),
        sensor("fast", 100, groups=("advanced",), scan_interval=5),
        default_groups=("basic",),
    )
    coordinator = await make_coordinator(hass, device, client, monkeypatch, FakeTime())
    # 'fast' is hidden under basic, so its 5 s cadence must not drive the tick
    assert [e.key for e in coordinator._readers] == ["slow"]
    assert coordinator._tick == 300


async def test_min_scan_interval_clamps_intervals(hass, monkeypatch):
    client = FakeClient({0: 1, 1: 2})
    # a fast cadence (5 s), but the device declares a 60 s floor
    device = make_device(
        sensor("a", 0),
        sensor("b", 1, scan_interval=5),
        scan_interval=5,
        min_scan_interval=60,
    )
    coordinator = await make_coordinator(hass, device, client, monkeypatch, FakeTime())
    assert coordinator._interval_for == {"a": 60, "b": 60}
    assert coordinator.update_interval.total_seconds() == 60


async def test_scan_interval_defaults_to_30_when_nothing_set(hass, monkeypatch):
    client = FakeClient({0: 1})
    device = make_device(sensor("a", 0))  # no scan_interval, no min_scan_interval
    coordinator = await make_coordinator(hass, device, client, monkeypatch, FakeTime())
    assert coordinator._interval_for == {"a": 30}


async def test_min_scan_interval_is_only_a_floor(hass, monkeypatch):
    client = FakeClient({0: 1})
    # a min below the 30 s default cadence changes nothing (min never sets the cadence)
    device = make_device(sensor("a", 0), min_scan_interval=10)
    coordinator = await make_coordinator(hass, device, client, monkeypatch, FakeTime())
    assert coordinator._interval_for == {"a": 30}


async def test_scan_interval_below_30_is_honored(hass, monkeypatch):
    client = FakeClient({0: 1, 1: 2})
    # an explicit sub-30 scan_interval is respected; an unset min imposes no floor
    device = make_device(sensor("a", 0, scan_interval=5), sensor("b", 1), scan_interval=15)
    coordinator = await make_coordinator(hass, device, client, monkeypatch, FakeTime())
    assert coordinator._interval_for == {"a": 5, "b": 15}


async def test_user_option_raises_floor(hass, monkeypatch):
    client = FakeClient({0: 1})
    device = make_device(sensor("a", 0), scan_interval=30)
    coordinator = await make_coordinator(
        hass, device, client, monkeypatch, FakeTime(),
        options={"min_scan_interval": 120},
    )
    assert coordinator._interval_for == {"a": 120}


async def test_bad_addresses_seed_holes(hass, monkeypatch):
    client = FakeClient({0: 1, 1: 2, 6: 3, 7: 4})
    device = make_device(
        sensor("a", 0, type="uint32", count=2),
        sensor("b", 6, type="uint32", count=2),
        bad_addresses={("holding", 3)},
    )
    coordinator = await make_coordinator(hass, device, client, monkeypatch, FakeTime())

    await coordinator.async_refresh()
    # the gap 2..6 is within max_gap, but declared-bad address 3 stops the bridge
    assert client.reads == [Span("holding", 0, 2), Span("holding", 6, 2)]
    assert coordinator.data["a"] is not None
    assert coordinator.data["b"] is not None


async def test_split_before_forces_new_block(hass, monkeypatch):
    client = FakeClient({0: 1, 1: 2, 4: 3, 5: 4})
    device = make_device(
        sensor("a", 0),
        sensor("b", 1),
        sensor("c", 4),
        sensor("d", 5),
        boundaries={("holding", 4)},
    )
    coordinator = await make_coordinator(hass, device, client, monkeypatch, FakeTime())

    await coordinator.async_refresh()
    # without the boundary the gap 2..4 would bridge into one block
    assert client.reads == [Span("holding", 0, 2), Span("holding", 4, 2)]


async def test_bridged_hole_learned(hass, monkeypatch):
    client = FakeClient({0: 1, 1: 2, 6: 3, 7: 4})
    client.fail_addresses = {3}  # device rejects reading address 3
    device = make_device(sensor("a", 0, type="uint32", count=2), sensor("b", 6, type="uint32", count=2))
    coordinator = await make_coordinator(hass, device, client, monkeypatch, FakeTime())

    await coordinator.async_refresh()
    assert coordinator.last_update_success
    # the bridged block failed, then both entities recovered individually
    assert client.reads == [
        Span("holding", 0, 8),  # bridged read, rejected by the device
        Span("holding", 0, 2),  # unbridged fallback reads
        Span("holding", 6, 2),
    ]
    assert coordinator.holes == set()  # one miss may be a transient: not learned yet

    client.reads.clear()
    coordinator._next_due = dict.fromkeys(coordinator._next_due, 0.0)
    await coordinator.async_refresh()  # the same bridge fails again: now a hole
    assert client.reads[0] == Span("holding", 0, 8)
    assert coordinator.holes == {("holding", a) for a in (2, 3, 4, 5)}

    client.reads.clear()
    coordinator._next_due = dict.fromkeys(coordinator._next_due, 0.0)
    await coordinator.async_refresh()
    # planner now avoids the bridge entirely
    assert client.reads == [Span("holding", 0, 2), Span("holding", 6, 2)]


async def test_failed_bridge_keeps_a_not_due_entity_available(hass, monkeypatch):
    # "slow" sits in the gap a fast block bridges while slow itself is not due.
    # The bridged read failing says nothing about slow's last value: its words
    # stay cached, so the entity neither goes unavailable nor loses its value.
    ft = FakeTime()
    client = FakeClient({0: 1, 2: 5, 4: 3})
    device = make_device(
        sensor("a", 0, scan_interval=10),
        sensor("slow", 2, scan_interval=3600),
        sensor("b", 4, scan_interval=10),
    )
    coordinator = await make_coordinator(hass, device, client, monkeypatch, ft)
    await coordinator.async_refresh()
    assert coordinator.data == {"a": 1, "slow": 5, "b": 3}

    ft.now += 10  # only a and b are due; their bridged block 0..5 fails once
    client.fail_spans = {Span("holding", 0, 5)}
    client.reads.clear()
    await coordinator.async_refresh()
    assert client.reads[0] == Span("holding", 0, 5)
    assert coordinator.data == {"a": 1, "slow": 5, "b": 3}
    assert not coordinator.missing(coordinator.entity_defs["slow"])


async def test_single_bridged_miss_is_forgiven_by_the_next_success(hass, monkeypatch):
    ft = FakeTime()
    client = FakeClient({0: 1, 4: 2})
    device = make_device(sensor("a", 0), sensor("b", 4), max_gap=8)
    coordinator = await make_coordinator(hass, device, client, monkeypatch, ft)
    for _ in range(3):  # a transient miss of the bridged block, then it works again
        client.fail_spans = {Span("holding", 0, 5)}
        await coordinator.async_refresh()
        assert coordinator.data == {"a": 1, "b": 2}  # recovered via the sub-reads
        assert coordinator.holes == set()
        client.fail_spans = set()
        client.reads.clear()
        ft.now += 30
        await coordinator.async_refresh()
        assert client.reads == [Span("holding", 0, 5)]  # still one bridged read
        ft.now += 30
    assert coordinator.holes == set()  # misses that never repeat teach nothing


async def test_known_alive_block_never_learns_holes(hass, monkeypatch):
    ft = FakeTime()
    client = FakeClient({0: 1, 4: 2})
    device = make_device(sensor("a", 0), sensor("b", 4), max_gap=8)
    coordinator = await make_coordinator(hass, device, client, monkeypatch, ft)
    for _ in range(2):
        await coordinator.async_refresh()
        ft.now += 30
    assert coordinator.alive == {"a", "b"}

    client.fail_spans = {Span("holding", 0, 5)}  # the bridged read keeps timing out
    for _ in range(4):
        await coordinator.async_refresh()
        ft.now += 30
    assert coordinator.holes == set()  # the device served this exact read before
    assert coordinator.data == {"a": 1, "b": 2}


async def test_partial_failure_keeps_other_entities(hass, monkeypatch):
    client = FakeClient({0: 7})
    client.fail_addresses = {50}
    device = make_device(sensor("ok", 0), sensor("broken", 50))
    coordinator = await make_coordinator(hass, device, client, monkeypatch, FakeTime())

    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert coordinator.data["ok"] == 7
    assert coordinator.data["broken"] is None  # entity unavailable, device alive


async def test_backoff_on_total_failure(hass, monkeypatch):
    client = FakeClient()
    client.connected_ok = False
    device = make_device(sensor("a", 0))
    coordinator = await make_coordinator(hass, device, client, monkeypatch, FakeTime())
    base = coordinator.update_interval.total_seconds()

    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert coordinator.last_exception.translation_key == "cannot_connect"
    first = coordinator.update_interval.total_seconds()
    await coordinator.async_refresh()
    second = coordinator.update_interval.total_seconds()
    assert first > base
    assert second > first

    client.connected_ok = True
    coordinator._next_due = dict.fromkeys(coordinator._next_due, 0.0)
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert coordinator.update_interval.total_seconds() == pytest.approx(base)


async def test_max_change_and_never_resets(hass, monkeypatch):
    faketime = FakeTime()
    client = FakeClient({0: 100, 1: 500})
    device = make_device(
        sensor("spiky", 0, max_change=10),
        sensor("total", 1, never_resets=True),
    )
    coordinator = await make_coordinator(hass, device, client, monkeypatch, faketime)

    await coordinator.async_refresh()
    assert coordinator.data == {"spiky": 100, "total": 500}

    client.values[("holding", 0)] = 900  # spike
    client.values[("holding", 1)] = 3  # counter reset glitch
    faketime.now += 60
    await coordinator.async_refresh()
    assert coordinator.data == {"spiky": 100, "total": 500}

    client.values[("holding", 0)] = 105  # sane change
    faketime.now += 60
    await coordinator.async_refresh()
    assert coordinator.data["spiky"] == 105


async def test_write_encodes_and_confirms(hass, monkeypatch):
    client = FakeClient({0: 150})
    defn = EntityDef(
        key="setpoint",
        platform="number",
        address=0,
        multiplier=0.1,
        ha={"native_min_value": 0, "native_max_value": 50},
    )
    device = make_device(defn)
    coordinator = await make_coordinator(hass, device, client, monkeypatch, FakeTime())
    await coordinator.async_refresh()
    assert coordinator.data["setpoint"] == 15

    await coordinator.async_write(defn, 21.5)
    assert client.written == [(0, [215])]
    assert coordinator.data["setpoint"] == pytest.approx(21.5)  # confirmed by read-back


async def test_write_does_not_postpone_the_next_poll(hass, monkeypatch):
    # Writes arriving faster than the poll interval must not keep pushing the
    # scheduled refresh back, or polling would stop altogether.
    client = FakeClient({0: 1})
    defn = EntityDef(
        key="setpoint", platform="number", address=0,
        ha={"native_min_value": 0, "native_max_value": 50},
    )
    coordinator = await make_coordinator(
        hass, make_device(defn), client, monkeypatch, FakeTime()
    )
    updates: list[None] = []
    unsub = coordinator.async_add_listener(lambda: updates.append(None))
    await coordinator.async_refresh()
    scheduled = coordinator._unsub_refresh
    assert scheduled is not None

    await coordinator.async_write(defn, 2)
    assert coordinator._unsub_refresh is scheduled  # same pending refresh
    assert coordinator.data["setpoint"] == 2
    assert updates  # listeners still hear about the confirmed value
    unsub()


async def test_confirm_delay_waits_before_readback(hass, monkeypatch):
    client = FakeClient({0: 150})
    defn = EntityDef(
        key="setpoint",
        platform="number",
        address=0,
        multiplier=0.1,
        confirm_delay=0.5,
        ha={"native_min_value": 0, "native_max_value": 50},
    )
    coordinator = await make_coordinator(
        hass, make_device(defn), client, monkeypatch, FakeTime()
    )
    await coordinator.async_refresh()

    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(
        "custom_components.modbus_connect.coordinator.asyncio.sleep", fake_sleep
    )
    await coordinator.async_write(defn, 21.5)
    assert sleeps == [0.5]  # slept once, between the write and the read-back
    assert client.written == [(0, [215])]
    assert coordinator.data["setpoint"] == pytest.approx(21.5)


async def test_masked_write_read_modify_write(hass, monkeypatch):
    client = FakeClient({0: 0x0A5F})
    defn = EntityDef(
        key="nibble",
        platform="number",
        address=0,
        mask=0x00F0,
        read_modify_write=True,
        ha={"native_min_value": 0, "native_max_value": 15},
    )
    device = make_device(defn)
    coordinator = await make_coordinator(hass, device, client, monkeypatch, FakeTime())
    await coordinator.async_refresh()

    await coordinator.async_write(defn, 3)
    assert client.written == [(0, [0x0A3F])]  # other bits preserved

    await coordinator.async_write(defn, 3)  # the field already holds 3
    assert client.written == [(0, [0x0A3F])]  # nothing written twice


async def test_narrow_type_write_keeps_the_other_byte(hass, monkeypatch):
    from homeassistant.exceptions import HomeAssistantError

    client = FakeClient({0: 0xAB05})
    defn = EntityDef(
        key="level", platform="number", address=0, type="uint8", read_modify_write=True,
        ha={"native_min_value": 0, "native_max_value": 255},
    )
    coordinator = await make_coordinator(hass, make_device(defn), client, monkeypatch, FakeTime())
    await coordinator.async_refresh()
    assert coordinator.data["level"] == 5

    await coordinator.async_write(defn, 7)
    assert client.written == [(0, [0xAB07])]  # the high byte is not written as 0
    assert coordinator.data["level"] == 7

    client.fail_addresses = {0}  # without the register's content nothing is written
    with pytest.raises(HomeAssistantError):
        await coordinator.async_write(defn, 9)
    assert client.written == [(0, [0xAB07])]


def _setpoint(**kwargs) -> EntityDef:
    return EntityDef(
        key="setpoint", platform="number", address=0,
        ha={"native_min_value": 0, "native_max_value": 100}, **kwargs,
    )


async def test_unchanged_write_is_skipped(hass, monkeypatch):
    # EEPROM/flash-backed settings wear with every write: an automation that
    # re-sends the current value must not reach the device at all.
    client = FakeClient({0: 215})
    defn = _setpoint(multiplier=0.1)
    coordinator = await make_coordinator(
        hass, make_device(defn), client, monkeypatch, FakeTime()
    )
    await coordinator.async_refresh()

    client.values[("holding", 0)] = 300  # changed on the device since the poll
    client.reads.clear()
    await coordinator.async_write(defn, 30)  # ...to exactly what we would write
    assert client.written == []
    assert client.reads == [Span("holding", 0, 1)]  # the fresh pre-write read
    assert coordinator.data["setpoint"] == 30  # and it serves as confirmation

    await coordinator.async_write(defn, 21.5)  # a real change goes through
    assert client.written == [(0, [215])]


async def test_write_always_writes_unchanged_values(hass, monkeypatch):
    # command registers that act on every write opt out of the skip
    client = FakeClient({0: 1})
    defn = _setpoint(write_always=True)
    coordinator = await make_coordinator(
        hass, make_device(defn), client, monkeypatch, FakeTime()
    )
    await coordinator.async_refresh()
    client.reads.clear()
    await coordinator.async_write(defn, 1)
    assert client.written == [(0, [1])]
    assert client.reads == [Span("holding", 0, 1)]  # only the confirming read-back


async def test_unchanged_coil_write_is_skipped(hass, monkeypatch):
    client = FakeClient()
    client.values[("coil", 3)] = True
    defn = EntityDef(key="pump", platform="switch", table="coil", address=3)
    coordinator = await make_coordinator(
        hass, make_device(defn), client, monkeypatch, FakeTime()
    )
    await coordinator.async_refresh()
    await coordinator.async_write(defn, True)
    assert client.written == []
    await coordinator.async_write(defn, False)
    assert client.written == [(3, [0])]


async def test_entities_without_own_readback_always_write(hass, monkeypatch):
    # static_value (write-only) and read_register entities cannot compare
    # against their own register, so a repeated value is written every time
    client = FakeClient({0: 5, 10: 5})
    static = _setpoint(static_value=5)
    linked = EntityDef(
        key="linked", platform="number", address=10, read_register="{{ setpoint }}",
        ha={"native_min_value": 0, "native_max_value": 100},
    )
    coordinator = await make_coordinator(
        hass, make_device(static, linked), client, monkeypatch, FakeTime()
    )
    await coordinator.async_refresh()
    await coordinator.async_write(static, 5)
    await coordinator.async_write(linked, 5)
    assert client.written == [(0, [5]), (10, [5])]


async def test_read_register_reads_linked_value_and_writes_own(hass, monkeypatch):
    # 'charge_current' is shown from reg 144 (via a readback entity) but written to reg 36
    client = FakeClient({144: 250, 36: 0})
    readback = EntityDef(key="cc_readback", platform="internal", address=144, multiplier=0.1)
    defn = EntityDef(
        key="charge_current", platform="number", address=36, multiplier=0.1,
        read_register="{{ cc_readback }}", ha={"native_min_value": 0, "native_max_value": 50},
    )
    coordinator = await make_coordinator(
        hass, make_device(readback, defn), client, monkeypatch, FakeTime()
    )
    await coordinator.async_refresh()
    assert coordinator.data["charge_current"] == pytest.approx(25.0)  # from reg 144 via readback
    await coordinator.async_write(defn, 30.0)
    assert client.written == [(36, [300])]  # written to its own register, not the read register
    assert coordinator.data["charge_current"] == pytest.approx(30.0)  # optimistic update


def _linked_device():
    readback = EntityDef(
        key="cc_readback", platform="internal", address=144, multiplier=0.1, scan_interval=300
    )
    linked = EntityDef(
        key="charge_current", platform="number", address=36, multiplier=0.1,
        read_register="{{ cc_readback }}", ha={"native_min_value": 0, "native_max_value": 50},
    )
    return make_device(sensor("fast", 0), readback, linked), linked


async def test_written_read_register_value_stands_until_its_source_is_reread(hass, monkeypatch):
    # the read-back register is polled slowly; a faster entity's poll in between
    # must not flip the just-written value back to the stale read-back
    ft = FakeTime()
    client = FakeClient({144: 250, 36: 0})
    device, linked = _linked_device()
    coordinator = await make_coordinator(hass, device, client, monkeypatch, ft)
    await coordinator.async_refresh()
    await coordinator.async_write(linked, 30.0)

    coordinator._next_due["cc_readback"] = ft.now + 300  # as if not re-read early
    ft.now += 30  # only "fast" is due
    await coordinator.async_refresh()
    assert coordinator.data["charge_current"] == pytest.approx(30.0)

    ft.now += 300  # the read-back is polled: the device's own value wins
    await coordinator.async_refresh()
    assert coordinator.data["charge_current"] == pytest.approx(25.0)


async def test_write_to_read_register_entity_rereads_its_source_next_tick(hass, monkeypatch):
    ft = FakeTime()
    client = FakeClient({144: 250, 36: 0})
    device, linked = _linked_device()
    coordinator = await make_coordinator(hass, device, client, monkeypatch, ft)
    await coordinator.async_refresh()
    await coordinator.async_write(linked, 30.0)
    client.values[("holding", 144)] = 300  # the device applied the write

    client.reads.clear()
    ft.now += 30  # one tick later — far short of the read-back's 300 s interval
    await coordinator.async_refresh()
    assert Span("holding", 144, 1) in client.reads
    assert coordinator.data["charge_current"] == pytest.approx(30.0)


async def test_read_register_entity_is_unread_only_when_its_source_is(hass, monkeypatch):
    # its own (write) register is never polled, so that must not decide it
    client = FakeClient({144: 250})
    device, linked = _linked_device()
    coordinator = await make_coordinator(hass, device, client, monkeypatch, FakeTime())
    await coordinator.async_refresh()
    assert ("holding", 36) not in coordinator._cache
    assert not coordinator.missing(linked)

    client.fail_addresses = {144}
    failing = await make_coordinator(hass, device, client, monkeypatch, FakeTime())
    await failing.async_refresh()
    assert failing.missing(linked)


async def test_read_register_packed_read_full_write(hass, monkeypatch):
    # a byte-packed read (low byte of reg 150) with a full-register write to reg 103
    client = FakeClient({150: (30 << 8) | 25, 103: 0})
    readback = EntityDef(key="soc_readback", platform="internal", address=150, mask=0x00FF)
    defn = EntityDef(
        key="min_soc", platform="number", address=103, read_register="{{ soc_readback }}",
        ha={"native_min_value": 0, "native_max_value": 100},
    )
    coordinator = await make_coordinator(
        hass, make_device(readback, defn), client, monkeypatch, FakeTime()
    )
    await coordinator.async_refresh()
    assert coordinator.data["min_soc"] == 25  # low byte of reg 150 via the readback entity
    await coordinator.async_write(defn, 40)
    assert client.written == [(103, [40])]  # full value written to reg 103


async def test_read_register_time_keeps_time_object(hass, monkeypatch):
    # SolaX GEN4: a time setting written to reg 104 (hour high, minute low) echoes
    # byte-swapped on reg 151. The plain "{{ key }}" link must hand the readback's
    # decoded datetime.time through unchanged — Jinja would stringify it and the
    # time entity would reject the value.
    client = FakeClient({151: (30 << 8) | 4, 104: 0})  # minute 30 high, hour 4 low
    readback = EntityDef(
        key="charge_start_readback", platform="internal", address=151,
        type="time", swap="byte", rectify_time=True,
    )
    defn = EntityDef(
        key="charge_start", platform="time", address=104, type="time",
        read_register="{{ charge_start_readback }}", ha={},
    )
    coordinator = await make_coordinator(
        hass, make_device(readback, defn), client, monkeypatch, FakeTime()
    )
    await coordinator.async_refresh()
    assert coordinator.data["charge_start"] == dt_time(4, 30)
    assert not any(s.start <= 104 < s.end for s in client.reads)  # write reg never read
    await coordinator.async_write(defn, dt_time(6, 15))
    assert client.written == [(104, [(6 << 8) | 15])]  # written hour-high to its own register


async def test_read_register_expression_renders_via_jinja(hass, monkeypatch):
    # a read_register that is more than a plain key reference still renders as a template
    client = FakeClient({144: 250})
    readback = EntityDef(key="cc_readback", platform="internal", address=144)
    defn = EntityDef(
        key="charge_current", platform="number", address=36,
        read_register="{{ (cc_readback or 0) / 10 }}",
        ha={"native_min_value": 0, "native_max_value": 50},
    )
    coordinator = await make_coordinator(
        hass, make_device(readback, defn), client, monkeypatch, FakeTime()
    )
    await coordinator.async_refresh()
    assert coordinator.data["charge_current"] == pytest.approx(25.0)


async def test_static_value_entity_keeps_what_was_written_across_a_reload(
    hass, monkeypatch, hass_storage
):
    from datetime import time as time_of_day

    from pytest_homeassistant.common import flush_store

    from custom_components.modbus_connect.coordinator import (
        ModbusConnectCoordinator,
        written_store,
    )

    select = EntityDef(
        key="mode", platform="select", address=1,
        value_map={0: "Disabled", 1: "Enabled"}, static_value="Disabled", ha={},
    )
    number = EntityDef(
        key="limit", platform="number", address=2, static_value=0,
        ha={"native_min_value": 0, "native_max_value": 100},
    )
    start = EntityDef(
        key="start", platform="time", address=3, type="time",
        static_value=time_of_day(0, 0), ha={},
    )
    untouched = EntityDef(
        key="untouched", platform="number", address=4, static_value=7,
        ha={"native_min_value": 0, "native_max_value": 100},
    )
    device = make_device(select, number, start, untouched)
    client = FakeClient({})
    first = await make_coordinator(hass, device, client, monkeypatch, FakeTime())
    await first.async_restore_written()  # nothing stored yet
    await first.async_refresh()
    await first.async_write(select, "Enabled")
    await first.async_write(number, 42)
    await first.async_write(start, time_of_day(6, 30))
    await flush_store(first._written_store)

    # the entry is reloaded: a new coordinator for the same entry
    again = ModbusConnectCoordinator(hass, first.config_entry, FakeClient({}), device)
    await again.async_restore_written()
    await again.async_refresh()
    assert again.data == {
        "mode": "Enabled", "limit": 42, "start": time_of_day(6, 30), "untouched": 7,
    }

    # a file that changed: a label that is gone and a value of another kind are dropped
    changed = make_device(
        EntityDef(key="mode", platform="select", address=1,
                  value_map={0: "Off", 1: "On"}, static_value="Off", ha={}),
        EntityDef(key="limit", platform="text", address=2, type="string", count=2,
                  static_value="", ha={}),
    )
    other = ModbusConnectCoordinator(hass, first.config_entry, FakeClient({}), changed)
    await other.async_restore_written()
    await other.async_refresh()
    assert other.data == {"mode": "Off", "limit": ""}

    # removing the entry removes the record
    await written_store(hass, first.entry_id).async_remove()
    gone = ModbusConnectCoordinator(hass, first.config_entry, FakeClient({}), device)
    await gone.async_restore_written()
    await gone.async_refresh()
    assert gone.data["mode"] == "Disabled"


async def test_written_value_of_a_hidden_entity_is_kept(hass, monkeypatch, hass_storage):
    from custom_components.modbus_connect.const import OPTION_ENABLED_GROUPS
    from custom_components.modbus_connect.coordinator import ModbusConnectCoordinator

    limits = {"native_min_value": 0, "native_max_value": 9}
    x = EntityDef(key="x", platform="number", address=1, static_value=0, groups=("g",), ha=limits)
    y = EntityDef(key="y", platform="number", address=2, static_value=0, groups=("h",), ha=limits)
    device = make_device(x, y)
    first = await make_coordinator(
        hass, device, FakeClient({}), monkeypatch, FakeTime(),
        options={OPTION_ENABLED_GROUPS: ["g", "h"]},
    )
    entry = first.config_entry

    async def reloaded(groups):
        hass.config_entries.async_update_entry(entry, options={OPTION_ENABLED_GROUPS: groups})
        coordinator = ModbusConnectCoordinator(hass, entry, FakeClient({}), device)
        await coordinator.async_restore_written()
        await coordinator.async_refresh()
        return coordinator

    await first.async_refresh()
    await first.async_write(x, 5)
    await first.async_save_written()  # an unload does not wait for the delayed save
    hidden = await reloaded(["h"])
    assert "x" not in hidden.data
    await hidden.async_write(y, 3)
    await hidden.async_save_written()
    assert (await reloaded(["g", "h"])).data == {"x": 5, "y": 3}


async def test_no_record_is_kept_without_never_read_registers(hass, monkeypatch, hass_storage):
    coordinator = await make_coordinator(
        hass, make_device(sensor("a", 0)), FakeClient({0: 1}), monkeypatch, FakeTime()
    )
    await coordinator.async_restore_written()
    assert coordinator._written_store is None
    assert not [key for key in hass_storage if key.endswith(".written")]


async def test_static_value_entity_never_reads_and_writes_fc16(hass, monkeypatch):
    # a write-only command register: shown from static_value, never read, written via FC16
    client = FakeClient({})
    defn = EntityDef(
        key="power_control", platform="select", address=124,
        value_map={0: "Disabled", 1: "Enabled"},
        static_value="Disabled", write_multiple=True, ha={},
    )
    coordinator = await make_coordinator(
        hass, make_device(defn), client, monkeypatch, FakeTime()
    )
    await coordinator.async_refresh()
    assert coordinator.data["power_control"] == "Disabled"  # seeded value
    assert client.reads == []  # its register is never read
    await coordinator.async_write(defn, "Enabled")
    assert client.written == [(124, [1])]  # encoded through the map
    assert client.write_multiple_flags == [True]  # forced FC16
    assert coordinator.data["power_control"] == "Enabled"  # optimistic update


async def test_button_list_write_value_writes_consecutive_fc16(hass, monkeypatch):
    client = FakeClient()
    btn = EntityDef(
        key="sync", platform="button", table="holding", address=10,
        write_value=(1, "{{ 2 + 3 }}", "{{ -300 }}"), ha={},
    )
    coordinator = await make_coordinator(hass, make_device(btn), client, monkeypatch, FakeTime())
    await coordinator.async_write(btn, btn.write_value)
    # number, rendered template, and a negative (two's-complement) -> consecutive words
    assert client.written == [(10, [1, 5, 65236])]
    assert client.write_multiple_flags == [True]  # FC16


async def test_button_list_write_value_renders_over_current_values(hass, monkeypatch):
    client = FakeClient({0: 7})
    src = sensor("src", 0)
    btn = EntityDef(
        key="echo", platform="button", table="holding", address=20,
        write_value=("{{ src }}", "{{ src * 2 }}"), ha={},
    )
    coordinator = await make_coordinator(
        hass, make_device(src, btn), client, monkeypatch, FakeTime()
    )
    await coordinator.async_refresh()  # decode src -> 7
    await coordinator.async_write(btn, btn.write_value)
    assert client.written == [(20, [7, 14])]  # refresh reads only; the write is the sole entry


async def test_button_list_write_value_non_numeric_raises(hass, monkeypatch):
    from homeassistant.exceptions import HomeAssistantError

    client = FakeClient()
    btn = EntityDef(
        key="bad", platform="button", table="holding", address=0,
        write_value=("{{ 'x' }}",), ha={},
    )
    coordinator = await make_coordinator(hass, make_device(btn), client, monkeypatch, FakeTime())
    with pytest.raises(HomeAssistantError):
        await coordinator.async_write(btn, btn.write_value)
    assert client.written == []  # nothing written when a value can't render


async def test_button_single_template_write_value_through_codec(hass, monkeypatch):
    client = FakeClient()
    btn = EntityDef(
        key="set_hour", platform="button", table="holding", address=5,
        write_value="{{ 3 + 4 }}", ha={},
    )
    coordinator = await make_coordinator(hass, make_device(btn), client, monkeypatch, FakeTime())
    await coordinator.async_write(btn, btn.write_value)
    assert client.written == [(5, [7])]
    assert client.write_multiple_flags == [False]  # single register -> FC06


async def test_button_single_template_respects_type(hass, monkeypatch):
    client = FakeClient()
    btn = EntityDef(
        key="big", platform="button", table="holding", address=0,
        type="int32", count=2, write_value="{{ 70000 }}", ha={},
    )
    coordinator = await make_coordinator(hass, make_device(btn), client, monkeypatch, FakeTime())
    await coordinator.async_write(btn, btn.write_value)
    assert client.written == [(0, [1, 4464])]  # 70000 spans two registers via the codec


async def test_button_single_template_render_failure_raises(hass, monkeypatch):
    from homeassistant.exceptions import HomeAssistantError

    client = FakeClient()
    btn = EntityDef(
        key="x", platform="button", table="holding", address=0,
        write_value="{{ 1 / 0 }}", ha={},
    )
    coordinator = await make_coordinator(hass, make_device(btn), client, monkeypatch, FakeTime())
    with pytest.raises(HomeAssistantError):
        await coordinator.async_write(btn, btn.write_value)
    assert client.written == []


async def test_rtc_local_template_renders_to_valid_registers(hass, monkeypatch):
    # the exact templates the SolaX converter emits for the hybrid's Sync RTC button
    client = FakeClient()
    btn = EntityDef(
        key="sync_rtc", platform="button", table="holding", address=0,
        write_value=(
            "{{ now().second }}", "{{ now().minute }}", "{{ now().hour }}",
            "{{ now().day }}", "{{ now().month }}", "{{ now().year % 100 }}",
        ), ha={},
    )
    coordinator = await make_coordinator(hass, make_device(btn), client, monkeypatch, FakeTime())
    await coordinator.async_write(btn, btn.write_value)
    [(addr, words)] = client.written  # exactly one write; unpack without indexing
    assert addr == 0 and len(words) == 6
    sec, minute, hour, day, month, yy = words
    assert 0 <= sec < 60 and 0 <= minute < 60 and 0 <= hour < 24
    assert 1 <= day <= 31 and 1 <= month <= 12 and 0 <= yy < 100


async def test_rtc_utc_tz_template_renders_to_valid_registers(hass, monkeypatch):
    # the EV-charger form: UTC offset (two's-complement minutes) followed by UTC time
    client = FakeClient()
    btn = EntityDef(
        key="sync_rtc", platform="button", table="holding", address=0x61D,
        write_value=(
            "{{ ((now().utcoffset().total_seconds() // 60) | int) % 65536 }}",
            "{{ utcnow().second }}", "{{ utcnow().minute }}", "{{ utcnow().hour }}",
            "{{ utcnow().day }}", "{{ utcnow().month }}", "{{ utcnow().year % 100 }}",
        ), ha={},
    )
    coordinator = await make_coordinator(hass, make_device(btn), client, monkeypatch, FakeTime())
    await coordinator.async_write(btn, btn.write_value)
    [(addr, words)] = client.written  # exactly one write; unpack without indexing
    assert addr == 0x61D and len(words) == 7
    assert all(0 <= w <= 0xFFFF for w in words)  # tz offset wraps into a valid uint16


async def test_optimistic_default_reads_with_fallback(hass, monkeypatch):
    # optimistic_default DOES read the register, but an undecodable value falls back
    # to the default so the control stays usable
    defn = EntityDef(
        key="mode", platform="select", address=50,
        value_map={0: "Off", 1: "On"}, optimistic_default="Off", ha={},
    )
    bad = await make_coordinator(hass, make_device(defn), FakeClient({50: 99}), monkeypatch, FakeTime())
    await bad.async_refresh()
    assert bad.client.reads  # unlike static_value, the register is read
    assert bad.data["mode"] == "Off"  # 99 is not in the map -> fallback

    good = await make_coordinator(hass, make_device(defn), FakeClient({50: 1}), monkeypatch, FakeTime())
    await good.async_refresh()
    assert good.data["mode"] == "On"  # a decodable value is shown as itself


async def test_time_entity_reads_and_writes(hass, monkeypatch):
    from datetime import time

    client = FakeClient({104: 3102})  # 12:30 packed as 12*256 + 30
    defn = EntityDef(key="charge_start", platform="time", address=104, type="time", ha={})
    coordinator = await make_coordinator(
        hass, make_device(defn), client, monkeypatch, FakeTime()
    )
    await coordinator.async_refresh()
    assert coordinator.data["charge_start"] == time(12, 30)
    await coordinator.async_write(defn, time(6, 15))
    assert client.written == [(104, [(6 << 8) | 15])]  # 6*256 + 15
    assert coordinator.data["charge_start"] == time(6, 15)  # confirmed by read-back


async def test_two_register_time_reads_and_writes(hass, monkeypatch):
    from datetime import time

    # SolaX EV charger form: hour at 0x634, minute at 0x635
    client = FakeClient({0x634: 12, 0x635: 30})
    defn = EntityDef(
        key="boost_start", platform="time", address=0x634, type="time", count=2, ha={}
    )
    coordinator = await make_coordinator(
        hass, make_device(defn), client, monkeypatch, FakeTime()
    )
    await coordinator.async_refresh()
    assert coordinator.data["boost_start"] == time(12, 30)
    assert client.reads == [Span("holding", 0x634, 2)]  # both registers, one block
    await coordinator.async_write(defn, time(6, 15))
    assert client.written == [(0x634, [6, 15])]  # hour then minute, consecutive registers
    assert coordinator.data["boost_start"] == time(6, 15)  # confirmed by read-back


async def test_failing_template_is_logged_once(hass, monkeypatch, caplog):
    client = FakeClient({0: 5})
    coordinator = await make_coordinator(
        hass, make_device(sensor("a", 0)), client, monkeypatch, FakeTime()
    )
    broken = "{{ a / 0 }}"
    assert coordinator.render(broken) is None  # nothing read yet: a is missing
    assert not [r for r in caplog.records if r.levelname == "WARNING"]

    await coordinator.async_refresh()
    assert coordinator.render(broken) is None
    assert coordinator.render(broken) is None
    assert coordinator.render("{{ a * 2 }}") == 10
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert "'{{ a / 0 }}'" in message and "test.yaml" in message and "division" in message


async def test_nothing_due_returns_cache(hass, monkeypatch):
    faketime = FakeTime()
    client = FakeClient({0: 5})
    device = make_device(sensor("a", 0))
    coordinator = await make_coordinator(hass, device, client, monkeypatch, faketime)
    await coordinator.async_refresh()
    client.reads.clear()

    await coordinator.async_refresh()  # nothing due yet
    assert client.reads == []
    assert coordinator.data == {"a": 5}


async def test_all_reads_fail_raises(hass, monkeypatch):
    client = FakeClient()
    client.fail_addresses = {0}
    device = make_device(sensor("a", 0))
    coordinator = await make_coordinator(hass, device, client, monkeypatch, FakeTime())

    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert coordinator.last_exception.translation_key == "device_no_answer"


async def test_partial_fallback_learns_no_holes(hass, monkeypatch):
    client = FakeClient({0: 1, 6: 2})
    client.fail_addresses = {6}  # a real entity address fails, not a bridge
    device = make_device(sensor("a", 0), sensor("b", 6))
    coordinator = await make_coordinator(hass, device, client, monkeypatch, FakeTime())

    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert coordinator.data == {"a": 1, "b": None}
    assert coordinator.holes == set()


async def test_write_cannot_connect_raises(hass, monkeypatch):
    from homeassistant.exceptions import HomeAssistantError

    client = FakeClient({0: 1})
    defn = EntityDef(
        key="x",
        platform="number",
        address=0,
        ha={"native_min_value": 0, "native_max_value": 10},
    )
    device = make_device(defn)
    coordinator = await make_coordinator(hass, device, client, monkeypatch, FakeTime())
    await coordinator.async_refresh()

    client.connected_ok = False
    with pytest.raises(HomeAssistantError, match="Cannot connect"):
        await coordinator.async_write(defn, 5)


async def test_write_taken_by_the_device_but_not_readable_back_is_no_error(
    hass, monkeypatch, caplog
):
    client = FakeClient({0: 1})
    defn = EntityDef(
        key="x",
        platform="number",
        address=0,
        ha={"native_min_value": 0, "native_max_value": 100},
    )
    device = make_device(defn)
    coordinator = await make_coordinator(hass, device, client, monkeypatch, FakeTime())
    await coordinator.async_refresh()

    client.fail_addresses = {0}  # the device takes the write but answers no read
    await coordinator.async_write(defn, 42)  # no error: the write went through
    assert client.written == [(0, [42])]
    assert coordinator.data["x"] == 42  # shown as written until the next poll
    assert coordinator.failed_read_total == 1  # the failed read-back still counts
    assert "written but could not be read back" in caplog.text


async def test_undecodable_value_becomes_none(hass, monkeypatch):
    client = FakeClient({0: 1})
    # count contradicts the type width; decode raises and the value is None
    device = make_device(sensor("broken", 0, type="float32", count=1))
    coordinator = await make_coordinator(hass, device, client, monkeypatch, FakeTime())

    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert coordinator.data["broken"] is None


# --- regressions: failed-read handling, retry cadence, write-time closure ----


async def test_failed_chunk_of_wide_span_does_not_mix_generations(hass, monkeypatch):
    # A string wider than max_read is read in chunks. When one chunk fails, the
    # value must go unavailable — not decode half-new, half-stale words.
    client = FakeClient(dict.fromkeys(range(100, 106), 16705))  # "AA" x 6
    device = make_device(
        sensor("serial", 100, type="string", count=6),
        max_read=4,  # -> chunks [100..104) + [104..106)
    )
    ft = FakeTime()
    coordinator = await make_coordinator(hass, device, client, monkeypatch, ft)
    await coordinator.async_refresh()
    assert coordinator.data["serial"] == "AAAAAAAAAAAA"

    client.values = dict.fromkeys((("holding", a) for a in range(100, 106)), 16962)  # now "BB" x 6
    client.fail_addresses = {104}  # second chunk fails this cycle
    ft.now += 60
    await coordinator.async_refresh()
    assert coordinator.last_update_success  # chunk 1 still answered
    assert coordinator.data["serial"] is None  # not "BBBBBBBBAAAA"


async def test_failed_read_gets_one_quick_retry(hass, monkeypatch):
    client = FakeClient({0: 5, 100: 7})
    device = make_device(sensor("fast", 0), sensor("slow", 100, scan_interval=3600))
    ft = FakeTime()
    coordinator = await make_coordinator(hass, device, client, monkeypatch, ft)
    client.fail_addresses = {100}
    await coordinator.async_refresh()
    assert coordinator.data["slow"] is None

    # retried on the next tick, not after its full hour-long interval
    client.fail_addresses = set()
    ft.now += 30
    await coordinator.async_refresh()
    assert coordinator.data["slow"] == 7


async def test_failed_read_backs_off_to_cadence_after_one_retry(hass, monkeypatch):
    client = FakeClient({0: 5, 100: 7})
    device = make_device(sensor("fast", 0), sensor("slow", 100, scan_interval=3600))
    ft = FakeTime()
    coordinator = await make_coordinator(hass, device, client, monkeypatch, ft)
    client.fail_addresses = {100}
    await coordinator.async_refresh()  # initial failure
    ft.now += 30
    await coordinator.async_refresh()  # the one quick retry fails too

    client.fail_addresses = set()
    ft.now += 30
    await coordinator.async_refresh()  # no third quick retry: waits out the hour
    assert coordinator.data["slow"] is None
    slow_reads = [s for s in client.reads if s.start == 100]
    assert len(slow_reads) == 2  # initial + one retry only

    ft.now += 3600
    await coordinator.async_refresh()
    assert coordinator.data["slow"] == 7


async def test_write_time_template_sources_stay_polled(hass, monkeypatch):
    # Button write_value templates and action 'by:' selectors render over the
    # current values at write time; their internal sources must stay in the
    # read plan even though nothing displays them.
    client = FakeClient({50: 1, 60: 2, 70: 3})
    device = make_device(
        EntityDef(key="rtc_seed", platform="internal", address=50),
        EntityDef(key="mode_raw", platform="internal", address=60),
        EntityDef(
            key="sync", platform="button", address=10,
            write_value=("{{ rtc_seed + 1 }}",),
        ),
        EntityDef(key="target", platform="number", address=70),
        templates=(
            TemplateDef(
                key="setpoint",
                platform="number",
                config={
                    "state": "{{ target }}",
                    "set_value": SwitchTarget(
                        selector="{{ mode_raw }}",
                        cases={"2": WriteTarget(entity="target")},
                    ),
                },
            ),
        ),
    )
    coordinator = await make_coordinator(hass, device, client, monkeypatch, FakeTime())
    assert coordinator.read_entity_count == 3  # rtc_seed, mode_raw, target
    await coordinator.async_refresh()
    read_addrs = {a for span in client.reads for a in range(span.start, span.end)}
    assert {50, 60, 70} <= read_addrs


async def test_a_register_an_action_template_reads_stays_polled(hass, monkeypatch):
    client = FakeClient({60: 2, 61: 3, 70: 3})
    device = make_device(
        EntityDef(key="exponent", platform="internal", address=60),
        EntityDef(key="other", platform="internal", address=61),
        EntityDef(key="unused", platform="internal", address=62),
        EntityDef(key="target", platform="internal", address=70),
        templates=(
            TemplateDef(
                key="setpoint",
                platform="number",
                config={
                    "state": "{{ 1 }}",
                    "set_value": WriteTarget(entity="target", template="{{ value / exponent }}"),
                },
            ),
            TemplateDef(
                key="second",
                platform="number",
                config={
                    "state": "{{ 1 }}",
                    "set_value": SwitchTarget(
                        selector="{{ 1 }}",
                        cases={"1": WriteTarget(entity="target", template="{{ value + other }}")},
                    ),
                },
            ),
        ),
    )
    coordinator = await make_coordinator(hass, device, client, monkeypatch, FakeTime())
    await coordinator.async_refresh()
    read_addrs = {a for span in client.reads for a in range(span.start, span.end)}
    assert {60, 61} <= read_addrs
    assert 62 not in read_addrs


async def test_unchanged_data_skips_listener_updates(hass, monkeypatch):
    client = FakeClient({0: 5})
    device = make_device(sensor("a", 0))
    ft = FakeTime()
    coordinator = await make_coordinator(hass, device, client, monkeypatch, ft)
    calls: list[int] = []
    unsub = coordinator.async_add_listener(lambda: calls.append(1))

    await coordinator.async_refresh()
    first = len(calls)
    ft.now += 60
    await coordinator.async_refresh()  # identical values -> no state churn
    assert len(calls) == first
    client.values[("holding", 0)] = 6
    ft.now += 60
    await coordinator.async_refresh()
    assert len(calls) == first + 1
    unsub()


async def test_write_between_blocks_not_clobbered_by_refresh(hass, monkeypatch):
    # The client lock is per block, so a write can land between two reads of a
    # running refresh. Its confirmed value must survive when the refresh
    # publishes its result (the written entity is not due this cycle).
    client = FakeClient({0: 1, 100: 2, 200: 7})
    gate = asyncio.Event()
    orig = client.read_block

    async def gated(device_id, span):
        if span.start == 0 and not gate.is_set():
            await gate.wait()
        return await orig(device_id, span)

    client.read_block = gated
    device = make_device(
        sensor("a", 0),
        sensor("b", 100),
        EntityDef(key="setpoint", platform="number", address=200, scan_interval=3600),
    )
    ft = FakeTime()
    coordinator = await make_coordinator(hass, device, client, monkeypatch, ft)
    gate.set()
    await coordinator.async_refresh()
    assert coordinator.data["setpoint"] == 7

    gate.clear()
    ft.now += 30  # only a and b due; setpoint would wait an hour
    refresh = hass.async_create_task(coordinator.async_refresh())
    await asyncio.sleep(0)  # refresh now holds the lock, parked in block 1
    write = hass.async_create_task(
        coordinator.async_write(coordinator.entity_defs["setpoint"], 5)
    )
    await asyncio.sleep(0)  # the write queues on the client lock
    gate.set()  # block 1 completes; the write slots in before block 2
    await write
    await refresh
    assert coordinator.data["setpoint"] == 5  # not reverted to 7


# --- read-failure health tracking --------------------------------------------


async def test_read_failures_counted_and_window_expires(hass, monkeypatch):
    ft = FakeTime()
    client = FakeClient({0: 5, 100: 7})
    device = make_device(sensor("good", 0), sensor("bad", 100))
    coordinator = await make_coordinator(hass, device, client, monkeypatch, ft)

    client.fail_addresses = {100}
    await coordinator.async_refresh()  # bad fails
    assert coordinator.failed_read_total == 1
    assert coordinator.read_failures_in_window == 1
    assert coordinator.failed_reads_by_key == {"bad": 1}

    ft.now += 30
    await coordinator.async_refresh()  # the quick retry fails too
    assert coordinator.failed_read_total == 2
    assert coordinator.read_failures_in_window == 2
    assert coordinator.failed_reads_by_key == {"bad": 2}

    client.fail_addresses = set()
    ft.now += 301  # everything recovers and the window drains
    await coordinator.async_refresh()
    assert coordinator.data["bad"] == 7
    assert coordinator.read_failures_in_window == 0
    assert coordinator.failed_read_total == 2  # the total never decreases
    assert coordinator.failed_reads_by_key == {"bad": 2}  # neither do the per-key counts


async def test_connect_failure_counts_as_read_failure(hass, monkeypatch):
    client = FakeClient({0: 5})
    client.connected_ok = False
    device = make_device(sensor("a", 0))
    coordinator = await make_coordinator(hass, device, client, monkeypatch, FakeTime())
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert coordinator.failed_read_total == 1
    assert coordinator.read_failures_in_window == 1
    assert coordinator.failed_reads_by_key == {}  # no register was at fault


async def test_bridge_learning_is_not_a_read_failure(hass, monkeypatch):
    # A bridged block that fails once, whose spans then all read fine, only
    # teaches the planner a hole — the device is healthy.
    client = FakeClient({0: 1, 4: 2})
    client.fail_addresses = {2}  # the bridged filler address is unreadable
    device = make_device(sensor("a", 0), sensor("b", 4), max_gap=8)
    coordinator = await make_coordinator(hass, device, client, monkeypatch, FakeTime())
    await coordinator.async_refresh()
    assert coordinator.data == {"a": 1, "b": 2}  # recovered via sub-reads
    assert coordinator.failed_read_total == 0
    assert coordinator.read_failures_in_window == 0
    assert coordinator.failed_reads_by_key == {}


async def test_failure_attributed_to_the_entity_at_the_bad_register(hass, monkeypatch):
    # A merged block fails because one entity's own register is unreadable: the
    # neighbour recovers via its sub-read and only the culprit is attributed.
    client = FakeClient({0: 1, 4: 2})
    client.fail_addresses = {4}  # b's own register, not bridged filler
    device = make_device(sensor("a", 0), sensor("b", 4), max_gap=8)
    coordinator = await make_coordinator(hass, device, client, monkeypatch, FakeTime())
    await coordinator.async_refresh()
    assert coordinator.data["a"] == 1
    assert coordinator.data["b"] is None
    assert coordinator.failed_read_total == 1
    assert coordinator.failed_reads_by_key == {"b": 1}


async def test_read_health_entities(hass, monkeypatch):
    from custom_components.modbus_connect.binary_sensor import (
        ModbusConnectReadHealthBinarySensor,
    )
    from custom_components.modbus_connect.sensor import ModbusConnectFailedReadsSensor

    ft = FakeTime()
    client = FakeClient({0: 1})
    device = make_device(sensor("a", 0))
    coordinator = await make_coordinator(hass, device, client, monkeypatch, ft)
    problem = ModbusConnectReadHealthBinarySensor(coordinator)
    counter = ModbusConnectFailedReadsSensor(coordinator)

    await coordinator.async_refresh()
    assert problem.is_on is False
    assert counter.native_value == 0

    client.fail_addresses = {0}
    ft.now += 30
    await coordinator.async_refresh()
    assert problem.is_on is True
    assert problem.extra_state_attributes == {
        "failed_reads_last_5_min": 1,
        "failed_reads_total": 1,
    }
    assert counter.native_value == 1

    client.fail_addresses = set()
    ft.now += 301  # window drains after recovery
    await coordinator.async_refresh()
    assert problem.is_on is False
    assert counter.native_value == 1


# --- a refresh against a device that is offline -----------------------------------


def _spread(n: int = 8) -> list[EntityDef]:
    """Sensors far apart: one block each."""
    return [sensor(f"s{i}", i * 100) for i in range(n)]


async def _alive_coordinator(hass, monkeypatch, client, ft, entities):
    coordinator = await make_coordinator(hass, make_device(*entities), client, monkeypatch, ft)
    for _ in range(2):  # two answers make every register known alive
        await coordinator.async_refresh()
        ft.now += 30
    assert coordinator.alive == {e.key for e in entities}
    client.reads.clear()
    return coordinator


async def test_offline_device_is_not_asked_for_every_block(hass, monkeypatch):
    ft = FakeTime()
    client = FakeClient()
    coordinator = await _alive_coordinator(hass, monkeypatch, client, ft, _spread())

    client.fail_addresses = set(range(800))
    client.no_answer = True
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert coordinator.last_exception.translation_key == "device_no_answer"
    # three silent blocks, one known-alive register asked, the other five blocks not sent
    assert client.reads == [Span("holding", a, 1) for a in (0, 100, 200, 300)]
    assert coordinator.last_read_count == 4
    assert coordinator.failed_read_total == 3
    assert coordinator.quarantined == {}

    client.fail_addresses = set()  # back again: everything is read
    client.reads.clear()
    ft.now += 600
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert len(client.reads) == 8


async def test_silent_addresses_of_a_device_that_answers_do_not_stop_the_refresh(
    hass, monkeypatch
):
    ft = FakeTime()
    client = FakeClient()
    coordinator = await _alive_coordinator(hass, monkeypatch, client, ft, _spread())

    client.fail_addresses = {0, 100, 200}  # these time out, the device is there
    client.no_answer = True
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    # all eight blocks, plus the one known-alive register asked after the third silence
    assert sorted(client.reads) == sorted(
        [Span("holding", a, 1) for a in range(0, 800, 100)] + [Span("holding", 300, 1)]
    )
    assert coordinator.last_read_count == 9


async def test_error_answers_never_stop_the_refresh(hass, monkeypatch):
    ft = FakeTime()
    client = FakeClient()
    coordinator = await _alive_coordinator(hass, monkeypatch, client, ft, _spread())

    client.fail_addresses = set(range(800))  # refused, not silent
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert len(client.reads) == 8


async def test_nothing_known_alive_reads_the_refresh_as_planned(hass, monkeypatch):
    client = FakeClient()
    client.fail_addresses = set(range(800))
    client.no_answer = True
    coordinator = await make_coordinator(
        hass, make_device(*_spread()), client, monkeypatch, FakeTime()
    )
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert len(client.reads) == 8


# --- register quarantine ------------------------------------------------------


async def test_persistently_failing_register_is_quarantined(hass, monkeypatch):
    ft = FakeTime()
    client = FakeClient({0: 5, 100: 7})
    device = make_device(sensor("good", 0), sensor("bad", 100))
    coordinator = await make_coordinator(hass, device, client, monkeypatch, ft)

    client.fail_addresses = {100}
    for _ in range(3):  # initial failure, the quick retry, one cadence retry
        await coordinator.async_refresh()
        ft.now += 30
    assert set(coordinator.quarantined) == {"bad"}
    assert coordinator.data == {"good": 5, "bad": None}
    # surfaced on the Repairs page, pointing at the device file
    issue = quarantine_issue(hass, coordinator, "bad")
    assert issue is not None
    assert issue.translation_key == "register_quarantined"
    assert issue.translation_placeholders["span"] == "holding@100+1"
    assert issue.translation_placeholders["filename"] == "test.yaml"
    assert quarantine_issue(hass, coordinator, "good") is None

    client.reads.clear()
    await coordinator.async_refresh()  # bad has left the read plan
    assert client.reads == [Span("holding", 0, 1)]
    assert coordinator.last_update_success


async def test_dead_fast_register_next_to_a_slow_one_is_quarantined(hass, monkeypatch):
    """Cycles in which only the dead register is due are no outage: the device
    still serves the slow one, which is asked instead."""
    ft = FakeTime()
    client = FakeClient({0: 5})
    client.fail_addresses = {100}
    device = make_device(
        sensor("slow", 0, scan_interval=3600), sensor("dead", 100, scan_interval=30)
    )
    coordinator = await make_coordinator(hass, device, client, monkeypatch, ft)

    await coordinator.async_refresh()  # both due: a partial failure
    for _ in range(2):  # only the dead one is due
        ft.now += 30
        client.reads.clear()
        await coordinator.async_refresh()
        assert coordinator.last_update_success
        assert client.reads == [Span("holding", 100, 1), Span("holding", 0, 1)]
        assert coordinator.last_read_count == 2
    assert set(coordinator.quarantined) == {"dead"}
    assert coordinator.data == {"slow": 5, "dead": None}
    assert coordinator.consecutive_failures == 0


async def test_dead_register_and_silent_witness_is_an_outage(hass, monkeypatch):
    ft = FakeTime()
    client = FakeClient({0: 5})
    client.fail_addresses = {100}
    device = make_device(
        sensor("slow", 0, scan_interval=3600), sensor("dead", 100, scan_interval=30)
    )
    coordinator = await make_coordinator(hass, device, client, monkeypatch, ft)
    await coordinator.async_refresh()

    client.fail_addresses = {0, 100}  # the device is gone
    for _ in range(4):
        ft.now += 30
        await coordinator.async_refresh()
        assert not coordinator.last_update_success
    assert coordinator.quarantined == {}
    assert coordinator.data == {"slow": 5, "dead": None}  # the last good data stands


async def test_silent_alive_register_is_an_outage_without_a_witness_read(hass, monkeypatch):
    ft = FakeTime()
    client = FakeClient({0: 5, 100: 7})
    device = make_device(
        sensor("slow", 0, scan_interval=3600), sensor("fast", 100, scan_interval=30)
    )
    coordinator = await make_coordinator(hass, device, client, monkeypatch, ft)
    for _ in range(2):  # fast is known alive after two answers
        await coordinator.async_refresh()
        ft.now += 30
    assert "fast" in coordinator.alive

    client.fail_addresses = {100}
    client.reads.clear()
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert client.reads == [Span("holding", 100, 1)]


async def test_illegal_address_answer_quarantines_immediately(hass, monkeypatch):
    client = FakeClient({0: 5})
    client.fail_addresses = {100}
    client.illegal = True  # the device explicitly refuses the address
    device = make_device(sensor("good", 0), sensor("bad", 100))
    coordinator = await make_coordinator(hass, device, client, monkeypatch, FakeTime())

    await coordinator.async_refresh()
    assert set(coordinator.quarantined) == {"bad"}
    assert coordinator.failed_reads_by_key == {"bad": 1}


async def test_quarantined_register_reprobes_and_recovers(hass, monkeypatch):
    ft = FakeTime()
    client = FakeClient({0: 5, 100: 7})
    client.fail_addresses = {100}
    client.illegal = True
    device = make_device(sensor("good", 0), sensor("bad", 100))
    coordinator = await make_coordinator(hass, device, client, monkeypatch, ft)
    await coordinator.async_refresh()
    assert coordinator.quarantine_status == {"bad": 600}

    ft.now += 630  # past the first probe due time; the health window has drained
    await coordinator.async_refresh()  # the probe fails: quarantine stays
    assert set(coordinator.quarantined) == {"bad"}
    assert coordinator.failed_read_total == 2
    assert coordinator.read_failures_in_window == 0  # probes stay out of the window

    client.fail_addresses = set()
    ft.now += 630
    await coordinator.async_refresh()  # the probe succeeds: quarantine lifts
    assert coordinator.quarantined == {}
    assert coordinator.data["bad"] == 7
    assert quarantine_issue(hass, coordinator, "bad") is None  # resolved itself

    client.reads.clear()
    ft.now += 30
    await coordinator.async_refresh()  # back in the regular plan
    assert Span("holding", 100, 1) in client.reads


async def test_failing_probe_alone_is_not_an_outage(hass, monkeypatch):
    ft = FakeTime()
    client = FakeClient({0: 5, 100: 7})
    client.fail_addresses = {100}
    client.illegal = True
    device = make_device(sensor("slow", 0, scan_interval=3600), sensor("bad", 100))
    coordinator = await make_coordinator(hass, device, client, monkeypatch, ft)
    await coordinator.async_refresh()
    assert set(coordinator.quarantined) == {"bad"}

    client.reads.clear()
    ft.now += 630  # only the probe is due; slow waits out its hour
    await coordinator.async_refresh()
    assert client.reads == [Span("holding", 100, 1)]  # the probe alone
    assert coordinator.last_update_success  # a failing probe is no outage


async def test_known_alive_register_is_never_quarantined(hass, monkeypatch):
    ft = FakeTime()
    client = FakeClient({0: 5, 100: 7})
    device = make_device(sensor("good", 0), sensor("flaky", 100))
    coordinator = await make_coordinator(hass, device, client, monkeypatch, ft)
    for _ in range(2):  # answered twice in a row: known alive
        await coordinator.async_refresh()
        ft.now += 30
    assert coordinator.alive == {"good", "flaky"}
    assert coordinator.not_yet_alive == []

    # the device reboots: it refuses the register outright, then times out on
    # it for several polls — neither may quarantine a register it has served
    client.fail_addresses = {100}
    client.illegal = True
    await coordinator.async_refresh()
    ft.now += 30
    client.illegal = False
    for _ in range(4):
        await coordinator.async_refresh()
        ft.now += 30
    assert coordinator.quarantined == {}
    assert coordinator.data == {"good": 5, "flaky": None}
    assert coordinator.failed_reads_by_key == {"flaky": 5}  # still counted

    client.fail_addresses = set()
    client.reads.clear()
    await coordinator.async_refresh()  # still in the plan: no probe wait
    assert Span("holding", 100, 1) in client.reads
    assert coordinator.data == {"good": 5, "flaky": 7}


async def test_one_answer_does_not_make_a_register_alive(hass, monkeypatch):
    ft = FakeTime()
    client = FakeClient({0: 5, 100: 7})
    device = make_device(sensor("good", 0), sensor("new", 100))
    coordinator = await make_coordinator(hass, device, client, monkeypatch, ft)
    await coordinator.async_refresh()  # answered once
    ft.now += 30
    assert coordinator.alive == set()

    client.fail_addresses = {100}
    client.illegal = True  # one refusal still quarantines: not known alive yet
    await coordinator.async_refresh()
    assert set(coordinator.quarantined) == {"new"}
    assert coordinator.alive == {"good"}
    assert coordinator.not_yet_alive == ["new"]


async def test_alive_needs_consecutive_answers(hass, monkeypatch):
    ft = FakeTime()
    client = FakeClient({0: 5, 100: 7})
    device = make_device(sensor("a", 0), sensor("b", 100))
    coordinator = await make_coordinator(hass, device, client, monkeypatch, ft)
    await coordinator.async_refresh()  # b answered once
    ft.now += 30
    client.fail_addresses = {100}
    await coordinator.async_refresh()  # b unread: its run starts over
    ft.now += 30
    client.fail_addresses = set()
    await coordinator.async_refresh()  # b answered once again
    ft.now += 30
    assert coordinator.alive == {"a"}
    await coordinator.async_refresh()  # twice in a row
    assert coordinator.alive == {"a", "b"}


async def test_dead_register_isolated_from_adjacent_neighbour(hass, monkeypatch):
    # a and b are adjacent, so the unbridged fallback merges them straight back
    # into the failed block; only the per-span isolation can save b
    client = FakeClient({0: 1, 1: 2})
    client.fail_addresses = {0}
    device = make_device(sensor("a", 0), sensor("b", 1))
    coordinator = await make_coordinator(hass, device, client, monkeypatch, FakeTime())

    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert coordinator.data == {"a": None, "b": 2}
    assert coordinator.failed_reads_by_key == {"a": 1}  # b is not blamed
    assert client.reads == [
        Span("holding", 0, 2),  # merged read fails
        Span("holding", 0, 1),  # isolated: the dead register
        Span("holding", 1, 1),  # isolated: the healthy neighbour recovers
    ]


async def test_isolation_inside_bridged_fallback(hass, monkeypatch):
    client = FakeClient({0: 1, 1: 2, 6: 3})
    client.fail_addresses = {0}
    device = make_device(sensor("a", 0), sensor("b", 1), sensor("c", 6))
    coordinator = await make_coordinator(hass, device, client, monkeypatch, FakeTime())

    await coordinator.async_refresh()
    assert coordinator.data == {"a": None, "b": 2, "c": 3}
    assert coordinator.failed_reads_by_key == {"a": 1}
    assert coordinator.holes == set()  # a real span failed: nothing learned
    assert client.reads == [
        Span("holding", 0, 7),  # bridged read fails
        Span("holding", 0, 2),  # unbridged a+b still fails
        Span("holding", 0, 1),  # isolated: a is the culprit
        Span("holding", 1, 1),  # isolated: b recovers
        Span("holding", 6, 1),  # c's unbridged read succeeds
    ]


async def test_failure_window_deque_trims_on_write(hass, monkeypatch):
    # the window must stay bounded even if nothing ever reads the health
    # indicator (its entity can be disabled)
    ft = FakeTime()
    client = FakeClient({0: 5, 100: 7})
    device = make_device(sensor("good", 0), sensor("flaky", 100))
    coordinator = await make_coordinator(hass, device, client, monkeypatch, ft)
    for _ in range(4):
        client.fail_addresses = {100}
        await coordinator.async_refresh()  # one failure recorded
        client.fail_addresses = set()
        ft.now += 400  # past the window; the recovery also resets the streak
        await coordinator.async_refresh()
        ft.now += 400
    assert len(coordinator._failure_times) == 1  # older entries trimmed on write


async def test_refresh_callback_fires_every_cycle(hass, monkeypatch):
    """The per-refresh hook fires on every successful refresh — the unchanged
    and the nothing-due cycles included (which never reach the listeners with
    always_update=False) — and the unsubscriber removes it."""
    client = FakeClient({0: 100})
    device = make_device(sensor("p", 0))
    coordinator = await make_coordinator(hass, device, client, monkeypatch, FakeTime())
    seen: list[dict] = []
    unsub = coordinator.async_add_refresh_callback(seen.append)

    await coordinator.async_refresh()          # first read
    await coordinator.async_refresh()          # nothing due yet: early return
    assert [d["p"] for d in seen] == [100, 100]

    unsub()
    await coordinator.async_refresh()
    assert len(seen) == 2


async def test_quarantined_register_is_not_bridged_across(hass, monkeypatch):
    # the device refuses x; once it is quarantined, a and b must not be merged
    # into one block across it — that read would fail on every cycle
    ft = FakeTime()
    client = FakeClient({0: 1, 2: 3})
    client.fail_addresses = {1}
    client.illegal = True
    device = make_device(sensor("a", 0), sensor("x", 1), sensor("b", 2))
    coordinator = await make_coordinator(hass, device, client, monkeypatch, ft)
    await coordinator.async_refresh()
    assert set(coordinator.quarantined) == {"x"}
    assert coordinator.full_refresh_read_count == 2  # a and b, each on its own

    client.reads.clear()
    ft.now += 30
    await coordinator.async_refresh()
    assert client.reads == [Span("holding", 0, 1), Span("holding", 2, 1)]

    # a recovered register rejoins the plan: one bridged block again
    client.fail_addresses = set()
    ft.now += 3600  # past the slow re-probe
    await coordinator.async_refresh()
    assert not coordinator.quarantined
    assert coordinator.full_refresh_read_count == 1
    client.reads.clear()
    ft.now += 30
    await coordinator.async_refresh()
    assert client.reads == [Span("holding", 0, 3)]


async def test_a_refused_bridge_is_learned_with_mixed_intervals(hass, monkeypatch):
    """The entities are alive through the reads without the bridge; that says
    nothing about the address between them, which the device refuses."""
    ft = FakeTime()
    client = FakeClient({0: 1, 5: 2, 10: 3})
    client.fail_addresses = {3}
    client.illegal = True
    device = make_device(
        sensor("a", 0, scan_interval=10),
        sensor("b", 5, scan_interval=20),
        sensor("c", 10, scan_interval=30),
    )
    coordinator = await make_coordinator(hass, device, client, monkeypatch, ft)
    for _ in range(7):
        await coordinator.async_refresh()
        ft.now += 10
    assert ("holding", 3) in coordinator.holes
    client.reads.clear()
    for _ in range(6):
        await coordinator.async_refresh()
        ft.now += 10
    assert not [span for span in client.reads if span.start <= 3 < span.end]
    assert coordinator.data == {"a": 1, "b": 2, "c": 3}


class _WriteBetweenReads(FakeClient):
    """Runs ``write`` once, between the first and the second read of a refresh."""

    write = None

    async def read_block(self, device_id, span):
        values = await super().read_block(device_id, span)
        if self.write is not None:
            write, self.write = self.write, None
            self.task = asyncio.create_task(write())
        await asyncio.sleep(0)  # as the real client: others get their turn
        return values


async def test_write_during_a_refresh_is_not_reverted_by_an_older_read(hass, monkeypatch):
    ft = FakeTime()
    client = _WriteBetweenReads({0: 1, 100: 0})
    setpoint = EntityDef(
        key="setpoint", platform="number", address=300, read_register="{{ readback }}"
    )
    device = make_device(
        sensor("readback", 0, scan_interval=600), setpoint, sensor("other", 100, scan_interval=10)
    )
    coordinator = await make_coordinator(hass, device, client, monkeypatch, ft)
    await coordinator.async_refresh()
    assert coordinator.data["setpoint"] == 1

    async def write():
        await coordinator.async_write(setpoint, 7)
        client.values[("holding", 0)] = 7

    ft.now += 600
    client.write = write
    await coordinator.async_refresh()  # readback is read before the write
    await client.task
    assert client.written == [(300, [7])]
    assert coordinator.data["setpoint"] == 7

    ft.now += 10  # the device's own read-back comes with the next tick
    await coordinator.async_refresh()
    assert coordinator.data["readback"] == 7
    assert coordinator.data["setpoint"] == 7


async def test_a_value_written_and_reset_within_one_refresh_reaches_the_entities(
    hass, monkeypatch
):
    ft = FakeTime()
    client = _WriteBetweenReads({0: 1, 100: 0})
    command = EntityDef(key="command", platform="switch", address=100, scan_interval=10)
    device = make_device(sensor("other", 0, scan_interval=10), command)
    coordinator = await make_coordinator(hass, device, client, monkeypatch, ft)
    await coordinator.async_refresh()
    seen = []
    unsubscribe = coordinator.async_add_listener(lambda: seen.append(coordinator.data["command"]))

    async def write():
        await coordinator.async_write(command, 1)
        client.values[("holding", 100)] = 0  # the device resets the command

    ft.now += 10
    client.write = write
    await coordinator.async_refresh()
    await client.task
    assert client.written == [(100, [1])]
    assert coordinator.data["command"] == 0
    assert seen == [1, 0]

    ft.now += 10  # and an unchanged refresh still tells nobody
    await coordinator.async_refresh()
    assert seen == [1, 0]
    unsubscribe()


async def test_a_read_register_entity_may_name_one_that_comes_later(hass, monkeypatch):
    ft = FakeTime()
    client = FakeClient({0: 1})
    first = EntityDef(key="first", platform="number", address=8, read_register="{{ second }}")
    second = EntityDef(key="second", platform="number", address=9, read_register="{{ x }}")
    device = make_device(first, second, sensor("x", 0))
    coordinator = await make_coordinator(hass, device, client, monkeypatch, ft)
    await coordinator.async_refresh()
    assert (coordinator.data["first"], coordinator.data["second"]) == (1, 1)
    client.values[("holding", 0)] = 2
    ft.now += 30
    await coordinator.async_refresh()
    assert (coordinator.data["first"], coordinator.data["second"]) == (2, 2)
