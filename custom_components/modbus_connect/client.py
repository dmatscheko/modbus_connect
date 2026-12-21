"""Thin pymodbus wrapper: one shared connection per gateway or serial port,
with block reads.

No Home Assistant imports; the coordinator owns scheduling, backoff and
caching — this module only moves bytes and normalizes errors.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Callable
from typing import Any, ClassVar

from pymodbus import FramerType
from pymodbus.client import AsyncModbusSerialClient, AsyncModbusTcpClient
from pymodbus.exceptions import ConnectionException, ModbusException
from pymodbus.pdu import ExceptionResponse

from .models import BIT_TABLES, TABLE_COIL, TABLE_DISCRETE, TABLE_HOLDING, TABLE_INPUT, Span

_LOGGER = logging.getLogger(__name__)

# pymodbus reconnects on its own after a lost connection unless this delay is
# 0. Every refresh and every write connects when needed (ensure_connected), and
# the two together opened two connections after a drop - one too many for a
# gateway that serves a single client. So the connection is opened here only.
_NO_AUTO_RECONNECT = 0

_ILLEGAL_FUNCTION = 1
_ILLEGAL_DATA_ADDRESS = 2

# The exceptions that mean a transient connection/transport failure — as opposed
# to a protocol error *response*, which comes back as an ExceptionResponse.
_CONN_ERRORS = (TimeoutError, ModbusException, OSError)

# Connection defaults; device files may raise them (device: timeout / retries /
# request_delay). Seconds per request, in-driver retransmits, and enforced
# silence between two transactions.
DEFAULT_TIMEOUT = 2.0
DEFAULT_RETRIES = 1
DEFAULT_REQUEST_DELAY = 0.0

# Serial line defaults (Modbus's own default is 19200 8E1, but nearly every
# real device ships 9600 8N1)
DEFAULT_BAUDRATE = 9600
DEFAULT_BYTESIZE = 8
DEFAULT_PARITY = "N"
DEFAULT_STOPBITS = 1

_InnerClient = AsyncModbusTcpClient | AsyncModbusSerialClient


def _read_funcs(client: _InnerClient) -> dict[str, Callable[..., Any]]:
    """The table → pymodbus read-method map for a client."""
    return {
        TABLE_HOLDING: client.read_holding_registers,
        TABLE_INPUT: client.read_input_registers,
        TABLE_COIL: client.read_coils,
        TABLE_DISCRETE: client.read_discrete_inputs,
    }


def _exception_code(response: Any) -> int | None:
    """The Modbus exception code if ``response`` is an ExceptionResponse, else None."""
    return response.exception_code if isinstance(response, ExceptionResponse) else None


def _serial_client(
    serial_port: str,
    baudrate: int,
    bytesize: int,
    parity: str,
    stopbits: int,
    timeout: float,
    retries: int,
) -> AsyncModbusSerialClient:
    return AsyncModbusSerialClient(
        serial_port,
        framer=FramerType.RTU,
        baudrate=baudrate,
        bytesize=bytesize,
        parity=parity,
        stopbits=stopbits,
        timeout=timeout,
        retries=retries,
        reconnect_delay=_NO_AUTO_RECONNECT,
    )


class ReadError(Exception):
    """A read request failed."""

    def __init__(
        self, message: str, *, illegal_address: bool = False, no_answer: bool = False
    ) -> None:
        super().__init__(message)
        self.illegal_address = illegal_address
        # Nothing came back from the device (a timeout, a lost connection, a
        # gateway saying so) - as opposed to an error the device itself sent.
        self.no_answer = no_answer


class WriteError(Exception):
    """A write request failed."""


async def _connects(client: _InnerClient) -> bool:
    """Open and immediately close a connection — the config flow's reachability probes."""
    try:
        return bool(await client.connect())
    except _CONN_ERRORS:
        return False
    finally:
        client.close()


async def async_probe(host: str, port: int, timeout: float = 5.0) -> bool:
    """Try to open a TCP connection to the gateway (config flow validation)."""
    if (shared := ModbusBlockClient.shared(f"{host}:{port}")) is not None:
        return await shared.probe()
    return await _connects(
        AsyncModbusTcpClient(
            host, port=port, timeout=timeout, retries=0, reconnect_delay=_NO_AUTO_RECONNECT
        )
    )


# The gateway itself reports it could not reach the device: no route to it, or
# the device behind it stayed silent. Both mean "wrong Modbus ID" far more
# often than anything else.
_GATEWAY_EXCEPTIONS = (10, 11)


