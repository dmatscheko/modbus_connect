"""Write function-code selection and fallback in the pymodbus wrapper."""

import asyncio

import pytest
from pymodbus.pdu import ExceptionResponse

from custom_components.modbus_connect.client import ModbusBlockClient, WriteError


class _Resp:
    def __init__(self, error: bool) -> None:
        self._error = error

    def isError(self) -> bool:
        return self._error


class _FakeClient:
    """Records write calls; returns an error response per the configured script."""

    def __init__(
        self, *, fc6_error: bool = False, fc16_error: bool = False, fc16_exception: int = 0
    ) -> None:
        self.calls: list = []
        self._fc6_error = fc6_error
        self._fc16_error = fc16_error
        self._fc16_exception = fc16_exception

    async def write_register(self, address, value, device_id):
        self.calls.append(("fc6", address, value))
        return _Resp(self._fc6_error)

    async def write_registers(self, address, values, device_id):
        self.calls.append(("fc16", address, values))
        if self._fc16_exception:
            return ExceptionResponse(16, self._fc16_exception)
        return _Resp(self._fc16_error)


def _client(fake: _FakeClient) -> ModbusBlockClient:
    client = ModbusBlockClient.__new__(ModbusBlockClient)  # skip real connection setup
    client._client = fake  # type: ignore[attr-defined]
    client._request_delay = 0.0
    client._last_io = 0.0
    return client


async def test_single_register_uses_fc6():
    fake = _FakeClient()
    await _client(fake).write_registers(1, 103, [40])
    assert fake.calls == [("fc6", 103, 40)]  # FC6 for a single register


async def test_single_register_error_surfaces_directly():
    # No FC16 fallback: a device that answers FC6 with an error (e.g. a locked
    # SolaX returning "device failure") gets that error reported as-is, not
    # masked by a second write to a function code it does not implement.
    fake = _FakeClient(fc6_error=True)
    with pytest.raises(WriteError):
        await _client(fake).write_registers(1, 103, [40])
    assert fake.calls == [("fc6", 103, 40)]  # only FC6 was tried


async def test_multi_register_uses_fc16():
    fake = _FakeClient()
    await _client(fake).write_registers(1, 103, [1, 2])
    assert fake.calls == [("fc16", 103, [1, 2])]


async def test_multi_register_falls_back_to_single_writes():
    # devices without multi-register write ("illegal function") get
    # register-by-register FC6
    fake = _FakeClient(fc16_exception=1)
    await _client(fake).write_registers(1, 103, [1, 2])
    assert fake.calls == [("fc16", 103, [1, 2]), ("fc6", 103, 1), ("fc6", 104, 2)]


@pytest.mark.parametrize("exception", [2, 3, 4, 6])
async def test_multi_register_refusal_is_not_split_into_single_writes(exception):
    # a refused value or a busy device: half of a 32-bit value must not be written
    fake = _FakeClient(fc16_exception=exception)
    with pytest.raises(WriteError):
        await _client(fake).write_registers(1, 103, [1, 2])
    assert fake.calls == [("fc16", 103, [1, 2])]


async def test_forced_multiple_single_register_uses_fc16():
    # SolaX WRITE_MULTISINGLE registers need FC16 even for one register
    fake = _FakeClient()
    await _client(fake).write_registers(1, 124, [3], multiple=True)
    assert fake.calls == [("fc16", 124, [3])]


async def test_forced_multiple_does_not_fall_back_to_fc6():
    # a forced single-register FC16 must not silently downgrade to FC6 on error
    fake = _FakeClient(fc16_error=True)
    with pytest.raises(WriteError):
        await _client(fake).write_registers(1, 124, [3], multiple=True)
    assert fake.calls == [("fc16", 124, [3])]


async def test_serial_client_shared_by_path(caplog):
    # constructing the pymodbus serial client never opens the port, so a
    # nonexistent path is fine here
    a = ModbusBlockClient.acquire_serial(
        "/dev/ttyTEST9", "e1", baudrate=19200, parity="E"
    )
    b = ModbusBlockClient.acquire_serial("/dev/ttyTEST9", "e2")  # different line
    try:
        assert b is a
        assert a.target == "/dev/ttyTEST9"
        assert a.framer == "rtu"
        # mismatching line settings keep the first ones, loudly
        assert "line settings" in caplog.text
    finally:
        a.release("e1")
        a.release("e2")
    assert "/dev/ttyTEST9" not in ModbusBlockClient._instances


async def test_serial_and_tcp_clients_are_distinct():
    tcp = ModbusBlockClient.acquire("127.0.0.1", 15020, "e-tcp")
    ser = ModbusBlockClient.acquire_serial("/dev/ttyTEST8", "e-ser")
    try:
        assert tcp is not ser
        assert tcp.target == "127.0.0.1:15020"
        assert ser.target == "/dev/ttyTEST8"
    finally:
        tcp.release("e-tcp")
        ser.release("e-ser")


