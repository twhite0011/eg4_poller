"""
JBD / Jiabaida BMS driver (Eco-Worthy Cubix, RS485-1 set to HNJD).

Protocol notes -- verified against a real frame from the pack:

  Request:  DD A5 <cmd> 00 <chk_hi> <chk_lo> 77   (read)
            DD 5A <reg> <len> <data...> <chk_hi> <chk_lo> 77   (write)
  Response: DD <cmd> <status> <len> <data...> <chk_hi> <chk_lo> 77

  status 0x00 = OK, 0x80 = error
  All multi-byte values are BIG-endian.

  Checksum is NOT symmetric between request and response -- verified two
  different ways (the response formula against the official protocol
  doc's own worked example; the request formula against
  gitlab.com/bms-tools/bms-tools, an actively-used open-source JBD write
  implementation) after the request-side bug below cost real time
  chasing a phantom "BMS silently refuses all EEPROM writes" mystery:
    response: (0x10000 - (len + sum(data))) & 0xFFFF          -- see checksum()
    request:  (0x10000 - (reg + len + sum(data))) & 0xFFFF    -- see request_checksum()
  The request side needs the register/cmd byte in the sum; the response
  side does not. build_request (reads) got this right for years by pure
  accident: passing `cmd` into a `length`-shaped formula happens to give
  the same number as the correct formula specifically because a read's
  data is always empty (reg + 0 + 0 == reg either way). build_write_request
  had no such accident -- every write's checksum was silently wrong,
  which is indistinguishable from the BMS ignoring the command outright:
  it just never responds to a malformed frame. Register 0x00 (factory
  mode enter/exit, see FACTORY_MODE_REG below) happened to keep working
  even with the bug, since reg=0x00 contributes nothing to the sum
  either way -- which is exactly why this went unnoticed for so long.

  cmd 0x03 = basic info  (voltage, current, capacity, SOC, temps, flags)
  cmd 0x04 = cell voltages (2 bytes per cell, mV)

IMPORTANT: 0x03 does NOT contain per-cell voltages. The trailing bytes are
NTC temperature sensors in 0.1 Kelvin. Getting this wrong yields plausible-
looking mV values that are actually temperatures.
"""

import asyncio
import logging
import time
from typing import Any

import serial_asyncio

LOG = logging.getLogger("eg4poll.jbd")

CMD_BASIC = 0x03
CMD_CELLS = 0x04

# Protection status bits (offset 16-17 of the 0x03 payload)
PROTECTION_BITS = [
    (0,  "cell_overvoltage"),
    (1,  "cell_undervoltage"),
    (2,  "pack_overvoltage"),
    (3,  "pack_undervoltage"),
    (4,  "charge_overtemp"),
    (5,  "charge_undertemp"),
    (6,  "discharge_overtemp"),
    (7,  "discharge_undertemp"),
    (8,  "charge_overcurrent"),
    (9,  "discharge_overcurrent"),
    (10, "short_circuit"),
    (11, "ic_front_end_error"),
    (12, "mosfet_lock"),
]


def checksum(length: int, data: bytes) -> int:
    """RESPONSE-side checksum -- length byte + data, NOT the echoed cmd/reg
    byte. Used by parse_response(). See the module docstring for why this
    is deliberately a different formula than request_checksum() below,
    not a bug -- verified against the official protocol doc's own worked
    example (payload checksum FBFF, cmd 0x03 excluded from the sum)."""
    return (0x10000 - (length + sum(data))) & 0xFFFF


def request_checksum(reg: int, data: bytes) -> int:
    """REQUEST-side checksum -- reg/cmd byte + length byte + data, unlike
    the response-side checksum() above. See the module docstring."""
    return (0x10000 - (reg + len(data) + sum(data))) & 0xFFFF


def build_request(cmd: int) -> bytes:
    chk = request_checksum(cmd, b"")
    return bytes([0xDD, 0xA5, cmd, 0x00, (chk >> 8) & 0xFF, chk & 0xFF, 0x77])