async def _probe_read(client: _InnerClient, device_id: int, span: Span) -> str | None:
    """Connect and read once; classify the outcome (see async_probe_device)."""
    try:
        try:
            if not await client.connect():
                return "cannot_connect"
        except _CONN_ERRORS:
            return "cannot_connect"
        read = _read_funcs(client)[span.table]
        try:
            response = await read(
                address=span.start, count=span.count, device_id=device_id
            )
        except _CONN_ERRORS:
            return "device_no_answer"
    finally:
        client.close()
    if _exception_code(response) in _GATEWAY_EXCEPTIONS:
        return "device_no_answer"
    return None


async def async_probe_device(
    host: str,
    port: int,
    device_id: int,
    span: Span,
    *,
    framer: str = "socket",
    timeout: float = 5.0,
) -> str | None:
    """Config-flow validation: TCP connect, then one real read from the device.

    Returns None when the device answered — any Modbus response counts, even an
    error response like *illegal data address* proves a device with this ID is
    listening. Returns ``"cannot_connect"`` when no TCP connection came up, and
    ``"device_no_answer"`` when the gateway is reachable but the device stayed
    silent (wrong Modbus ID, or the serial side is down). The returned strings
    are the config flow's error keys.
    """
    if (shared := ModbusBlockClient.shared(f"{host}:{port}", framer)) is not None:
        return await shared.probe_read(device_id, span)
    client = AsyncModbusTcpClient(
        host, port=port, framer=FramerType(framer), timeout=timeout, retries=1,
        reconnect_delay=_NO_AUTO_RECONNECT,
    )
    return await _probe_read(client, device_id, span)


async def async_probe_serial(
    serial_port: str,
    *,
    baudrate: int = DEFAULT_BAUDRATE,
    bytesize: int = DEFAULT_BYTESIZE,
    parity: str = DEFAULT_PARITY,
    stopbits: int = DEFAULT_STOPBITS,
    timeout: float = 5.0,
) -> bool:
    """Try to open the serial port (config flow validation)."""
    line = (baudrate, bytesize, parity, stopbits)
    if (shared := ModbusBlockClient.shared(serial_port, line=line)) is not None:
        return await shared.probe()
    async with ModbusBlockClient.port_released(serial_port):
        return await _connects(_serial_client(serial_port, *line, timeout, 0))


async def async_probe_serial_device(
    serial_port: str,
    device_id: int,
    span: Span,
    *,
    baudrate: int = DEFAULT_BAUDRATE,
    bytesize: int = DEFAULT_BYTESIZE,
    parity: str = DEFAULT_PARITY,
    stopbits: int = DEFAULT_STOPBITS,
    timeout: float = 5.0,
) -> str | None:
    """Serial twin of :func:`async_probe_device`, same return values —
    ``"cannot_connect"`` here means the port could not be opened."""
    line = (baudrate, bytesize, parity, stopbits)
    if (shared := ModbusBlockClient.shared(serial_port, line=line)) is not None:
        return await shared.probe_read(device_id, span)
    async with ModbusBlockClient.port_released(serial_port):
        return await _probe_read(
            _serial_client(serial_port, *line, timeout, 1), device_id, span
        )


async def _read_spans(
    client: _InnerClient, device_id: int, spans: list[Span]
) -> list[list[int] | list[bool] | None]:
    """Connect and read each span once: its values, or None where the read
    failed. Nothing is raised; a connection that does not come up fails them all."""
    values: list[list[int] | list[bool] | None] = []
    try:
        try:
            connected = bool(await client.connect())
        except _CONN_ERRORS:
            connected = False
        read = _read_funcs(client)
        for span in spans:
            if not connected:
                values.append(None)
                continue
            try:
                response = await read[span.table](
                    address=span.start, count=span.count, device_id=device_id
                )
            except _CONN_ERRORS:
                values.append(None)
                continue
            got = None
            if not response.isError():
                got = response.bits if span.table in BIT_TABLES else response.registers
            values.append(list(got[: span.count]) if got and len(got) >= span.count else None)
    finally:
        client.close()
    return values


