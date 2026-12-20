"""Shared test fixtures."""

import pytest


@pytest.fixture
def hass_config_dir(hass_tmp_config_dir: str) -> str:
    """Give every test its own empty Home Assistant config directory.

    The default is one directory shared by all tests (and all runs); a device
    file one test writes into ``<config>/modbus_connect/`` would still be there
    for the next, and tests would pass or fail depending on their order.
    """
    return hass_tmp_config_dir
