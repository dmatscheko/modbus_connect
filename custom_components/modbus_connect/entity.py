"""Entity base classes and the EntityDef -> EntityDescription bridge."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from typing import Any

from homeassistant.components.sensor import SensorStateClass
from homeassistant.components.sensor.const import DEVICE_CLASS_STATE_CLASSES
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity import Entity, EntityDescription
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.template import result_as_boolean
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import slugify

from .const import DOMAIN
from .coordinator import ModbusConnectConfigEntry, ModbusConnectCoordinator
from .models import (
    BIT_TABLES,
    TYPE_STRING,
    TYPE_TIME,
    EntityDef,
    SwitchTarget,
    TemplateDef,
    WriteTarget,
    derive_name,
    is_number,
)
from .schema import DESCRIPTION_CLASSES, description_fields


def build_description(
    defn: EntityDef | TemplateDef,
    platform: str | None = None,
    overrides: dict[str, Any] | None = None,
) -> EntityDescription:
    """Build the platform's EntityDescription from the validated ``ha:`` block of
    a register-backed entity or a ``template:`` entry: keep the fields the
    platform's description knows, apply ``overrides``, default the name from the
    key. With ``platform`` set, fields the target platform does not know are
    silently dropped (the duplicate_as_sensor mirrors)."""
    desc_cls = DESCRIPTION_CLASSES[platform or defn.platform]
    values = {k: v for k, v in defn.ha.items() if k in description_fields(desc_cls)}
    values.update(overrides or {})
    values.setdefault("name", derive_name(defn.key))
    return desc_cls(key=defn.key, **values)


def build_mirror_description(defn: EntityDef) -> EntityDescription:
    """A sensor description mirroring a writable entity (duplicate_as_sensor)."""
    name = defn.ha.get("name") or derive_name(defn.key)
    overrides: dict[str, Any] = {"name": f"{name} (sensor)"}
    numeric = (
        defn.type not in (TYPE_STRING, TYPE_TIME)  # a time mirror's state is "HH:MM:SS"
        and defn.table not in BIT_TABLES
        and defn.value_map is None
        and defn.flags is None
    )
    # A setting is a measurement of what is set - where the device class has
    # such a thing: an energy or a volume is a total, and a sensor that states
    # both is refused by Home Assistant's statistics. Those get no state class.
    device_class: Any = defn.ha.get("device_class")
    allowed = DEVICE_CLASS_STATE_CLASSES.get(device_class)
    if numeric and (allowed is None or SensorStateClass.MEASUREMENT in allowed):
        overrides["state_class"] = SensorStateClass.MEASUREMENT
    if defn.ha.get("entity_category") is EntityCategory.CONFIG:
        # Home Assistant refuses to add a sensor categorised as config; the
        # read-only twin of a configuration control is a diagnostic.
        overrides["entity_category"] = EntityCategory.DIAGNOSTIC
    return build_description(defn, platform="sensor", overrides=overrides)


SetupEntry = Callable[[HomeAssistant, ModbusConnectConfigEntry, AddEntitiesCallback], Awaitable[None]]


def platform_setup(
    platform: str,
    entity_cls: Callable[[ModbusConnectCoordinator, EntityDef], Entity] | None = None,
    template_cls: Callable[[ModbusConnectCoordinator, TemplateDef], Entity] | None = None,
    extra: Callable[[ModbusConnectCoordinator], Iterable[Entity]] | None = None,
) -> SetupEntry:
    """A platform module's ``async_setup_entry``: adds the visible register-backed
    entities (``entity_cls``) and template entities (``template_cls``) of
    ``platform``, plus any ``extra`` integration-level entities — the sensor
    mirrors and the Configuration-device controls and diagnostics."""

    async def async_setup_entry(
        hass: HomeAssistant,
        entry: ModbusConnectConfigEntry,
        async_add_entities: AddEntitiesCallback,
    ) -> None:
        coordinator = entry.runtime_data
        entities: list[Entity] = []
        if entity_cls is not None:
            entities += (entity_cls(coordinator, e) for e in coordinator.entities_for(platform))
        if template_cls is not None:
            entities += (template_cls(coordinator, t) for t in coordinator.templates_for(platform))
        if extra is not None:
            entities += extra(coordinator)
        async_add_entities(entities)

    return async_setup_entry


def suggest_entity_id(
    entity: Entity, coordinator: ModbusConnectCoordinator, domain: str, key: str
) -> None:
    """Suggest ``<domain>.<prefix>_<key>`` as the entity id.

    Only applies when the config entry has an entity-id prefix, and only on
    first registration — renames done by the user stick.
    """
    if not coordinator.entity_id_prefix:
        return
    object_id = slugify(f"{coordinator.entity_id_prefix} {key}")
    if object_id:
        entity.entity_id = f"{domain}.{object_id}"


class ModbusConnectMetaEntity(Entity):
    """Base for the Configuration-device entities — the group/config controls
    and the read diagnostics: a stable unique id, the meta device, and the
    entity-id suggestion. ``object_id`` defaults to ``unique_suffix`` — the two
    switches spell them differently (``group_x`` vs ``enable_x_entities``).

    Deliberately not coordinator-bound: the controls never poll, and the
    diagnostics poll on Home Assistant's own cadence so they stay available
    exactly while the coordinator is failing (see each class).
    """

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: ModbusConnectCoordinator,
        *,
        unique_suffix: str,
        domain: str,
        object_id: str | None = None,
    ) -> None:
        self._coordinator = coordinator
        self._attr_unique_id = f"{coordinator.entry_id}_{unique_suffix}"
        self._attr_device_info = coordinator.meta_device_info
        suggest_entity_id(self, coordinator, domain, object_id or unique_suffix)


def resolve_on_off(defn: EntityDef, value: Any) -> bool | None:
    """Shared on/off interpretation for switch and binary_sensor."""
    if value is None:
        return None
    if defn.on_value is not None:
        if value == defn.on_value:
            return True
        if defn.off_value is None or value == defn.off_value:
            return False
        return None
    return bool(value)


def on_off_payload(defn: EntityDef, on: bool) -> Any:
    """Write-side twin of :func:`resolve_on_off`, shared by switch and valve:
    the configured ``on_value``/``off_value`` if any, else a plain boolean on
    bit tables and 1/0 on registers. With ``on_value: 0`` (or ``false``) and no
    ``off_value``, off is the other state: 1 (or true)."""
    configured = defn.on_value if on else defn.off_value
    if configured is not None:
        return configured
    if not on and defn.on_value is not None and not defn.on_value:
        on = True  # zero means on here, so turning off must not write it
    if defn.table in BIT_TABLES:
        return on
    return 1 if on else 0


def clamp_round(value: float, hi: int) -> int:
    """A numeric reading as an integer UI level clamped to ``0..hi`` — a
    cover/fan/valve position (hi=100) or a light brightness (hi=255)."""
    return max(0, min(hi, round(value)))


def closed_from_position(position: int | None) -> bool | None:
    """Closed state derived from a position: closed at 0, unknown when the
    position is unknown. Shared by cover and valve."""
    return None if position is None else position == 0


class ModbusConnectEntity(CoordinatorEntity[ModbusConnectCoordinator]):
    """Base entity: value access, availability, write helper."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: ModbusConnectCoordinator,
        defn: EntityDef,
        description: EntityDescription | None = None,
        *,
        unique_suffix: str = "",
        domain: str | None = None,
    ) -> None:
        super().__init__(coordinator)
        self._defn = defn
        self.entity_description = description or build_description(defn)
        self._attr_unique_id = f"{coordinator.entry_id}_{defn.key}{unique_suffix}"
        self._attr_device_info = coordinator.device_info
        suggest_entity_id(
            self, coordinator, domain or defn.platform, f"{defn.key}{unique_suffix}"
        )

    @property
    def device_value(self) -> Any:
        """The decoded value from the last read, or None.

        Deliberately not named ``value``: NumberEntity defines a final
        ``value`` property (``state`` returns it) that converts
        ``native_value`` into the display unit; shadowing it would bypass
        that conversion.
        """
        data = self.coordinator.data
        return None if data is None else data.get(self._defn.key)

    @property
    def available(self) -> bool:
        if not super().available:
            return False
        if self._defn.platform == "button":
            return True  # buttons do not read
        if self.device_value is not None:
            return True
        # A None value can mean two things. Registers unread (hole,
        # quarantine, failed block): a real outage -> unavailable. Registers
        # answered but the value does not decode or map (a select whose
        # register holds a code outside its options, an unset 24:00 time, a
        # NaN float): the device is fine, the state is merely unknown -- and
        # a writable entity must stay operable so the user can set it.
        return not self.coordinator.missing(self._defn)

    async def _write(self, value: Any) -> None:
        await self.coordinator.async_write(self._defn, value)