# ---------------------------------------------------------------------------
# Writes -- EEPROM parameters (protection thresholds, the capacity-voltage
# table, etc.), NOT used by the normal poll cycle. Same frame shape as a
# read, just 0x5A instead of 0xA5 and a real payload:
#
#   DD 5A <reg> <len> <data...> <chk_hi> <chk_lo> 77
#
# Cross-checked against gitlab.com/bms-tools/bms-tools (an actively-used
# open-source JBD write implementation) after this project's own first
# attempt -- built from documentation and protocol-doc inference alone --
# silently failed on every single EEPROM write (see request_checksum's
# docstring for the actual bug that turned out to be: this project's
# checksum, not the BMS refusing anything).
#
# Full sequence for one parameter write:
#   1. Send the password (USE_PASSWORD_REG) -- required before factory
#      mode will do anything on password-protected firmware (this
#      pack's is; JBD/Jiabaida added password protection around
#      firmware 0x17, and this pack reports 0x32). If the password is
#      unknown, RESET_PASSWORD_REG clears it back to the 6-zero-byte
#      default first (see below) -- the vendor's own PC tool has the
#      exact same reset capability, so this isn't a project-specific
#      backdoor, just the documented recovery path.
#   2. Enter factory mode: write FACTORY_MODE_REG with FACTORY_MODE_ENTER.
#   3. Write the actual parameter register(s).
#   4. Exit factory mode: write EXIT_FACTORY_MODE_REG (0x01, NOT the same
#      register factory mode was entered on) with EXIT_FACTORY_MODE_SAVE
#      to commit to EEPROM, or EXIT_FACTORY_MODE_DISCARD to back out
#      without saving. This project's first attempt wrote FACTORY_MODE_REG
#      (0x00) again here instead of register 0x01 -- a second bug, moot
#      until the checksum one is fixed, but real: even a successful write
#      would never have been committed to EEPROM.
FACTORY_MODE_REG = 0x00
FACTORY_MODE_ENTER = bytes([0x56, 0x78])
EXIT_FACTORY_MODE_REG = 0x01
EXIT_FACTORY_MODE_SAVE = bytes([0x28, 0x28])      # commit changes to EEPROM
EXIT_FACTORY_MODE_DISCARD = bytes([0x00, 0x00])   # exit without saving

# Password registers. A password-protected write with no password sent
# first is exactly what this project's checksum bug LOOKED like from the
# outside (silent non-response) -- so even with request_checksum fixed,
# a write can still silently fail this same way on a pack whose password
# isn't the 6-zero-byte default. Payload for all three is length-prefixed:
# bytes([len(password)]) + password, password always exactly 6 bytes.
USE_PASSWORD_REG = 0x06     # authenticate with the CURRENT password
SET_PASSWORD_REG = 0x07     # payload is old password + new password, 12 bytes
RESET_PASSWORD_REG = 0x09   # payload is the fixed magic value below, not a real password
RESET_PASSWORD_MAGIC = b"J1B2D4"    # hardcoded in bms-tools; resets to 6 zero bytes
DEFAULT_PASSWORD = bytes(6)         # six 0x00 bytes -- the factory default


def password_payload(password: bytes) -> bytes:
    """Length-prefixed password payload for USE/SET/RESET_PASSWORD_REG --
    NOT just the raw password bytes. Wrong payload shape here looks
    identical to a wrong password: silence, same as everything else
    password-gated on this protocol."""
    return bytes([len(password)]) + password

# The capacity(SOC)-to-voltage calibration curve -- what the BMS uses to
# turn a rest voltage into a % figure between coulomb-counter
# recalibrations. An inverted pair (a LOWER tier reading a HIGHER
# voltage than the tier above it) makes that lookup ambiguous right at
# the inversion -- the Eco-Worthy Cubix packs this project talks to
# shipped with exactly that at their 10%/20% tiers.
#
# NOT one contiguous block. The commonly-documented JBD register 0x2F
# turned out to be something else entirely on this firmware (a 2-byte
# value, not a 20-byte table) -- tools/jbd_scan_registers.py's read-only
# probe found each tier living at its own separate register instead,
# split across two ranges (likely an original 4-tier table at
# 0x32-0x35 with a later 6-tier extension at 0x42-0x47, given the
# grouping): confirmed by reading all ten and matching every single
# value against the pack's own app, not assumed from documentation.
CAPACITY_TIER_REGS: dict[int, int] = {
    100: 0x47, 90: 0x42, 80: 0x32, 70: 0x43, 60: 0x33,
    50: 0x44, 40: 0x34, 30: 0x45, 20: 0x35, 10: 0x46,
}