async def async_read_device(
    host: str,
    port: int,
    device_id: int,
    spans: list[Span],
    *,
    framer: str = "socket",
    timeout: float = 3.0,
) -> list[list[int] | list[bool] | None]:
    """Config-flow check: read a few spans from the device over a connection of
    its own (or the one a loaded entry holds). One result per span: the
    values, or None where the read failed."""
    if (shared := ModbusBlockClient.shared(f"{host}:{port}", framer)) is not None:
        return await shared.read_spans(device_id, spans)
    client = AsyncModbusTcpClient(
        host, port=port, framer=FramerType(framer), timeout=timeout, retries=1,
        reconnect_delay=_NO_AUTO_RECONNECT,
    )
    return await _read_spans(client, device_id, spans)


async def async_read_serial_device(
    serial_port: str,
    device_id: int,
    spans: list[Span],
    *,
    baudrate: int = DEFAULT_BAUDRATE,
    bytesize: int = DEFAULT_BYTESIZE,
    parity: str = DEFAULT_PARITY,
    stopbits: int = DEFAULT_STOPBITS,
    timeout: float = 3.0,
) -> list[list[int] | list[bool] | None]:
    """Serial twin of :func:`async_read_device`."""
    line = (baudrate, bytesize, parity, stopbits)
    if (shared := ModbusBlockClient.shared(serial_port, line=line)) is not None:
        return await shared.read_spans(device_id, spans)
    async with ModbusBlockClient.port_released(serial_port):
        return await _read_spans(
            _serial_client(serial_port, *line, timeout, 1), device_id, spans
        )