class ModbusConnectTemplateEntity(CoordinatorEntity[ModbusConnectCoordinator]):
    """Base for template: entities — re-renders on every device poll.

    The device's entity keys are injected as plain Jinja variables (plus a
    ``values`` dict for keys that are not valid identifiers); all normal Home
    Assistant template functions remain available.
    """

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: ModbusConnectCoordinator,
        tdef: TemplateDef,
    ) -> None:
        super().__init__(coordinator)
        self._tdef = tdef
        self.entity_description = build_description(tdef)
        self._attr_unique_id = f"{coordinator.entry_id}_{tdef.key}"
        self._attr_device_info = coordinator.device_info
        suggest_entity_id(self, coordinator, tdef.platform, tdef.key)

    def render(self, field: str, data: dict[str, Any] | None = None) -> Any:
        """Render one of the configured templates; None if absent or failing.

        ``data`` defaults to the coordinator's current values; the per-refresh
        hook passes the fresh dict explicitly (it runs before the coordinator
        publishes it).
        """
        source = self._tdef.config.get(field)
        if source is None:
            return None
        return self.coordinator.render(source, data)

    def render_number(self, field: str, data: dict[str, Any] | None = None) -> float | None:
        """Render a template that must produce a number."""
        value = self.render(field, data)
        if is_number(value):
            return float(value)
        return None

    def render_bool(self, field: str) -> bool | None:
        """Render a template that must produce an on/off state; None passes through."""
        value = self.render(field)
        return None if value is None else result_as_boolean(value)

    def render_str(self, field: str) -> str | None:
        """Render a template whose value is used as a plain string; None passes through."""
        value = self.render(field)
        return None if value is None else str(value)

    def render_level(self, field: str, hi: int) -> int | None:
        """Render a template as an integer UI level clamped to ``0..hi`` — a
        cover/fan position (hi=100) or a light brightness (hi=255); None when
        the template is absent or yields no number."""
        value = self.render_number(field)
        return None if value is None else clamp_round(value, hi)

    def _action_error(
        self, translation_key: str, message: str, **placeholders: str
    ) -> ServiceValidationError:
        """A translated error for a template action that cannot run."""
        return ServiceValidationError(
            message,
            translation_domain=DOMAIN,
            translation_key=translation_key,
            translation_placeholders={"key": self._tdef.key, **placeholders},
        )

    def _resolve_switch(self, name: str, switch: SwitchTarget) -> WriteTarget:
        """Pick a switch action's target by rendering its selector template."""
        selected = self.coordinator.render(switch.selector)
        target = switch.cases.get(str(selected)) if selected is not None else None
        if target is None:
            raise self._action_error(
                "no_case",
                f"{self._tdef.key}: '{name}' has no case for {selected!r}",
                action=name,
                value=str(selected),
            )
        return target

    def _action_entity(self, name: str) -> str:
        """Key of the entity a configured action writes to right now."""
        target = self._tdef.config[name]
        if isinstance(target, SwitchTarget):
            target = self._resolve_switch(name, target)
        return str(target.entity)

    async def _run_action(self, name: str, value: Any | None = None) -> None:
        """Execute a configured write action.

        A switch action first renders its selector to pick a case. Then: fixed
        actions write their configured value; mapped actions translate the UI
        value through their map; plain actions write the UI value, or what
        their template makes of it — always through the target entity's codec.
        """
        target = self._tdef.config.get(name)
        if target is None:
            raise self._action_error(
                "no_action", f"{self._tdef.key} has no '{name}' action", action=name
            )
        if isinstance(target, SwitchTarget):
            target = self._resolve_switch(name, target)
        if target.value is not None:
            payload: Any = target.value
        elif target.value_map is not None:
            if str(value) not in target.value_map:
                raise self._action_error(
                    "no_mapping",
                    f"{self._tdef.key}: no '{name}' mapping for {value!r}",
                    action=name,
                    value=str(value),
                )
            payload = target.value_map[str(value)]
        elif target.template is not None:
            # e.g. a value scaled by a register: that register is read again
            # right before the write, and if it is missing nothing is written.
            defn = self.coordinator.entity_defs[target.entity]
            if not await self.coordinator.async_write_rendered(
                defn, target.template, {"value": value}
            ):
                raise self._action_error(
                    "no_value",
                    f"{self._tdef.key}: the '{name}' template gave no value for {value!r}",
                    action=name,
                    value=str(value),
                )
            return
        else:
            payload = value
        defn = self.coordinator.entity_defs[target.entity]
        await self.coordinator.async_write(defn, payload)