async def test_serial_checks_go_through_the_port_a_loaded_entry_holds(monkeypatch):
    # a serial port opens once: the dialog must not open it a second time
    from custom_components.modbus_connect import client as client_module
    from custom_components.modbus_connect.client import (
        ReadError,
        async_probe_serial,
        async_probe_serial_device,
        async_read_serial_device,
    )
    from custom_components.modbus_connect.models import Span

    def no_second_handle(*args, **kwargs):
        raise AssertionError("the port was opened a second time")

    shared = ModbusBlockClient.acquire_serial("/dev/ttyTEST8", "e1")
    monkeypatch.setattr(client_module, "_serial_client", no_second_handle)
    answers = {0: [7], 1: ReadError("refused"), 2: ReadError("silent", no_answer=True)}

    async def connected() -> bool:
        return True

    async def read_block(device_id, span):
        answer = answers[span.start]
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(shared, "ensure_connected", connected)
    monkeypatch.setattr(shared, "read_block", read_block)
    try:
        assert await async_probe_serial("/dev/ttyTEST8") is True
        probe = async_probe_serial_device
        assert await probe("/dev/ttyTEST8", 2, Span("holding", 0, 1)) is None
        assert await probe("/dev/ttyTEST8", 2, Span("holding", 1, 1)) is None  # an answer
        assert await probe("/dev/ttyTEST8", 2, Span("holding", 2, 1)) == "device_no_answer"
        spans = [Span("holding", 0, 1), Span("holding", 1, 1)]
        assert await async_read_serial_device("/dev/ttyTEST8", 2, spans) == [[7], None]

        async def down() -> bool:
            return False

        monkeypatch.setattr(shared, "ensure_connected", down)
        assert await async_probe_serial("/dev/ttyTEST8") is False
        assert await probe("/dev/ttyTEST8", 2, Span("holding", 0, 1)) == "cannot_connect"
        assert await async_read_serial_device("/dev/ttyTEST8", 2, spans) == [None, None]
    finally:
        shared.release("e1")


async def test_serial_checks_use_the_settings_that_were_entered(monkeypatch):
    """Other line settings than a loaded entry's are tried on the port itself,
    which that entry's connection leaves free for as long."""
    from unittest.mock import AsyncMock, MagicMock

    from custom_components.modbus_connect import client as client_module
    from custom_components.modbus_connect.client import (
        async_probe_serial,
        async_probe_serial_device,
        async_read_serial_device,
    )
    from custom_components.modbus_connect.models import Span

    is_open: list[int] = []  # the baud rates the port is open with

    def serial_client(port, baudrate, *args):
        inner = MagicMock(connected=False)

        async def connect() -> bool:
            assert not is_open, "the port was opened a second time"
            is_open.append(baudrate)
            inner.connected = True
            return True

        def close() -> None:
            if inner.connected:
                is_open.remove(baudrate)
            inner.connected = False

        async def read(**kwargs):
            if baudrate != 19200:  # what the device speaks
                raise TimeoutError
            return MagicMock(isError=lambda: False, registers=[7])

        inner.connect, inner.close = connect, close
        inner.read_holding_registers = AsyncMock(side_effect=read)
        return inner

    monkeypatch.setattr(client_module, "_serial_client", serial_client)
    port, span = "/dev/ttyTEST9", Span("holding", 0, 1)
    loaded = ModbusBlockClient.acquire_serial(port, "e1", baudrate=9600)
    try:
        assert await loaded.ensure_connected()
        assert await async_probe_serial_device(port, 1, span) == "device_no_answer"
        assert is_open == [9600]  # the same settings: over the open connection
        assert await async_probe_serial_device(port, 1, span, baudrate=19200) is None
        assert await async_read_serial_device(port, 1, [span], baudrate=19200) == [[7]]
        assert await async_probe_serial(port, baudrate=19200) is True
        assert is_open == []
        assert await loaded.ensure_connected()  # and it comes back with its own
        assert is_open == [9600]
    finally:
        loaded.release("e1")


async def test_a_write_that_waited_does_not_reopen_a_released_connection(socket_enabled):
    connections = []

    async def handle(reader, writer):
        connections.append(writer)
        await reader.read()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    client = ModbusBlockClient.acquire("127.0.0.1", port, "entry")
    try:
        await client.lock.acquire()

        async def write():
            async with client.lock:
                connected = await client.ensure_connected()
                with pytest.raises(WriteError):
                    await client.write_registers(1, 0, [1])
                return connected

        waiting = asyncio.create_task(write())
        await asyncio.sleep(0)
        client.release("entry")  # the entry unloads while the write waits
        client.lock.release()
        assert await waiting is False
        assert connections == []
    finally:
        client._client.close()
        server.close()