def build_write_request(reg: int, data: bytes) -> bytes:
    chk = request_checksum(reg, data)
    return bytes([0xDD, 0x5A, reg, len(data)]) + data + bytes([(chk >> 8) & 0xFF, chk & 0xFF, 0x77])


def parse_response(buf: bytes, expect_cmd: int) -> bytes:
    """Validate framing and checksum; return the payload."""
    if len(buf) < 7:
        raise ValueError(f"short frame ({len(buf)} bytes)")
    if buf[0] != 0xDD:
        raise ValueError(f"bad start byte 0x{buf[0]:02X}")
    if buf[1] != expect_cmd:
        raise ValueError(f"cmd mismatch: got 0x{buf[1]:02X}, want 0x{expect_cmd:02X}")
    if buf[2] != 0x00:
        raise ValueError(f"BMS returned error status 0x{buf[2]:02X}")

    ln = buf[3]
    if len(buf) < ln + 7:
        raise ValueError(f"truncated: need {ln + 7} bytes, have {len(buf)}")

    data = buf[4:4 + ln]
    got = int.from_bytes(buf[4 + ln:6 + ln], "big")
    want = checksum(ln, data)
    if got != want:
        raise ValueError(f"checksum {got:04X} != {want:04X}")
    if buf[6 + ln] != 0x77:
        raise ValueError(f"bad terminator 0x{buf[6 + ln]:02X}")
    return data


def decode_basic(d: bytes) -> dict[str, Any]:
    """Decode a cmd 0x03 payload."""
    if len(d) < 23:
        raise ValueError(f"basic payload too short ({len(d)})")

    def u16(o: int) -> int:
        return int.from_bytes(d[o:o + 2], "big")

    def s16(o: int) -> int:
        return int.from_bytes(d[o:o + 2], "big", signed=True)

    out: dict[str, Any] = {}
    out["voltage"] = round(u16(0) / 100, 2)              # 10 mV units
    out["current"] = round(s16(2) / 100, 2)              # 10 mA, + = charge
    out["remaining_ah"] = round(u16(4) / 100, 2)
    out["nominal_ah"] = round(u16(6) / 100, 2)
    out["cycles"] = u16(8)

    pd = u16(10)
    out["production_date"] = f"{(pd >> 9) + 2000:04d}-{(pd >> 5) & 0x0F:02d}-{pd & 0x1F:02d}"

    bal = u16(12) | (u16(14) << 16)
    out["balance_bits"] = bal
    out["balancing"] = bal != 0
    out["balancing_cells"] = [i + 1 for i in range(32) if bal & (1 << i)]

    prot = u16(16)
    out["protection_bits"] = prot
    out["faults"] = [name for bit, name in PROTECTION_BITS if prot & (1 << bit)]
    out["problem"] = prot != 0

    out["sw_version"] = f"0x{d[18]:02X}"
    out["soc"] = d[19]                                    # RSOC %

    fet = d[20]
    out["fet_charge"] = bool(fet & 0x01)
    out["fet_discharge"] = bool(fet & 0x02)

    out["cell_count"] = d[21]
    ntc = d[22]
    out["ntc_count"] = ntc

    temps = []
    for i in range(ntc):
        o = 23 + i * 2
        if o + 2 > len(d):
            break
        # 0.1 Kelvin
        temps.append(round(u16(o) / 10 - 273.15, 2))
    out["temperatures_c"] = temps

    return out


def decode_cells(d: bytes) -> dict[str, Any]:
    """Decode a cmd 0x04 payload: 2 bytes per cell, millivolts."""
    n = len(d) // 2
    mv = [int.from_bytes(d[i * 2:i * 2 + 2], "big") for i in range(n)]
    out: dict[str, Any] = {
        "cells_mv": mv,
        "cell_count_reported": n,
    }
    return out


