"""Repairs: the one issue here that the user settles is a notice to confirm."""

from __future__ import annotations

from homeassistant.components.repairs import ConfirmRepairFlow, RepairsFlow
from homeassistant.core import HomeAssistant


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, str | int | float | None] | None
) -> RepairsFlow:
    """The notice about a copied untested device file: read, confirm, gone."""
    return ConfirmRepairFlow()