class ModbusBlockClient:
    """One shared connection per target — a TCP gateway (host:port) or a local
    serial port — refcounted by config entry."""

    _instances: ClassVar[dict[str, ModbusBlockClient]] = {}
    # Set for good when the last entry lets go: a request that was still waiting
    # must not open the connection again, as nobody would close it.
    _closed = False

    def __init__(
        self,
        key: str,
        inner: _InnerClient,
        framer: str,
        line: tuple[int, int, str, int] | None = None,
    ) -> None:
        self.key = key
        self.target = key  # human-readable in errors: "host:port" or "/dev/tty..."
        self.framer = framer
        self._line = line  # serial only: (baudrate, bytesize, parity, stopbits)
        self.lock = asyncio.Lock()
        self._client = inner
        self._read_funcs = _read_funcs(self._client)
        self._refs: set[str] = set()
        # Per-entry (timeout, retries, request_delay) requests; the effective
        # values are the maxima — see _apply_settings.
        self._settings: dict[str, tuple[float, int, float]] = {}
        self._request_delay = DEFAULT_REQUEST_DELAY
        self._last_io = 0.0  # monotonic end time of the last wire transaction

    # --- instance sharing ------------------------------------------------------

    @classmethod
    def shared(
        cls,
        key: str,
        framer: str | None = None,
        line: tuple[int, int, str, int] | None = None,
    ) -> ModbusBlockClient | None:
        """The connection a loaded entry holds to this gateway or serial port.

        The setup dialog checks a device through it instead of opening a
        connection of its own: a serial port opens once, and many gateways
        serve one client, so a second connection would fail exactly when a
        device is added to a bus that is already in use. With a ``framer`` or
        serial ``line`` settings, only a connection that has them: a check
        through any other would test settings the user did not enter.
        """
        client = cls._instances.get(key)
        if client is None:
            return None
        if framer is not None and client.framer != framer:
            return None
        if line is not None and client._line != line:
            return None
        return client

    @classmethod
    @contextlib.asynccontextmanager
    async def port_released(cls, serial_port: str) -> AsyncIterator[None]:
        """Keep a serial port free for a check with other line settings.

        The connection a loaded entry holds to it is closed and its users wait;
        it opens again with its own settings on their next read or write."""
        client = cls._instances.get(serial_port)
        if client is None:
            yield
            return
        async with client.lock:
            client._client.close()
            yield

    async def probe(self) -> bool:
        """Whether the connection is up (it is opened if not)."""
        async with self.lock:
            return await self.ensure_connected()

    async def probe_read(self, device_id: int, span: Span) -> str | None:
        """One read from a device; the result as :func:`async_probe_device` gives it."""
        async with self.lock:
            if not await self.ensure_connected():
                return "cannot_connect"
            try:
                await self.read_block(device_id, span)
            except ReadError as err:
                return "device_no_answer" if err.no_answer else None
        return None

    async def read_spans(
        self, device_id: int, spans: list[Span]
    ) -> list[list[int] | list[bool] | None]:
        """Each span's values, or None where the read failed; the lock is
        taken per read so the polling of the loaded entries goes on."""
        values: list[list[int] | list[bool] | None] = []
        for span in spans:
            async with self.lock:
                try:
                    if not await self.ensure_connected():
                        raise ReadError(f"{span}: not connected", no_answer=True)
                    values.append(list(await self.read_block(device_id, span)))
                except ReadError:
                    values.append(None)
        return values

    @classmethod
    def _acquire(
        cls,
        key: str,
        make_inner: Callable[[], _InnerClient],
        framer: str,
        line: tuple[int, int, str, int] | None,
        entry_id: str,
        timeout: float | None,
        retries: int | None,
        request_delay: float | None,
    ) -> ModbusBlockClient:
        """The shared client for ``key``, created on first use.

        One endpoint speaks exactly one framing and line setting, and a second
        connection would not help either (many gateways allow a single client):
        a later entry that asks for different settings gets the existing
        connection and a warning.
        """
        client = cls._instances.get(key)
        if client is None:
            client = cls._instances[key] = cls(key, make_inner(), framer, line=line)
        elif (client.framer, client._line) != (framer, line):
            settings = f"{client.framer} framing"
            if client._line is not None:
                baud, size, par, stop = client._line
                settings += f" at {baud} baud {size}{par}{stop}"
            _LOGGER.warning(
                "%s is already connected with %s; keeping it. All entries sharing "
                "a gateway or port must use the same framing and line settings",
                client.target,
                settings,
            )
        client._register(entry_id, timeout, retries, request_delay)
        return client

    @classmethod
    def acquire(
        cls,
        host: str,
        port: int,
        entry_id: str,
        *,
        framer: str = "socket",
        timeout: float | None = None,
        retries: int | None = None,
        request_delay: float | None = None,
    ) -> ModbusBlockClient:
        """Get (or create) the shared client for a TCP gateway."""
        return cls._acquire(
            f"{host}:{port}",
            lambda: AsyncModbusTcpClient(
                host,
                port=port,
                framer=FramerType(framer),
                timeout=DEFAULT_TIMEOUT,
                retries=DEFAULT_RETRIES,
                reconnect_delay=_NO_AUTO_RECONNECT,
            ),
            framer, None, entry_id, timeout, retries, request_delay,
        )

    @classmethod
    def acquire_serial(
        cls,
        serial_port: str,
        entry_id: str,
        *,
        baudrate: int = DEFAULT_BAUDRATE,
        bytesize: int = DEFAULT_BYTESIZE,
        parity: str = DEFAULT_PARITY,
        stopbits: int = DEFAULT_STOPBITS,
        timeout: float | None = None,
        retries: int | None = None,
        request_delay: float | None = None,
    ) -> ModbusBlockClient:
        """Get (or create) the shared client for a local serial port."""
        return cls._acquire(
            serial_port,
            lambda: _serial_client(
                serial_port, baudrate, bytesize, parity, stopbits, DEFAULT_TIMEOUT, DEFAULT_RETRIES
            ),
            "rtu", (baudrate, bytesize, parity, stopbits), entry_id, timeout, retries, request_delay,
        )

    def _register(
        self,
        entry_id: str,
        timeout: float | None,
        retries: int | None,
        request_delay: float | None,
    ) -> None:
        self._refs.add(entry_id)
        self._settings[entry_id] = (
            timeout if timeout is not None else DEFAULT_TIMEOUT,
            retries if retries is not None else DEFAULT_RETRIES,
            request_delay if request_delay is not None else DEFAULT_REQUEST_DELAY,
        )
        self._apply_settings()

    def release(self, entry_id: str) -> None:
        """Drop a config entry's reference; close when the last one goes."""
        self._refs.discard(entry_id)
        self._settings.pop(entry_id, None)
        if not self._refs:
            self._instances.pop(self.key, None)
            self._closed = True
            self._client.close()
        else:
            self._apply_settings()  # a released entry no longer pins the maxima

    def _apply_settings(self) -> None:
        """Make the shared connection meet every entry's needs (max wins).

        pymodbus reads both values per request; there is no public setter, so
        this writes the attributes the transaction manager actually consults
        rather than recreating the (shared, possibly in-use) connection. That
        is the manager's own ``comm_params`` — it works on a copy of the
        client's, so writing ``self._client.comm_params`` would change nothing.
        """
        settings = self._settings.values()
        timeout = max((s[0] for s in settings), default=DEFAULT_TIMEOUT)
        retries = max((s[1] for s in settings), default=DEFAULT_RETRIES)
        self._request_delay = max((s[2] for s in settings), default=DEFAULT_REQUEST_DELAY)
        self._client.ctx.comm_params.timeout_connect = timeout
        self._client.ctx.retries = retries

    # --- I/O ---------------------------------------------------------------------

    async def ensure_connected(self) -> bool:
        if self._closed:
            return False
        if self._client.connected:
            return True
        try:
            return bool(await self._client.connect())
        except _CONN_ERRORS:
            return False

    async def _transact(self, func: Any, **kwargs: Any) -> Any:
        """One wire transaction; enforces the configured inter-request silence.

        Serialized by the caller-held lock, so waiting here delays every
        queued transaction — which is the point: picky RS-485 gateways need
        the bus quiet between any two frames, including retries of ours.
        """
        if self._closed:  # pymodbus would connect on its own
            raise ConnectionException("the connection was closed")
        if self._request_delay > 0:
            wait = self._last_io + self._request_delay - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
        try:
            return await func(**kwargs)
        except ModbusException:
            # pymodbus turns a cancellation of the waiting task into a failed
            # request ("Request cancelled outside library"). The task is still
            # being cancelled (an unloading entry, a shutdown): end it, rather
            # than report a device failure and carry on with the next read.
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise asyncio.CancelledError from None
            raise
        finally:
            self._last_io = time.monotonic()
            if self._closed:  # released meanwhile: a retry may have reconnected
                self._client.close()

    async def read_block(self, device_id: int, span: Span) -> list[int] | list[bool]:
        """Read one planned block; caller holds ``self.lock``."""
        try:
            response = await self._transact(
                self._read_funcs[span.table],
                address=span.start,
                count=span.count,
                device_id=device_id,
            )
        except _CONN_ERRORS as exc:
            raise ReadError(f"{span}: {exc}", no_answer=True) from exc

        if response.isError():
            code = _exception_code(response)
            raise ReadError(
                f"{span}: {response}",
                illegal_address=code == _ILLEGAL_DATA_ADDRESS,
                no_answer=code in _GATEWAY_EXCEPTIONS,
            )

        values: list[int] | list[bool] = (
            response.bits if span.table in BIT_TABLES else response.registers
        )
        if len(values) < span.count:
            raise ReadError(f"{span}: short response ({len(values)} values)")
        # Bit responses are padded to full bytes; trim to what was asked for.
        return values[: span.count]

    async def write_registers(
        self, device_id: int, address: int, words: list[int], *, multiple: bool = False
    ) -> None:
        """Write holding registers; caller holds ``self.lock``.

        Uses FC6 for a single register, FC16 for several — or for one when
        ``multiple`` is set, which some devices require even for a single
        register (SolaX WRITE_MULTISINGLE). A genuine multi-register FC16 that
        the device answers with "illegal function" falls back to
        register-by-register FC6, for devices without FC16. Any other error
        answer (a refused value, a locked or busy device) is reported as it
        is: writing the registers one by one could leave a value half written.
        """
        try:
            if len(words) == 1 and not multiple:
                response = await self._transact(
                    self._client.write_register,
                    address=address,
                    value=words[0],
                    device_id=device_id,
                )
            else:
                response = await self._transact(
                    self._client.write_registers,
                    address=address,
                    values=words,
                    device_id=device_id,
                )
                if len(words) > 1 and _exception_code(response) == _ILLEGAL_FUNCTION:
                    _LOGGER.debug(
                        "FC16 is not supported at %s, retrying as single writes", address
                    )
                    for i, word in enumerate(words):
                        response = await self._transact(
                            self._client.write_register,
                            address=address + i,
                            value=word,
                            device_id=device_id,
                        )
                        if response.isError():
                            break
            if response.isError():
                raise WriteError(f"{Span(TABLE_HOLDING, address, len(words))}: {response}")
        except _CONN_ERRORS as exc:
            raise WriteError(f"{Span(TABLE_HOLDING, address, len(words))}: {exc}") from exc

    async def write_coil(self, device_id: int, address: int, value: bool) -> None:
        """Write one coil; caller holds ``self.lock``."""
        try:
            response = await self._transact(
                self._client.write_coil,
                address=address,
                value=value,
                device_id=device_id,
            )
            if response.isError():
                raise WriteError(f"{Span(TABLE_COIL, address, 1)}: {response}")
        except _CONN_ERRORS as exc:
            raise WriteError(f"{Span(TABLE_COIL, address, 1)}: {exc}") from exc