class JbdDevice:
    """Polls a JBD-family BMS over RS485 and returns a fixed-shape dict."""

    # Fixed key set -- every poll publishes all of these, null on failure.
    KEYS = [
        "voltage", "current", "soc", "remaining_ah", "nominal_ah",
        "cycles", "production_date", "sw_version",
        "balance_bits", "balancing", "balancing_cells",
        "protection_bits", "faults", "problem",
        "fet_charge", "fet_discharge",
        "cell_count", "ntc_count", "temperatures_c",
        "cells_mv", "cell_count_reported",
    ]

    def __init__(self, cfg: dict):
        self.name: str = cfg["name"]
        self.port: str = cfg["port"]
        self.baud: int = cfg.get("baud", 9600)
        self.timeout: float = cfg.get("timeout", 2.0)
        self.read_cells: bool = cfg.get("read_cells", True)
        self._lock = asyncio.Lock()
        self._reader = None
        self._writer = None
        self._fail_streak = 0

    async def connect(self) -> bool:
        await self.close()
        try:
            self._reader, self._writer = await serial_asyncio.open_serial_connection(
                url=self.port, baudrate=self.baud,
                bytesize=8, parity="N", stopbits=1,
            )
            LOG.info("%s: connected on %s @ %d", self.name, self.port, self.baud)
            return True
        except Exception as e:
            LOG.warning("%s: connect failed: %s", self.name, e)
            self._reader = self._writer = None
            return False

    async def close(self):
        if self._writer is not None:
            try:
                self._writer.close()
                await self._writer.wait_closed()
            except Exception:
                pass
        self._reader = self._writer = None

    async def _transact(self, cmd: int) -> bytes:
        """Send a read request and return the validated payload."""
        return await self._transact_raw(build_request(cmd), cmd)

    async def _transact_raw(self, request: bytes, expect_cmd: int) -> bytes:
        """Send a pre-built frame (read OR write -- see build_write_request)
        and return the validated payload. A write's own response echoes the
        register it targeted in the same header position a read's response
        echoes its cmd, so both share this same send/parse shape."""
        # Drain anything stale before writing -- a partial previous response
        # would otherwise be parsed as the head of this one.
        try:
            while True:
                stale = await asyncio.wait_for(self._reader.read(256), timeout=0.02)
                if not stale:
                    break
        except asyncio.TimeoutError:
            pass

        self._writer.write(request)
        await self._writer.drain()

        # Read the 4-byte header first so we know the payload length,
        # rather than guessing at a fixed read size.
        head = await asyncio.wait_for(self._reader.readexactly(4), timeout=self.timeout)
        ln = head[3]
        rest = await asyncio.wait_for(self._reader.readexactly(ln + 3), timeout=self.timeout)
        return parse_response(head + rest, expect_cmd)

    async def write_register(self, reg: int, data: bytes) -> bytes:
        """Raw EEPROM-parameter write -- NOT used by the normal poll cycle,
        and not safe to call while that cycle is also running against the
        same port (see build_write_request's docstring on factory mode,
        and tools/jbd_capacity_table.py for actual usage). Holds the same
        lock poll() does, so at least this project's own two call sites
        can't collide with each other -- a second process (or the phone
        app) on the same wire is a different, real hazard this can't
        protect against."""
        async with self._lock:
            if self._writer is None:
                if not await self.connect():
                    raise ConnectionError(f"{self.name}: not connected")
            return await self._transact_raw(build_write_request(reg, data), reg)

    async def poll(self, tick_ts: float) -> dict:
        values: dict[str, Any] = {k: None for k in self.KEYS}
        ok = 0
        total = 2 if self.read_cells else 1

        async with self._lock:
            if self._writer is None:
                if not await self.connect():
                    return self._envelope(tick_ts, values, 0, total, False)

            try:
                values.update(decode_basic(await self._transact(CMD_BASIC)))
                ok += 1
            except Exception as e:
                LOG.debug("%s: basic read failed: %s", self.name, e)

            if self.read_cells:
                try:
                    values.update(decode_cells(await self._transact(CMD_CELLS)))
                    ok += 1
                except Exception as e:
                    LOG.debug("%s: cell read failed: %s", self.name, e)

        if ok == 0:
            self._fail_streak += 1
            if self._fail_streak >= 3:
                LOG.warning("%s: %d failed polls, reconnecting", self.name, self._fail_streak)
                await self.close()
                self._fail_streak = 0
        else:
            self._fail_streak = 0

        return self._envelope(tick_ts, values, ok, total, True)

    def _envelope(self, tick_ts, values, ok, total, connected) -> dict:
        # No derived values here: cell min/max/delta, power, and the cell-sum
        # cross-check are all computed in Node-RED. Bitfield decoding stays,
        # since that is protocol parsing rather than arithmetic.
        return {
            "device": self.name,
            "tick_ts": round(tick_ts, 3),
            "read_ts": round(time.time(), 3),
            "connected": connected,
            "spans_ok": ok,
            "spans_total": total,
            "values": values,
        }
