#!/usr/bin/env python3
"""
EG4 6000XP Modbus RTU poller -> MQTT.

Design notes:
  * One asyncio task per device, all fired from a shared tick so that
    multi-device sampling lines up as closely as the buses allow.
  * Each poll emits ONE JSON blob with a fixed key set. Fields that fail
    to read come back as null rather than being omitted, so downstream
    parsing never has to branch on presence.
  * Reads are batched into contiguous register spans to keep bus time low.
  * Read-only for now. Holding registers are read but never written;
    the write path is stubbed at the bottom.
"""

import asyncio
import glob
import hashlib
import json
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import logging
import os
import signal
import sys
import time
from dataclasses import dataclass, field
from typing import Any

import aiohttp
import yaml
from eg4ll import Eg4LlDevice
from jbd import JbdDevice
from pymodbus.client import AsyncModbusSerialClient
from pymodbus.exceptions import ModbusException
import aiomqtt

import armlock
import automation
import charge_planner
import derive
import devconfig
import forecast
import influx_query
import influx_write
import webapp

LOG = logging.getLogger("eg4poll")

# Stamped at build time by the Dockerfile. The recurring failure on this
# project has not been bad code, it has been not knowing WHICH code is
# running -- a bind-mounted config picks changes up instantly while the image
# does not, so the two drift and the symptom looks like a logic bug.
VERSION = os.environ.get("EG4POLL_VERSION", "dev")
GIT_SHA = os.environ.get("EG4POLL_SHA", "unknown")


# ----------------------------------------------------------------------------
# Register model
# ----------------------------------------------------------------------------

WORDS = {"u16": 1, "s16": 1, "u32": 2, "s32": 2, "time": 1}


@dataclass
class Reg:
    addr: int
    key: str
    type: str = "u16"
    scale: float = 1.0
    unit: str = ""
    verified: bool = True
    min: float | None = None
    max: float | None = None
    setting: int | None = None   # the number on the inverter's own LCD menu
    bitmask: int | None = None   # applied AFTER shift
    shift: int = 0               # right-shift before masking
    offset: float = 0.0          # added AFTER scaling
    writable: bool = False       # explicit opt-in; default read-only

    @property
    def words(self) -> int:
        return WORDS.get(self.type, 1)


@dataclass
class Span:
    """A contiguous run of registers read in one Modbus transaction."""
    start: int
    count: int
    regs: list[Reg] = field(default_factory=list)


def build_spans(regs: list[Reg], max_span: int = 100, max_gap: int = 8) -> list[Span]:
    """Group registers into contiguous reads.

    Bridging small gaps is cheaper than issuing another transaction --
    each extra request costs a full turnaround on the RS485 bus.
    """
    if not regs:
        return []
    ordered = sorted(regs, key=lambda r: r.addr)
    spans: list[Span] = []
    cur = Span(start=ordered[0].addr, count=ordered[0].words, regs=[ordered[0]])
    for r in ordered[1:]:
        end = cur.start + cur.count
        gap = r.addr - end
        new_count = (r.addr + r.words) - cur.start
        if gap <= max_gap and new_count <= max_span:
            cur.count = new_count
            cur.regs.append(r)
        else:
            spans.append(cur)
            cur = Span(start=r.addr, count=r.words, regs=[r])
    spans.append(cur)
    return spans


def decode(reg: Reg, words: list[int]) -> Any:
    """Turn raw register words into a scaled Python value."""
    if reg.type == "u16":
        raw = words[0]
    elif reg.type == "s16":
        raw = words[0] - 0x10000 if words[0] >= 0x8000 else words[0]
    elif reg.type in ("u32", "s32"):
        # low word first, matching the ESPHome modbus_controller convention
        raw = (words[1] << 16) | words[0]
        if reg.type == "s32" and raw >= 0x80000000:
            raw -= 0x100000000
    elif reg.type == "time":
        # hour in low byte, minute in high byte
        hour = words[0] & 0xFF
        minute = (words[0] >> 8) & 0xFF
        return f"{hour:02d}:{minute:02d}"
    else:
        raw = words[0]

    # Bit extraction: some registers pack two values into one word
    # (e.g. reg 5 = SOC in low byte, SOH in high byte).
    if reg.shift:
        raw >>= reg.shift
    if reg.bitmask is not None:
        raw &= reg.bitmask

    val = raw * reg.scale + reg.offset
    # avoid float dust like 53.900000000000006
    return round(val, 4) if isinstance(val, float) else val


def _bit_names(raw: int, names: dict[int, str]) -> str:
    """Comma-joined names of set bits in `raw`, `names` keyed by bit index
    (0-31), not hex mask -- same shape/output as app/eg4ll.py's own
    _bit_names, just indexed differently since that one's tables are 16-bit
    hex masks and these (fault_code/warning_code) are 32-bit bit indices
    taken straight from the manual's ENNN/WNNN numbering.

    `raw` comes in as a float even for whole numbers -- decode() always
    multiplies by reg.scale (typed float) and adds reg.offset (also float),
    so a u32 register with scale=1 still decodes to e.g. 0.0, not 0, and a
    bare `&` on that raises TypeError. Cast to int here rather than at every
    call site."""
    raw = int(raw)
    return ",".join(name for bit, name in names.items() if raw & (1 << bit))


def encode(reg: Reg, value) -> int:
    """Scaled value -> raw register word. Inverse of decode().

    Only single-word registers are writable. u32 spans would need FC16 and a
    read-modify-write to avoid clobbering the partner word; nothing writable
    needs it, so it is refused rather than half-implemented.
    """
    if reg.words != 1:
        raise ValueError(f"{reg.key}: multi-word writes are not supported")

    if reg.type == "time":
        # "HH:MM" -> hour in low byte, minute in high byte
        try:
            hh, mm = str(value).split(":")
            hh, mm = int(hh), int(mm)
        except Exception:
            raise ValueError(f"{reg.key}: expected HH:MM, got {value!r}")
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            raise ValueError(f"{reg.key}: {hh:02d}:{mm:02d} is not a valid time")
        return ((mm & 0xFF) << 8) | (hh & 0xFF)

    v = float(value)
    if reg.min is not None and v < reg.min:
        raise ValueError(f"{reg.key}: {v} below minimum {reg.min}")
    if reg.max is not None and v > reg.max:
        raise ValueError(f"{reg.key}: {v} above maximum {reg.max}")

    raw = round((v - reg.offset) / (reg.scale or 1))
    if reg.bitmask is not None or reg.shift:
        raise ValueError(f"{reg.key}: packed registers are not writable")
    if reg.type == "s16":
        if not (-0x8000 <= raw <= 0x7FFF):
            raise ValueError(f"{reg.key}: {raw} out of s16 range")
        return raw & 0xFFFF
    if not (0 <= raw <= 0xFFFF):
        raise ValueError(f"{reg.key}: {raw} out of u16 range")
    return raw


# Setting 11 (discharge cutoff, the absolute floor) must not exceed
# Setting 12 (grid charge cutoff) -- confirmed against this exact unit's
# real LCD: Setting 11 ("Cutoff") reads 5%, Setting 12 ("EOD") reads 10%.
# You switch to grid power (12) at a higher remaining charge than the point
# where discharge stops altogether (11), so 11 <= 12 always.
# Each pair is (lower, higher); write_holding() enforces it in both
# directions from this one list. Checked in the write path, not just
# suggested in the UI, since the register map/write path is this project's
# actual safety boundary (see write_holding()'s own docstring).
_SOC_ORDER_PAIRS = [("set_eod_pct", "set_grid_switch_cutoff_soc")]


# ----------------------------------------------------------------------------
# Device
# ----------------------------------------------------------------------------


class InverterDevice:
    def __init__(self, cfg: dict, regmap: dict, tz: str = "UTC"):
        self.name: str = cfg["name"]
        self.port: str = cfg["port"]
        self.baud: int = cfg.get("baud", 19200)
        self.unit: int = cfg.get("unit_id", 1)
        self.timeout: float = cfg.get("timeout", 1.5)
        self.read_holding: bool = cfg.get("read_holding", True)
        # The site's tz, not the inverter's own -- its clock registers carry
        # no zone info, and whoever set it on the LCD set it to local time.
        # See poll()'s clock-drift comparison for why this has to be
        # timezone-aware at all.
        self.tz: str = tz

        self.input_regs = [Reg(**r) for r in regmap.get("input", [])]
        self.holding_regs = [Reg(**r) for r in regmap.get("holding", [])]
        self.state_map = {int(k): v for k, v in regmap.get("state_map", {}).items()}
        # Register 120's two packed sub-fields (see the holding entries and
        # comments in the register map) -- same lookup-table mechanism as
        # state_map, just for a different register.
        self.ac_charge_mode_map = {int(k): v for k, v in regmap.get("ac_charge_mode_map", {}).items()}
        self.discharge_control_map = {int(k): v for k, v in regmap.get("discharge_control_map", {}).items()}
        self.gen_charge_basis_map = {int(k): v for k, v in regmap.get("gen_charge_basis_map", {}).items()}
        self.battery_type_map = {int(k): v for k, v in regmap.get("battery_type_map", {}).items()}
        self.ac_couple_enabled_map = {int(k): v for k, v in regmap.get("ac_couple_enabled_map", {}).items()}
        self.buzzer_enabled_map = {int(k): v for k, v in regmap.get("buzzer_enabled_map", {}).items()}
        self.ac_voltage_range_map = {int(k): v for k, v in regmap.get("ac_voltage_range_map", {}).items()}
        # Bit-position maps for the 32-bit fault_code/warning_code registers
        # (60/62) -- unlike the maps above these are bitmasks, not single
        # enum values, so decoding produces a list of active names rather
        # than one. Keys are bit indices (0-31), not hex masks -- see
        # _bit_names below. Sourced from the EG4 6000XP manual's own error/
        # warning tables, not hardware-toggle-tested (there's no safe way to
        # force a real inverter fault on demand) -- treat any single entry
        # as best-effort until it's been seen live and cross-checked against
        # the LCD's own alarm record.
        self.fault_code_map = {int(k): v for k, v in regmap.get("fault_code_map", {}).items()}
        self.warning_code_map = {int(k): v for k, v in regmap.get("warning_code_map", {}).items()}
        self.power_save_enabled_map = {int(k): v for k, v in regmap.get("power_save_enabled_map", {}).items()}
        self.eco_mode_enabled_map = {int(k): v for k, v in regmap.get("eco_mode_enabled_map", {}).items()}
        self.fan1_slope_enabled_map = {int(k): v for k, v in regmap.get("fan1_slope_enabled_map", {}).items()}
        self.fan2_slope_enabled_map = {int(k): v for k, v in regmap.get("fan2_slope_enabled_map", {}).items()}
        self.pv_isolation_protection_enabled_map = {int(k): v for k, v in regmap.get("pv_isolation_protection_enabled_map", {}).items()}
        self.rsd_enabled_map = {int(k): v for k, v in regmap.get("rsd_enabled_map", {}).items()}
        self.afci_protection_enabled_map = {int(k): v for k, v in regmap.get("afci_protection_enabled_map", {}).items()}
        self.gen_boost_enabled_map = {int(k): v for k, v in regmap.get("gen_boost_enabled_map", {}).items()}
        self.smart_load_enabled_map = {int(k): v for k, v in regmap.get("smart_load_enabled_map", {}).items()}
        self.smart_load_grid_on_range_enabled_map = {int(k): v for k, v in regmap.get("smart_load_grid_on_range_enabled_map", {}).items()}
        self.pv_input_mode_map = {int(k): v for k, v in regmap.get("pv_input_mode_map", {}).items()}

        # Catch an address defined twice in the same space. Sharing an
        # address is legitimate ONLY for packed sub-fields, which are
        # distinguished by bitmask/shift -- reg 5 carries SOC in the low byte
        # and SOH in the high byte. Anything else is a copy-paste error, and
        # a silent one: the register reads fine and one of the two keys is
        # simply wrong. (This check would have caught the clock registers
        # landing in the input space, where 12 is already grid_voltage.)
        for space, regs in (("input", self.input_regs), ("holding", self.holding_regs)):
            by_addr: dict[int, list[Reg]] = {}
            for r in regs:
                by_addr.setdefault(r.addr, []).append(r)
            for addr, rs in by_addr.items():
                if len(rs) == 1:
                    continue
                sigs = {(r.bitmask, r.shift) for r in rs}
                if len(sigs) != len(rs):
                    raise SystemExit(
                        f"{self.name}: {space} register {addr} defined "
                        f"{len(rs)}x without distinct bitmask/shift: "
                        + ", ".join(r.key for r in rs))
                LOG.debug("%s: %s reg %d shared by packed fields: %s",
                          self.name, space, addr, [r.key for r in rs])

        self.input_spans = build_spans(self.input_regs)
        self.holding_spans = build_spans(self.holding_regs)

        self.client: AsyncModbusSerialClient | None = None
        self._lock = asyncio.Lock()  # serialises reads and (future) writes
        self._fail_streak = 0

        LOG.info(
            "%s: %d input regs in %d spans, %d holding regs in %d spans",
            self.name, len(self.input_regs), len(self.input_spans),
            len(self.holding_regs), len(self.holding_spans),
        )

    async def connect(self) -> bool:
        if self.client is not None:
            try:
                self.client.close()
            except Exception:
                pass
        self.client = AsyncModbusSerialClient(
            port=self.port,
            baudrate=self.baud,
            bytesize=8,
            parity="N",
            stopbits=1,
            timeout=self.timeout,
        )
        ok = await self.client.connect()
        if ok:
            LOG.info("%s: connected on %s @ %d", self.name, self.port, self.baud)
        else:
            LOG.warning("%s: connect failed on %s", self.name, self.port)
        return ok

    async def _read_span(self, span: Span, holding: bool) -> list[int] | None:
        try:
            if holding:
                rr = await self.client.read_holding_registers(
                    address=span.start, count=span.count, slave=self.unit
                )
            else:
                rr = await self.client.read_input_registers(
                    address=span.start, count=span.count, slave=self.unit
                )
            if rr.isError():
                LOG.debug("%s: span %d+%d error: %s", self.name, span.start, span.count, rr)
                return None
            return list(rr.registers)
        except ModbusException as e:
            LOG.debug("%s: span %d+%d modbus exc: %s", self.name, span.start, span.count, e)
            return None
        except Exception as e:
            LOG.debug("%s: span %d+%d exc: %s", self.name, span.start, span.count, e)
            return None

    async def poll(self, tick_ts: float) -> dict:
        """Read every configured register. Returns a fixed-shape dict."""
        # Fixed key set: start everything at None so the blob shape never varies.
        values: dict[str, Any] = {r.key: None for r in self.input_regs}
        if self.read_holding:
            values.update({r.key: None for r in self.holding_regs})

        ok_spans = 0
        total_spans = 0

        async with self._lock:
            if self.client is None or not self.client.connected:
                if not await self.connect():
                    return self._envelope(tick_ts, values, 0, 0, connected=False)

            jobs = [(s, False) for s in self.input_spans]
            if self.read_holding:
                jobs += [(s, True) for s in self.holding_spans]

            for span, is_holding in jobs:
                total_spans += 1
                words = await self._read_span(span, is_holding)
                if words is None:
                    continue
                ok_spans += 1
                for reg in span.regs:
                    off = reg.addr - span.start
                    if off + reg.words > len(words):
                        continue
                    try:
                        values[reg.key] = decode(reg, words[off:off + reg.words])
                    except Exception as e:
                        LOG.debug("%s: decode %s failed: %s", self.name, reg.key, e)

        if ok_spans == 0 and total_spans > 0:
            self._fail_streak += 1
            if self._fail_streak >= 3:
                LOG.warning("%s: %d consecutive failed polls, reconnecting",
                            self.name, self._fail_streak)
                self.client = None
                self._fail_streak = 0
        else:
            self._fail_streak = 0

        return self._envelope(tick_ts, values, ok_spans, total_spans, connected=True)

    def _envelope(self, tick_ts, values, ok_spans, total_spans, connected) -> dict:
        # `state` is protocol decoding (raw word -> label), not arithmetic,
        # so it stays here. All computed values -- net power, totals, unit
        # conversions, sensor corrections -- are deliberately NOT produced by
        # the poller. Raw at collection, derived in Node-RED.
        state_raw = values.get("state_raw")
        values["state"] = self.state_map.get(state_raw) if state_raw is not None else None

        acm_raw = values.get("ac_charge_mode_raw")
        values["ac_charge_mode"] = self.ac_charge_mode_map.get(acm_raw) if acm_raw is not None else None
        dc_raw = values.get("discharge_control_raw")
        values["discharge_control"] = self.discharge_control_map.get(dc_raw) if dc_raw is not None else None
        gcb_raw = values.get("gen_charge_basis_raw")
        values["gen_charge_basis"] = self.gen_charge_basis_map.get(gcb_raw) if gcb_raw is not None else None
        bt_raw = values.get("battery_type_raw")
        values["battery_type"] = self.battery_type_map.get(bt_raw) if bt_raw is not None else None
        ace_raw = values.get("ac_couple_enabled_raw")
        values["ac_couple_enabled"] = self.ac_couple_enabled_map.get(ace_raw) if ace_raw is not None else None
        buz_raw = values.get("buzzer_enabled_raw")
        values["buzzer_enabled"] = self.buzzer_enabled_map.get(buz_raw) if buz_raw is not None else None
        avr_raw = values.get("ac_voltage_range_raw")
        values["ac_voltage_range"] = self.ac_voltage_range_map.get(avr_raw) if avr_raw is not None else None
        ps_raw = values.get("power_save_enabled_raw")
        values["power_save_enabled"] = self.power_save_enabled_map.get(ps_raw) if ps_raw is not None else None
        eco_raw = values.get("eco_mode_enabled_raw")
        values["eco_mode_enabled"] = self.eco_mode_enabled_map.get(eco_raw) if eco_raw is not None else None
        f1s_raw = values.get("fan1_slope_enabled_raw")
        values["fan1_slope_enabled"] = self.fan1_slope_enabled_map.get(f1s_raw) if f1s_raw is not None else None
        f2s_raw = values.get("fan2_slope_enabled_raw")
        values["fan2_slope_enabled"] = self.fan2_slope_enabled_map.get(f2s_raw) if f2s_raw is not None else None
        pvi_raw = values.get("pv_isolation_protection_enabled_raw")
        values["pv_isolation_protection_enabled"] = self.pv_isolation_protection_enabled_map.get(pvi_raw) if pvi_raw is not None else None
        rsd_raw = values.get("rsd_enabled_raw")
        values["rsd_enabled"] = self.rsd_enabled_map.get(rsd_raw) if rsd_raw is not None else None
        afci_raw = values.get("afci_protection_enabled_raw")
        values["afci_protection_enabled"] = self.afci_protection_enabled_map.get(afci_raw) if afci_raw is not None else None
        gb_raw = values.get("gen_boost_enabled_raw")
        values["gen_boost_enabled"] = self.gen_boost_enabled_map.get(gb_raw) if gb_raw is not None else None
        sl_raw = values.get("smart_load_enabled_raw")
        values["smart_load_enabled"] = self.smart_load_enabled_map.get(sl_raw) if sl_raw is not None else None
        slgor_raw = values.get("smart_load_grid_on_range_enabled_raw")
        values["smart_load_grid_on_range_enabled"] = self.smart_load_grid_on_range_enabled_map.get(slgor_raw) if slgor_raw is not None else None
        pvim_raw = values.get("pv_input_mode_raw")
        values["pv_input_mode"] = self.pv_input_mode_map.get(pvim_raw) if pvim_raw is not None else None

        # fault_code/warning_code (registers 60/62) are 32-bit bitmasks, not
        # single enum values -- same shape as app/eg4ll.py's battery
        # warning_active/protection_active/error_active, so these carry the
        # same field-naming convention for the dashboard to key off of.
        fc_raw = values.get("fault_code")
        if fc_raw is not None:
            values["fault_active"] = _bit_names(fc_raw, self.fault_code_map)
        wc_raw = values.get("warning_code")
        if wc_raw is not None:
            values["warning_active"] = _bit_names(wc_raw, self.warning_code_map)

        # Inverter clock (LCD setting 1), assembled from three packed holding
        # registers. Decoding is protocol parsing, not arithmetic, so it
        # belongs here rather than in Node-RED.
        #
        #   12 = (month  << 8) | year_last_two
        #   13 = (hour   << 8) | day
        #   14 = (second << 8) | minute
        #
        # Drift is worth surfacing: the AC charge windows are scheduled
        # against THIS clock, not wall time, so a drifted or wrongly-zoned
        # inverter grid-charges at the wrong hour and nothing else reveals it.
        my, hd, sm = (values.get(k) for k in
                      ("clk_month_year", "clk_hour_day", "clk_sec_min"))
        values["inverter_time"] = None
        values["inverter_clock_drift_s"] = None
        if None not in (my, hd, sm):
            my, hd, sm = int(my), int(hd), int(sm)
            yr, mo = 2000 + (my & 0xFF), (my >> 8) & 0xFF
            day, hr = hd & 0xFF, (hd >> 8) & 0xFF
            mi, se = sm & 0xFF, (sm >> 8) & 0xFF
            try:
                # The registers carry no zone -- the LCD was set to the
                # site's local time, not UTC. datetime.now() with no
                # argument returns the CONTAINER's clock, which is UTC in
                # this image (no TZ set) -- naively subtracting the two
                # compared local-time-as-if-UTC against true UTC, which is
                # just the site's UTC offset showing up as "drift" (a
                # Pacific site read exactly -420 minutes, every time,
                # regardless of the inverter's actual clock).
                dt = datetime(yr, mo, day, hr, mi, se, tzinfo=ZoneInfo(self.tz))
                values["inverter_time"] = dt.strftime("%Y-%m-%d %H:%M:%S")
                values["inverter_clock_drift_s"] = round(
                    (dt - datetime.now(timezone.utc)).total_seconds(), 1)
            except ValueError:
                # An inverter whose clock was never set reports month 0 or
                # day 0. Leave both null rather than inventing a date.
                LOG.debug("%s: invalid clock %04d-%02d-%02d %02d:%02d:%02d",
                          self.name, yr, mo, day, hr, mi, se)

        return {
            "device": self.name,
            # tick_ts = when the sampling round was scheduled (for cross-device alignment)
            # read_ts = when this device's read actually finished
            "tick_ts": round(tick_ts, 3),
            "read_ts": round(time.time(), 3),
            "connected": connected,
            "spans_ok": ok_spans,
            "spans_total": total_spans,
            "values": values,
        }

    async def sync_time(self) -> dict:
        """Set the inverter clock from the host (LCD setting 1).

        Three packed registers written together. Exposed as one command
        rather than three writable fields: a half-applied clock (new hour,
        old date) is worse than a drifted one, and nothing sensible wants to
        set the minute without the hour.
        """
        # Site-local time, not the container's (UTC, no TZ set in this
        # image) -- these registers carry no zone, and AC charge windows
        # are scheduled against whatever they read as local. See poll()'s
        # drift comparison for the read-side half of this same bug.
        now = datetime.now(ZoneInfo(self.tz))
        words = {
            12: ((now.month & 0xFF) << 8) | (now.year % 100),
            13: ((now.hour & 0xFF) << 8) | (now.day & 0xFF),
            14: ((now.second & 0xFF) << 8) | (now.minute & 0xFF),
        }
        async with self._lock:
            if self.client is None or not self.client.connected:
                if not await self.connect():
                    return {"ok": False, "error": "not connected"}
            for addr, w in words.items():
                try:
                    wr = await self.client.write_register(
                        address=addr, value=w, slave=self.unit)
                    if wr.isError():
                        return {"ok": False,
                                "error": f"reg {addr} write error: {wr}"}
                except Exception as e:
                    return {"ok": False, "error": f"reg {addr} failed: {e}"}
                await asyncio.sleep(0.05)
        LOG.warning("WRITE %s: clock set to %s", self.name, now.isoformat(" ", "seconds"))
        return {"ok": True, "key": "sync_time",
                "set_to": now.strftime("%Y-%m-%d %H:%M:%S")}

    # ------------------------------------------------------------------
    # Write path
    # ------------------------------------------------------------------
    async def write_holding(self, key: str, value, dry_run: bool = False) -> dict:
        """Validate, write, read back, verify. Returns a result dict.

        Every guard here is deliberate:
          * the register must be declared `writable: true` in the map -- the
            caller cannot name an arbitrary address
          * min/max come from the map, not the request
          * the write takes the same lock as polling, so it cannot interleave
            with a read on the shared RS485 bus
          * the value is read back and compared; a silent no-op (the inverter
            rejecting a value it does not like) is otherwise invisible
        """
        reg = next((r for r in self.holding_regs if r.key == key), None)
        if reg is None:
            return {"ok": False, "error": f"unknown register {key!r}"}
        if not reg.writable:
            return {"ok": False, "error": f"{key} is not writable"}

        try:
            raw = encode(reg, value)
        except ValueError as e:
            return {"ok": False, "error": str(e)}

        if dry_run:
            return {"ok": True, "dry_run": True, "key": key,
                    "value": value, "raw": raw, "addr": reg.addr}

        async with self._lock:
            if self.client is None or not self.client.connected:
                if not await self.connect():
                    return {"ok": False, "error": "not connected"}

            # Cross-field order check (see _SOC_ORDER_PAIRS). Best-effort: if
            # the partner register can't be read, the write proceeds rather
            # than blocking on an unrelated bus hiccup -- min/max and the
            # read-back verification below are the real safety net; this is
            # belt-and-suspenders on top of them, not instead of them.
            for lo_key, hi_key in _SOC_ORDER_PAIRS:
                if key not in (lo_key, hi_key):
                    continue
                other_key = hi_key if key == lo_key else lo_key
                other_reg = next((r for r in self.holding_regs if r.key == other_key), None)
                if other_reg is None:
                    break
                try:
                    orr = await self.client.read_holding_registers(
                        address=other_reg.addr, count=1, slave=self.unit)
                    if orr.isError():
                        break
                    other_val = decode(other_reg, [orr.registers[0]])
                except Exception:
                    break
                v = float(value)
                if key == lo_key and v > other_val:
                    return {"ok": False, "error":
                            f"{key}={v} would exceed {other_key}={other_val} "
                            f"(Setting 11 must stay <= Setting 12)"}
                if key == hi_key and v < other_val:
                    return {"ok": False, "error":
                            f"{key}={v} would fall below {other_key}={other_val} "
                            f"(Setting 12 must stay >= Setting 11)"}
                break

            before = None
            try:
                rr = await self.client.read_holding_registers(
                    address=reg.addr, count=1, slave=self.unit)
                if not rr.isError():
                    before = decode(reg, [rr.registers[0]])
            except Exception:
                pass   # not fatal; the read-back below is the real check

            try:
                wr = await self.client.write_register(
                    address=reg.addr, value=raw, slave=self.unit)
                if wr.isError():
                    return {"ok": False, "error": f"modbus write error: {wr}"}
            except Exception as e:
                return {"ok": False, "error": f"write failed: {e}"}

            await asyncio.sleep(0.15)   # let the inverter commit before re-reading

            try:
                rr = await self.client.read_holding_registers(
                    address=reg.addr, count=1, slave=self.unit)
                if rr.isError():
                    return {"ok": False, "error": "write sent but read-back failed",
                            "key": key, "requested": value}
                after = decode(reg, [rr.registers[0]])
            except Exception as e:
                return {"ok": False, "error": f"read-back failed: {e}",
                        "key": key, "requested": value}

        verified = (rr.registers[0] == raw)
        LOG.warning(
            "WRITE %s: %s -> %s (raw %s, addr %s) %s",
            self.name, before, after, raw, reg.addr,
            "VERIFIED" if verified else "MISMATCH",
        )
        return {
            "ok": verified, "key": key, "addr": reg.addr,
            "requested": value, "before": before, "after": after,
            "error": None if verified else
                     "value did not stick -- the inverter may have rejected it",
        }


# ----------------------------------------------------------------------------
# charge_plan anchor persistence
# ----------------------------------------------------------------------------

# Which of today's charge_plan anchors (00:00, each recompute_times entry)
# have already produced a confirmed write -- survives a process restart, so
# saving an unrelated change on the Config page (which restarts the whole
# process to apply it) does not re-fire an anchor that already ran earlier
# today. Without this, _charge_plan_loop's in-memory ran_anchors reset to
# empty on every restart, and the anchor <= now.time() the moment bank data
# came back would look un-run and get written all over again -- a spurious
# 1 A nudge on every unrelated save, not because the plan changed but purely
# because the process happened to restart.
CHARGE_PLAN_STATE_PATH = os.environ.get("CHARGE_PLAN_STATE", "/data/charge_plan_state.json")


def _load_charge_plan_anchors() -> tuple[date | None, set[str]]:
    try:
        with open(CHARGE_PLAN_STATE_PATH) as f:
            d = json.load(f)
        return date.fromisoformat(d["date"]), set(d.get("ran_anchors") or [])
    except Exception:
        return None, set()   # missing/corrupt/first-ever-boot -- start clean


def _save_charge_plan_anchors(today: date, ran_anchors: set[str]) -> None:
    try:
        with open(CHARGE_PLAN_STATE_PATH, "w") as f:
            json.dump({"date": today.isoformat(), "ran_anchors": sorted(ran_anchors)}, f)
    except Exception as e:
        LOG.warning("charge_plan: failed to persist anchor state: %s", e)


# ----------------------------------------------------------------------------
# Runner
# ----------------------------------------------------------------------------


class Runner:
    def __init__(self, devices_cfg: list[dict], mqtt_cfg: dict, site_cfg: dict, influx_cfg: dict,
                 armlock_: armlock.ArmLock | None = None, automations_cfg: list[dict] | None = None,
                 charge_plan_cfg: dict | None = None):
        self.mqtt_cfg = mqtt_cfg
        self.base_topic: str = mqtt_cfg.get("base_topic", "energy")
        self.site_cfg = site_cfg
        self.influx_cfg = influx_cfg
        # See app/automation.py -- a sibling of site_cfg in the config file,
        # not nested under it, so it needs its own parameter rather than
        # living on self.site_cfg like tz/holidays do.
        self.automations_cfg = automations_cfg or []
        # See app/charge_planner.py -- same reasoning as automations_cfg
        # above, its own top-level config section, self-contained (carries
        # its own off-peak windows rather than reading automations_cfg's,
        # so the two features don't silently depend on each other's shape).
        self.charge_plan_cfg = charge_plan_cfg or {}
        # Shared with webapp.py's /api/arm -- same object, so a session that
        # armed through the HTTP API is exactly what gets checked here
        # before any real (non-dry-run) write is executed. See app/armlock.py.
        self.armlock = armlock_ if armlock_ is not None else armlock.ArmLock()
        self.devices: list[InverterDevice] = []
        # name -> tag dict, merged into every published envelope. Kept out of
        # the device classes so it applies uniformly to any driver type.
        self.tags: dict[str, dict] = {}
        # name -> poll interval. Devices sharing an interval share a tick
        # (see run()) so their tick_ts still lines up for derive.bank_join;
        # a device on its own interval just gets its own tick loop.
        self.intervals: dict[str, float] = {}
        self._stop = asyncio.Event()
        self.derive_state = derive.DeriveState()
        self._http: aiohttp.ClientSession | None = None  # set in run()
        # Background retries of the amp-hour rebuild; see _restore_coulomb.
        self._coulomb_retry_task: asyncio.Future | None = None
        # Last successful forecast.model() result, set at the end of each
        # _forecast_loop iteration -- _charge_plan_loop's continuous preview
        # reads this instead of hitting Open-Meteo itself every tick, since
        # a forecast is only ever refetched every FORECAST_INTERVAL_S (15
        # min) anyway. None until the first fetch completes after startup.
        self._last_forecast: dict | None = None
        # Last derive.bank_join() result, set at the end of each _loop
        # iteration by _publish_bank -- see _run_charge_plan's comment on
        # why it reads this instead of calling bank_join() itself.
        self._last_bank: dict | None = None
        # _charge_plan_loop's "never write for whatever anchor was already
        # current at startup" guard -- lives here, on the Runner, NOT as a
        # local in that function, because run()'s outer loop hands
        # _charge_plan_loop a brand new coroutine (fresh local scope) on
        # EVERY MQTT reconnect, not only an actual container restart. A
        # local would have re-armed on each reconnect too -- and this
        # project has an as-yet-unfixed aiomqtt reconnect issue (see the
        # "Unexpected message ID" warnings) that can fire every 10-20s --
        # so a local guard could pin an anchor as "already current" forever
        # and never once see it as a live transition, even hours later.
        # Sitting on self instead, it's captured once per real process
        # lifetime and survives reconnects, same as _last_forecast/
        # _last_bank above.
        self._charge_plan_startup_baseline: str | None = "__uncaptured__"
        self._charge_plan_startup_baseline_date: date | None = None

        seen_ports: dict[str, str] = {}
        for dev_cfg in devices_cfg:
            if not dev_cfg.get("enabled", True):
                LOG.info("skipping disabled device %s", dev_cfg.get("name"))
                continue
            name = dev_cfg.get("name")
            if not name:
                raise SystemExit("every device needs a 'name'")
            if name in self.tags:
                # Two devices with the same name would publish to the same
                # topic and silently overwrite each other.
                raise SystemExit(f"duplicate device name {name!r} -- names must be unique")
            port = dev_cfg.get("port")
            if port:
                # Used to be implicitly caught by docker-compose's explicit
                # per-device mapping; that mapping is gone now that the
                # container can see any attached USB-serial adapter (see
                # devconfig.py), so this has to be checked here instead.
                if port in seen_ports:
                    raise SystemExit(f"devices {seen_ports[port]!r} and {name!r} both claim port {port!r}")
                seen_ports[port] = name

            tags = dict(dev_cfg.get("tags", {}))
            # Promote a few common fields so they don't have to be duplicated
            # under tags:. Explicit tags win.
            for k in ("model", "role"):
                if k in dev_cfg and k not in tags:
                    tags[k] = dev_cfg[k]
            tags.setdefault("device", name)
            self.tags[name] = tags
            self.intervals[name] = float(dev_cfg.get("poll_interval", devconfig.DEFAULT_POLL_INTERVAL))

            dtype = dev_cfg.get("type", "modbus")
            if dtype == "modbus":
                with open(dev_cfg["register_map"]) as f:
                    regmap = yaml.safe_load(f)
                self.devices.append(InverterDevice(dev_cfg, regmap, tz=site_cfg.get("tz") or "UTC"))
            elif dtype == "jbd":
                self.devices.append(JbdDevice(dev_cfg))
            elif dtype == "eg4ll":
                self.devices.append(Eg4LlDevice(dev_cfg))
            else:
                raise SystemExit(f"unknown device type {dtype!r} for {dev_cfg.get('name')}")

        if not self.devices:
            raise SystemExit("no enabled devices in config")

        for n, t in self.tags.items():
            LOG.info("device %-12s tags=%s poll=%ss", n, t, self.intervals[n])

    def stop(self):
        self._stop.set()

    # Total un-sampled time a rebuilt count may contain and still be
    # trusted. A deploy restart costs ~20-30 s of samples, which at even a
    # 30 A bank current is under 0.3 Ah -- irrelevant. Four hours of a pack
    # being unplugged for BMS work is not, and must not be papered over.
    COULOMB_RESTORE_MAX_GAP_S = 300.0
    # Attempts and spacing for the rebuild above. Covers InfluxDB taking its
    # time to accept queries when the whole stack restarts together, without
    # retrying so long that a genuinely absent anchor keeps the task alive.
    COULOMB_RESTORE_ATTEMPTS = 6
    COULOMB_RESTORE_RETRY_S = 10

    async def _restore_coulomb(self):
        """Rebuild each pack's amp-hour count from InfluxDB at startup.

        The counter lives in memory, so without this every restart dropped
        it and the pack stayed unusable until its next full charge. On a
        system deployed to several times a day that made it almost never
        usable -- which is a poor reason to lose a number whose inputs were
        all written to InfluxDB as they happened. Rebuilt here instead:
        find the last full charge, integrate current forward from it.

        Best-effort by design, but not one-shot. A pack with no recent
        full charge is simply left unanchored as before -- the live counter
        anchors it at its next one -- while a pack whose rebuild could not
        be *reached* is retried in the background. A failure here must
        never stop the poller starting, and must never delay it either,
        which is why only the first attempt is awaited.
        """
        ic = self.influx_cfg
        if not ic.get("token"):
            LOG.warning("coulomb restore: no InfluxDB token, counters start "
                        "from zero and anchor at their next full charge")
            return
        packs = [d for d in self.devices
                 if (self.tags.get(d.name) or {}).get("role") == "battery"]
        if not packs:
            LOG.warning("coulomb restore: no battery devices configured")
            return

        # Retried, because the common restart is the whole compose stack
        # coming up at once and InfluxDB is not accepting queries for the
        # first few seconds of that. On 2026-10-11 every container started
        # within 93 ms of the others, the restore ran ~2.5 s later against
        # an Influx that was still booting, every query failed, and all
        # three packs spent the day counting up from zero -- reading 6 Ah
        # at 82% SOC -- because this only ever got one attempt.
        # Concurrently: each rebuild is a couple of Influx queries over a
        # day or so of one pack's history, and doing them in series would
        # add their latencies to every startup for no reason.
        pending = await self._try_restore(ic, packs)
        if pending:
            # Retried, because the usual restart is the whole compose stack
            # coming up at once, and InfluxDB is not accepting queries for
            # the first seconds of that. On 2026-10-11 every container
            # started within 93 ms of the others, this ran ~2.5 s later
            # against an Influx still booting, every query failed, and all
            # three packs spent the day counting up from zero -- reading
            # 6 Ah at 82% SOC -- because it only ever got one attempt.
            # Backgrounded so a slow or absent Influx delays nothing.
            self._coulomb_retry_task = asyncio.ensure_future(
                self._retry_restore(ic, pending))

    async def _try_restore(self, ic: dict, packs: list) -> list:
        """One pass over `packs`. Returns those worth another attempt."""
        results = await asyncio.gather(
            *(self._restore_one_coulomb(ic, d) for d in packs),
            return_exceptions=True)
        pending = []
        for dev, r in zip(packs, results):
            if isinstance(r, BaseException):
                LOG.warning("coulomb restore: %s raised %s: %s",
                            dev.name, type(r).__name__, r)
                pending.append(dev)
            elif r is False:
                pending.append(dev)
        return pending

    async def _retry_restore(self, ic: dict, pending: list):
        """Keep retrying the packs that could not be reached, then stop.

        Bounded: a handful of attempts covers a stack restart, and past
        that the live counter's own anchoring is the right answer anyway.
        """
        for attempt in range(2, self.COULOMB_RESTORE_ATTEMPTS + 1):
            LOG.warning("coulomb restore: %s unresolved, retrying in %ds "
                        "(attempt %d/%d)",
                        ", ".join(d.name for d in pending),
                        self.COULOMB_RESTORE_RETRY_S, attempt,
                        self.COULOMB_RESTORE_ATTEMPTS)
            try:
                await asyncio.sleep(self.COULOMB_RESTORE_RETRY_S)
            except asyncio.CancelledError:
                return
            pending = await self._try_restore(ic, pending)
            if not pending:
                return
        LOG.warning("coulomb restore: giving up on %s -- they will anchor at "
                    "their next full charge",
                    ", ".join(d.name for d in pending))

    async def _restore_one_coulomb(self, ic: dict, dev) -> bool:
        """One pack's rebuild. Never raises on a failed rebuild -- a pack
        left unanchored is the pre-existing behaviour, and no failure to
        reconstruct history is worth refusing to start the poller over.

        Returns True once this pack is settled (seeded, or known to have no
        anchor to seed from) and False if the attempt failed in a way a
        retry could fix, which is what drives the retry loop above. Every
        path says why in the log: this returning in silence is exactly
        what made the 2026-10-11 startup race take a morning to find."""
        # A live full charge beats anything reconstructed from history, so
        # don't let a late retry overwrite one. seed_coulomb() leaves
        # was_full False, so it being set means a real poll anchored it.
        st = (self.derive_state._coulomb or {}).get(dev.name) or {}
        if st.get("was_full"):
            LOG.warning("coulomb restore: %s anchored itself at a full charge "
                        "while this was retrying -- keeping the live count", dev.name)
            return True

        nominal = derive.last_value(self.derive_state, dev.name, "nominal_ah")
        if not nominal:
            # Nothing polled yet this process, so fall back to the last
            # nominal_ah this pack reported to InfluxDB.
            try:
                nominal = await influx_query.last_value(
                    self._http, ic["url"], ic["token"], ic["org"], ic["bucket"],
                    "battery", {"device": dev.name}, "nominal_ah")
            except Exception as e:
                LOG.warning("coulomb restore: %s nominal_ah lookup failed "
                            "(%s: %s)", dev.name, type(e).__name__, e)
                return False
        if not nominal:
            LOG.warning("coulomb restore: %s has no nominal_ah on record yet "
                        "-- nothing to size a count against", dev.name)
            return False
        try:
            r = await influx_query.coulomb_since_anchor(
                self._http, ic["url"], ic["token"], ic["org"], ic["bucket"],
                dev.name, float(nominal),
                derive.COULOMB_ANCHOR_SOC, derive.COULOMB_ANCHOR_CELL_MV,
                derive.COULOMB_ANCHOR_NOMINAL_FRAC, derive.MAX_DT_S)
        except Exception as e:
            LOG.warning("coulomb restore: %s rebuild query failed (%s: %s)",
                        dev.name, type(e).__name__, e)
            return False
        if r is None:
            LOG.warning("coulomb restore: %s has no full charge in history "
                        "-- will anchor at its next one", dev.name)
            return True      # settled: retrying cannot conjure an anchor
        trusted = r["gap_s"] <= self.COULOMB_RESTORE_MAX_GAP_S
        self.derive_state.seed_coulomb(dev.name, r["ah"], r["anchor_ts"], trusted)
        LOG.warning("coulomb restore: %s = %.2f Ah from anchor %.1fh ago "
                    "(%d samples, %.0fs unsampled)%s",
                    dev.name, r["ah"], (time.time() - r["anchor_ts"]) / 3600,
                    r["samples"], r["gap_s"],
                    "" if trusted else " -- too much missing, left unanchored")
        return True

    async def run(self):
        m = self.mqtt_cfg
        async with aiohttp.ClientSession() as http:
            self._http = http
            await self._restore_coulomb()
            while not self._stop.is_set():
                try:
                    async with aiomqtt.Client(
                        hostname=m["host"],
                        port=m.get("port", 1883),
                        username=m.get("username") or None,
                        password=m.get("password") or None,
                        identifier=m.get("client_id", "eg4poll"),
                    ) as mqtt:
                        LOG.info("MQTT connected to %s:%s", m["host"], m.get("port", 1883))
                        # Every interval group gets its own tick loop, plus
                        # the command listener and the forecast timer, all
                        # concurrent: a command must not wait for the next
                        # poll, and a slow device on one interval must not
                        # delay a fast device on another.
                        groups: dict[float, list[InverterDevice]] = {}
                        for dev in self.devices:
                            groups.setdefault(self.intervals[dev.name], []).append(dev)
                        LOG.warning("poll groups: %r",
                                    {k: [d.name for d in v] for k, v in groups.items()})
                        coros = [self._loop(mqtt, interval, devs) for interval, devs in groups.items()]
                        coros.append(self._commands(mqtt))
                        coros.append(self._forecast_loop(mqtt))
                        coros.append(self._automation_loop(mqtt))
                        coros.append(self._charge_plan_loop(mqtt))
                        tasks = [asyncio.ensure_future(c) for c in coros]
                        # _commands blocks on `async for msg in mqtt.messages`,
                        # which nothing about self._stop being set can ever
                        # unblock on its own -- a plain gather() would hang
                        # past shutdown waiting for it. Race everything
                        # against the stop event instead, and actually cancel
                        # (not just wait for) whatever is still running.
                        stop_waiter = asyncio.ensure_future(self._stop.wait())
                        try:
                            done, _ = await asyncio.wait(
                                [stop_waiter, *tasks], return_when=asyncio.FIRST_COMPLETED)
                            if stop_waiter not in done:
                                for t in done:
                                    exc = t.exception()
                                    if exc:
                                        raise exc
                        finally:
                            stop_waiter.cancel()
                            for t in tasks:
                                if not t.done():
                                    t.cancel()
                            await asyncio.gather(*tasks, return_exceptions=True)
                    if self._stop.is_set():
                        break
                except Exception as e:
                    if self._stop.is_set():
                        break
                    LOG.warning("MQTT connection lost (%s); retrying in 5s", e)
                    try:
                        await asyncio.wait_for(self._stop.wait(), timeout=5)
                    except asyncio.TimeoutError:
                        pass
            # Before the HTTP session this borrows closes under it.
            t = self._coulomb_retry_task
            if t is not None and not t.done():
                t.cancel()
                await asyncio.gather(t, return_exceptions=True)

    async def _commands(self, mqtt):
        """Listen on <base>/<device>/set and apply validated writes.

        Payload:
            {"key": "set_ac_charge_current", "value": 40, "dry_run": false,
             "session_id": "...", "request_id": "optional"}

        session_id must currently hold the arm lock (see app/armlock.py,
        POST /api/arm) for anything other than a dry run -- solar_settings.html
        arms through that HTTP endpoint before it ever publishes a real
        write, so only one browser tab, anywhere, can have live commands
        land at a time. dry_run is exempt: it never touches the bus, so
        there is nothing for a second concurrent session to conflict with.

        Result is published to <base>/<device>/set/result, always -- including
        on rejection, so a UI never has to guess whether a command was seen.
        """
        topic = f"{self.base_topic}/+/set"
        await mqtt.subscribe(topic)
        LOG.info("listening for commands on %s", topic)

        async for msg in mqtt.messages:
            parts = str(msg.topic).split("/")
            if len(parts) < 3 or parts[-1] != "set":
                continue
            name = parts[-2]
            dev = next((d for d in self.devices if d.name == name), None)

            try:
                cmd = json.loads(msg.payload.decode())
            except Exception as e:
                LOG.warning("bad command payload on %s: %s", msg.topic, e)
                continue

            rid = cmd.get("request_id")
            key = cmd.get("key")
            val = cmd.get("value")
            dry = bool(cmd.get("dry_run", False))
            session_id = cmd.get("session_id")

            async def reply(res):
                res = dict(res, request_id=rid, ts=round(time.time(), 3))
                await mqtt.publish(f"{self.base_topic}/{name}/set/result",
                                   json.dumps(res, separators=(",", ":")))

            if dev is None:
                await reply({"ok": False, "error": f"unknown device {name!r}"})
                continue
            if not hasattr(dev, "write_holding"):
                await reply({"ok": False, "error": f"{name} does not support writes"})
                continue
            if not dry and not self.armlock.check(session_id):
                await reply({"ok": False, "error": "not armed -- arm this session via POST /api/arm first"})
                continue

            LOG.warning("command %s %s=%r dry_run=%s rid=%s",
                        name, key, val, dry, rid)
            try:
                if key == "sync_time":
                    res = ({"ok": True, "dry_run": True, "key": "sync_time"}
                           if dry else await dev.sync_time())
                else:
                    res = await dev.write_holding(key, val, dry_run=dry)
            except Exception as e:
                res = {"ok": False, "error": f"{type(e).__name__}: {e}"}
            await reply(res)

    async def _loop(self, mqtt, interval: float, devices: list[InverterDevice]):
        # Align ticks to wall-clock multiples of the interval so samples land
        # on predictable boundaries -- makes cross-source comparison in Influx
        # much easier to reason about.
        while not self._stop.is_set():
            now = time.time()
            next_tick = (now // interval + 1) * interval
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=next_tick - now)
                break
            except asyncio.TimeoutError:
                pass

            tick_ts = next_tick

            # Poll every device on this interval concurrently off the same
            # tick, and publish each one the moment IT finishes rather than
            # waiting for the slowest. A single slow Modbus read (a
            # timeout-and-retry can take 3 s against a 375 ms median) would
            # otherwise stall MQTT for every device -- the fast packs would
            # sit finished-but-unpublished. tick_ts still ties the samples
            # together for the downstream join; only delivery is decoupled.
            async def poll_and_publish(dev):
                try:
                    res = await dev.poll(tick_ts)
                except Exception as e:
                    LOG.error("%s: poll raised %s", dev.name, e)
                    return

                res["tags"] = self.tags.get(dev.name, {})
                topic = f"{self.base_topic}/{dev.name}/state"
                try:
                    await mqtt.publish(
                        topic, json.dumps(res, separators=(",", ":")),
                        qos=0, retain=False,
                    )
                except Exception as e:
                    LOG.warning("publish failed for %s: %s", dev.name, e)
                    raise

                v = res["values"]
                soc = v.get("battery_soc", v.get("soc"))
                elapsed = (res["read_ts"] - res["tick_ts"]) * 1000
                extra = ""
                if v.get("pv1_power") is not None:
                    extra = (f" pv={v['pv1_power']}W"
                             f" chg={v.get('battery_charge_w')}W"
                             f" dis={v.get('battery_discharge_w')}W")
                elif v.get("voltage") is not None:
                    mv = v.get("cells_mv") or []
                    d = f" delta={max(mv) - min(mv)}mV" if mv else ""
                    extra = f" {v['voltage']}V {v.get('current')}A{d}"
                # Flag a read that ate a meaningful slice of the tick budget.
                slow = "  SLOW" if elapsed > interval * 1000 * 0.5 else ""
                LOG.info(
                    "%s: %d/%d ok, %.0fms, soc=%s%%%s%s",
                    dev.name, res["spans_ok"], res["spans_total"],
                    elapsed, soc, extra, slow,
                )

                await self._derive_and_publish(mqtt, res)

            results = await asyncio.gather(
                *(poll_and_publish(d) for d in devices),
                return_exceptions=True,
            )
            # A publish failure bubbles out so the outer loop reconnects MQTT.
            for r in results:
                if isinstance(r, Exception):
                    raise r

            # Bank aggregation AFTER the whole group has landed, not from
            # inside each device's own poll_and_publish -- calling it there
            # meant whichever pack finished first (usually lls_1, the
            # fastest read) joined against the OTHER packs' state from the
            # tick before, since they hadn't updated yet. That 5s-stale
            # partial join (2 of 3 packs, wrong Ah total) got published just
            # as validly as the correct one moments later, and since
            # _run_charge_plan's own bank_join() call could land on either,
            # the charge plan's "Bank: X / Y Ah" occasionally showed only
            # two packs' worth. Every device in this tick has now committed
            # to derive_state, so this is the first point where a join is
            # guaranteed to see the full group, not a partial one.
            await self._publish_bank(mqtt)

    async def _derive_and_publish(self, mqtt, envelope: dict):
        """PV correction, energy integration, cell math -- everything
        poller.py deliberately does not compute at the point of reading a
        register. See derive.py. Publishes energy/derived/<device> and
        writes the same points to InfluxDB. Bank aggregation is NOT done
        here -- see _loop's call to _publish_bank, once per tick after
        every device in the group has landed, not per-device from here."""
        try:
            out = derive.transform(self.derive_state, envelope)
        except Exception as e:
            LOG.error("%s: derive failed: %s", envelope["device"], e)
            return
        if out is None:
            return

        derived_topic = f"{self.base_topic}/derived/{envelope['device']}"
        # tags ride along so an external consumer (the Node-RED relay in
        # node_red_flow/) can write the same Influx points this poller does
        # without re-deriving role/device from the topic name.
        payload = dict(out["fields"], tick_ts=out["tick_ts"], tags=out["tags"])
        payload.update(out["cell_fields"])
        try:
            await mqtt.publish(derived_topic, json.dumps(payload, separators=(",", ":")), qos=0, retain=False)
        except Exception as e:
            LOG.warning("derived publish failed for %s: %s", envelope["device"], e)

        points = [{"measurement": out["measurement"], "tags": out["tags"],
                   "fields": out["fields"], "timestamp": out["tick_ts"]}]
        # Per-cell voltages go to their own measurement -- the least likely
        # thing anyone wants at full resolution a year from now, so they can
        # be dropped independently without touching SOC/current/temp history.
        if out["cell_fields"]:
            points.append({"measurement": "battery_cells", "tags": out["tags"],
                            "fields": out["cell_fields"], "timestamp": out["tick_ts"]})
        await self._write_influx(points)

    async def _publish_bank(self, mqtt):
        """derive.bank_join(), computed and published once per poll tick --
        see _loop's call site for why this can't live inside
        _derive_and_publish (called once per DEVICE, mid-tick) without
        racing its own inputs.

        Also caches the result to self._last_bank regardless of outcome
        (including None) -- _run_charge_plan reads THAT instead of calling
        bank_join() itself, for the same reason charge_plan_loop reads
        self._last_forecast instead of re-fetching: this is the only call
        site guaranteed to run after every device in the tick has actually
        landed in derive_state, so it's the only bank_join() call that
        can't catch a straddled, still-mid-update snapshot. A DIRECT call
        from _run_charge_plan looked harmless (bank_join() is a plain
        synchronous read) but wasn't -- charge_plan_loop's own timer runs
        completely unsynchronized from the poll loop's, so occasionally it
        would land in the ~100-200ms window where the fastest pack
        (usually lls_1) had already updated for this cycle but the others
        hadn't yet, seeing them still at the PREVIOUS cycle's tick_ts --
        a full poll interval stale, past MAX_SKEW_S, so bank_join()
        returned None even though nothing was actually wrong. Worse, once
        that happened, the loop's post-restart FAST_RETRY_S (5s) cadence
        matches this setup's own 5s poll interval closely enough that the
        two timers could stay phase-locked for a long time -- the same bad
        relative timing recurring tick after tick, not a one-off blip --
        which is how an anchor could go unwritten for 90+ minutes straight
        rather than just an occasional missed tick."""
        bank = derive.bank_join(self.derive_state)
        self._last_bank = bank
        if bank is None:
            return
        bank_topic = f"{self.base_topic}/derived/bank"
        bank_payload = dict(bank["fields"], tick_ts=bank["tick_ts"], tags=bank["tags"])
        try:
            await mqtt.publish(bank_topic, json.dumps(bank_payload, separators=(",", ":")), qos=0, retain=False)
        except Exception as e:
            LOG.warning("bank publish failed: %s", e)
        await self._write_influx([{"measurement": "bank", "tags": bank["tags"],
                                    "fields": bank["fields"], "timestamp": bank["tick_ts"]}])

    async def _write_influx(self, points: list[dict]):
        if not self.influx_cfg.get("token"):
            return  # not configured -- MQTT publish still happened regardless
        try:
            await influx_write.write_points(
                self._http, self.influx_cfg["url"], self.influx_cfg["token"],
                self.influx_cfg["org"], self.influx_cfg["bucket"], points,
            )
        except Exception as e:
            # Influx is history; MQTT is the live path. A write failure here
            # should never take the poll/publish loop down with it.
            LOG.warning("influx write failed: %s", e)

    async def _forecast_loop(self, mqtt):
        lat, lon = self.site_cfg.get("lat"), self.site_cfg.get("lon")
        tz = self.site_cfg.get("tz") or "UTC"
        if lat is None or lon is None:
            LOG.warning("forecast disabled -- set site lat/lon on the Config page")
            # Wait for shutdown rather than returning: run() races every task
            # against self._stop with FIRST_COMPLETED and treats whichever one
            # finishes first as "the connection broke, reconnect" -- this task
            # finishing early (a normal, expected state, not a failure) would
            # otherwise tear down MQTT and every other task on a tight loop,
            # forever, the moment site coordinates are unset.
            await self._stop.wait()
            return

        # Was hourly (matching the original inject timing) until
        # charge_plan's continuous preview (_charge_plan_loop, ticking
        # every 60s) started sitting next to it -- battery state there is
        # always fresh (every ~5s poll), so an hour-stale forecast made the
        # preview's amps figure visibly drift over the hour for a reason
        # that had nothing to do with the plan actually changing: solar's
        # side of the equation just hadn't moved in up to 59 minutes.
        # 15 minutes keeps that gap small without hitting Open-Meteo
        # anywhere near as often as the battery side updates -- the
        # forecast itself doesn't move much faster than that anyway.
        FORECAST_INTERVAL_S = 900
        # Right after a restart (e.g. the one a Config-page save triggers),
        # self._last_forecast is None until the first fetch below actually
        # lands -- every solar figure charge_plan shows (solar_kwh,
        # solar_hours, and everything derived from them) reads as 0 until
        # then. There used to be a flat 20s wait before even trying, and if
        # that one attempt failed for any reason (DNS not up yet this soon
        # after container start, a transient Open-Meteo hiccup -- see the
        # 503 in this project's own history), nothing retried for a full
        # FORECAST_INTERVAL_S (15 minutes), which is what "solar estimate
        # took a long time to load after a save and restart" was. Same
        # fix as _charge_plan_loop's FAST_RETRY_S: try immediately, and on
        # failure keep retrying every FAST_RETRY_S instead of waiting out
        # the normal cadence, until the first fetch actually succeeds.
        FAST_RETRY_S = 5
        fetched_since_start = False

        while not self._stop.is_set():
            try:
                raw = await forecast.fetch_raw(self._http, lat, lon, tz)
                result = forecast.model(raw, tz)
                self._last_forecast = result
                fetched_since_start = True
                f = result["fields"]

                topic = f"{self.base_topic}/derived/forecast"
                payload = dict(f, tick_ts=result["tick_ts"], series=result["series_for_mqtt"])
                # RETAINED, unlike the live state topics -- this publishes
                # only every FORECAST_INTERVAL_S, so a page loaded in
                # between would otherwise see nothing. A slightly-old
                # forecast is still correct, unlike a stale power reading.
                await mqtt.publish(topic, json.dumps(payload, separators=(",", ":")), qos=0, retain=True)

                points = [{"measurement": "forecast", "tags": {"role": "forecast", "source": "open-meteo"},
                           "fields": f, "timestamp": result["tick_ts"]}]
                points += result["hourly_points"]
                await self._write_influx(points)

                LOG.info("forecast: now=%sW today=%.2fkWh remaining=%.2fkWh tomorrow=%.2fkWh",
                          f["forecast_w"], f["forecast_today_kwh"],
                          f["forecast_remaining_kwh"], f["forecast_tomorrow_kwh"])
            except Exception as e:
                LOG.warning("forecast fetch failed: %s", e)

            interval = FORECAST_INTERVAL_S if fetched_since_start else FAST_RETRY_S
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=interval)
                break
            except asyncio.TimeoutError:
                pass

    async def _automation_loop(self, mqtt):
        """Rule-table automations for writable inverter settings -- see
        app/automation.py for the schema and evaluation semantics.

        Checked once at startup (so a setting left wrong by a restart gets
        corrected quickly, not up to a minute late) and every CHECK_S
        after. Writes go through InverterDevice.write_holding() directly,
        in-process -- the same validated path (writable: true, min/max,
        read-back verification) manual commands use, deliberately bypassing
        the arm-lock (see the module docstring for why).
        """
        CHECK_S = 60
        last_applied: dict[str, object] = {}   # automation name -> value last written

        while not self._stop.is_set():
            autos = self.automations_cfg
            if autos:
                tz = self.site_cfg.get("tz") or "UTC"
                now = datetime.now(ZoneInfo(tz))
                holidays = automation.parse_holidays(self.site_cfg.get("holidays"))

                for auto in autos:
                    if not auto.get("enabled", True):
                        continue
                    name = auto.get("name") or auto.get("key") or "automation"
                    value = automation.evaluate(auto.get("rules") or [], now, holidays)
                    if value is None or last_applied.get(name) == value:
                        continue   # no matching rule, or already applied -- nothing to do

                    dev = next((d for d in self.devices if d.name == auto.get("device")), None)
                    if dev is None or not hasattr(dev, "write_holding"):
                        LOG.warning("automation %r: device %r not found or not writable",
                                    name, auto.get("device"))
                        continue

                    result = await dev.write_holding(auto.get("key"), value)
                    if result.get("ok"):
                        last_applied[name] = value
                        LOG.warning("automation %r: %s -> %s (%s)",
                                    name, auto.get("key"), value, dev.name)
                    else:
                        LOG.warning("automation %r: write failed: %s", name, result.get("error"))

                    payload = dict(result, automation=name, ts=round(time.time(), 3))
                    await mqtt.publish(f"{self.base_topic}/{dev.name}/set/result",
                                        json.dumps(payload, separators=(",", ":")))

            try:
                await asyncio.wait_for(self._stop.wait(), timeout=CHECK_S)
                break
            except asyncio.TimeoutError:
                pass

    async def _charge_plan_loop(self, mqtt):
        """Grid-charge-current planner -- see app/charge_planner.py for the
        formula and rationale. Publishes a live PREVIEW every CHECK_S
        regardless of charge_plan.enabled, so the settings-page tile and
        config.html's readout always show what the formula would compute
        right now, not just after it has actually run once. The ACTUAL
        write only happens once per ANCHOR per day (see below) and only
        when enabled -- poll-based like _automation_loop above, so a
        restart near any anchor doesn't miss that write. Which anchors
        have already run today is persisted to disk (see
        _load_charge_plan_anchors), not just held in memory -- otherwise
        every restart (including the one an unrelated Config-page save
        triggers) would forget it already ran and immediately redo
        whichever anchor is current, nudging the register for no reason
        related to the plan itself.

        An "anchor" is a clock time the plan re-evaluates at: always 00:00
        (the estimate), plus every time in charge_plan.recompute_times
        (each an actual-data recompute -- e.g. 10:00/11:00/12:00/13:00, so
        an early over/under-estimate gets corrected through the window
        instead of locking in whatever 10:00 alone produced). "Slot" is
        which FAMILY the current anchor belongs to: "midnight" for 00:00
        (usage_ah is an estimate), "recompute" for any recompute_times
        entry (usage_ah is actual-so-far, i.e. 0 -- see
        _charge_plan_usage_ah). The preview and the real write share this
        same classification -- a preview checked a minute before an
        anchor and the write that fires a minute after it use the
        identical formula, just one didn't touch the register.

        Once today's own kind's LAST off-peak window has ended (14:00 in
        the worked example, whichever of window 1/2 ends later), there is
        nothing left to compute for today -- the current anchor would
        otherwise stay frozen at whatever the last recompute produced,
        with hours_remaining stuck at (or near) 0, for the rest of the
        day. Rather than show that increasingly stale snapshot until
        actual midnight, the preview switches to previewing TOMORROW's
        midnight run instead: same formula, `today` advanced by one day,
        from_t back to 00:00. This is preview-only (write is always
        False here) -- the real midnight run for tomorrow fires on its
        own via the normal anchor logic the moment the calendar date
        actually rolls over, using the exact same historical-estimate
        lookup (previous_day_of_kind), which by then finds today's own
        just-finished data. Tomorrow's solar forecast is already present
        in the same fetch (Open-Meteo's response covers ~3 days ahead,
        see forecast.py's HOURS/forecast_days) -- no separate lookahead
        fetch or same-day-as-fallback needed.

        A write fires ONLY on a live-observed anchor transition -- the
        current anchor actually changing while this loop keeps running --
        never as a startup catch-up. 00:00 is no longer implicitly
        included either: charge_plan.recompute_times is now the complete,
        user-controlled list of compute times (add "00:00" to it for a
        midnight run). Before any of today's configured times has passed,
        `current` is None and nothing writes -- see the None handling
        below. self._charge_plan_startup_baseline (captured once per real
        process lifetime -- on self, not a loop-local, since this whole
        coroutine is recreated on every MQTT reconnect too, see
        Runner.__init__) records whatever anchor was ALREADY current at
        that first capture, so that anchor is never retroactively written
        just because the process (or an internal MQTT reconnect) happened
        to start observing after it had already passed (e.g. the restart
        a config save triggers landing a few minutes after an anchor the
        new config just added, which was never really "hit" live) -- the
        loop simply arms itself with that as a baseline and waits for the
        NEXT genuine transition. ran_anchors (persisted across restarts,
        see _load_charge_plan_anchors) is still what
        allows retrying a transition that WAS live-observed but failed to
        actually write (bank data not ready, register write rejected,
        etc.) until it succeeds, without re-consuming it once it does --
        the two mechanisms are complementary, not redundant: the baseline
        guard is about never starting a write that was never triggered
        live in the first place; ran_anchors is about finishing one that
        was.
        """
        CHECK_S = 60
        # Right after a restart (e.g. the config-save restart triggered by
        # changing a charge_plan value on the Config page), the very first
        # tick almost always bails out of _run_charge_plan early -- the
        # battery/inverter polls haven't landed their first reading yet, so
        # "bank Ah not available" -- and publishes nothing at all. Without
        # this, the retained MQTT topic just sits on its stale pre-restart
        # value for up to a full CHECK_S (60s), which is what made "the
        # settings page takes 60 seconds to update" visible. Once ANY tick
        # since this loop started has actually published, fall back to the
        # normal 60s cadence -- this is purely about the first-published-
        # value latency after a (re)start, not about polling faster forever.
        FAST_RETRY_S = 5
        # Restored from disk, not reset to empty -- see
        # _load_charge_plan_anchors's comment above for why.
        ran_today_date, ran_anchors = _load_charge_plan_anchors()
        published_since_start = False

        while not self._stop.is_set():
            cfg = self.charge_plan_cfg
            if cfg.get("device") and cfg.get("key"):
                try:
                    tz = self.site_cfg.get("tz") or "UTC"
                    zone = ZoneInfo(tz)
                    now = datetime.now(zone)
                    today = now.date()
                    holidays = automation.parse_holidays(self.site_cfg.get("holidays"))

                    if ran_today_date != today:
                        ran_today_date, ran_anchors = today, set()
                        _save_charge_plan_anchors(ran_today_date, ran_anchors)

                    today_kind = automation.day_kind(today, holidays)
                    todays_windows = charge_planner.windows_for_kind(cfg.get("windows") or {}, today_kind)
                    todays_last_end = max((e for _, e in todays_windows), default=None)

                    if todays_last_end is not None and now.time() >= todays_last_end:
                        # Today's off-peak cycle is over -- preview
                        # tomorrow's midnight run instead of a stale
                        # "nothing left" snapshot. Never writes: tomorrow's
                        # real midnight anchor handles that on its own once
                        # the date actually changes.
                        plan_date = today + timedelta(days=1)
                        slot, from_t, write, current = "midnight", charge_planner.parse_hhmm("00:00"), False, None
                    else:
                        plan_date = today
                        recompute_times = cfg.get("recompute_times") or (
                            [cfg["recompute_at"]] if cfg.get("recompute_at") else ["10:00"])
                        # 00:00 is NOT implicitly added -- recompute_times is
                        # now the complete, user-controlled list of compute
                        # times (add "00:00" to it explicitly for a midnight
                        # run). Current anchor = the latest one at/before now,
                        # or None if today's first one hasn't arrived yet.
                        anchors = sorted(set(recompute_times), key=charge_planner.parse_hhmm)
                        past = [a for a in anchors if charge_planner.parse_hhmm(a) <= now.time()]
                        current = max(past, key=charge_planner.parse_hhmm) if past else None
                        # "midnight" slot = today's FIRST configured anchor,
                        # whatever clock time that actually is -- NOT a
                        # literal "00:00" string match. A config with
                        # "00:27" (or any other) as its earliest entry, not
                        # exactly "00:00", used to silently fall through to
                        # "recompute" for its first-of-the-day run: usage_ah
                        # forced to 0 instead of estimated, and
                        # window1_target_pct never applying at all --
                        # producing a blended whole-day rate at a time meant
                        # to be Window 1's own, with no error or warning.
                        slot = "midnight" if current == anchors[0] else "recompute"

                        # Hours/solar remaining count down continuously from
                        # the ACTUAL clock, not from whichever anchor is
                        # "current" -- the anchor only gates usage_ah (via
                        # slot, above) and how often a write is allowed
                        # (below); freezing from_t at the anchor made the
                        # preview's "hours remaining" (and the solar window
                        # it clips to) sit fixed at the full window duration
                        # for however long until the NEXT anchor, instead of
                        # reflecting how much of today's window has already
                        # gone by.
                        from_t = now.time()

                    # Arm the startup guard on this process's FIRST tick,
                    # whichever branch above it took -- whatever anchor is
                    # already current right now must never be treated as a
                    # live transition. Lives on self, not a local -- see
                    # Runner.__init__'s comment on why (this coroutine is
                    # recreated on every MQTT reconnect, not only a real
                    # restart). This used to sit inside the else-branch
                    # only, so a process that started AFTER today's last
                    # window had ended spent the whole evening in the
                    # preview-tomorrow branch without ever arming, then
                    # armed on its first post-midnight tick -- pinning
                    # "00:00" itself as "already current at boot" and never
                    # writing it. The config-save restart that a Config-page
                    # edit in the evening triggers made that the common
                    # case, not a corner. Capturing None here in the evening
                    # branch is the correct baseline: no anchor was in
                    # progress at boot, so midnight IS a live transition.
                    if self._charge_plan_startup_baseline == "__uncaptured__":
                        self._charge_plan_startup_baseline = current
                        self._charge_plan_startup_baseline_date = today
                    # None (no anchor reached yet today, or the preview-
                    # tomorrow branch) never writes. Nor does whatever
                    # anchor this process's startup baseline pinned as
                    # "already current at boot, not a live transition".
                    is_startup_baseline = (current is not None
                                            and today == self._charge_plan_startup_baseline_date
                                            and current == self._charge_plan_startup_baseline)
                    write = (current is not None and bool(cfg.get("enabled"))
                             and current not in ran_anchors and not is_startup_baseline)

                    published, applied = await self._run_charge_plan(
                        mqtt, cfg, slot, plan_date, zone, holidays, from_t, write)
                    if published:
                        published_since_start = True
                    # Only consume the anchor on a CONFIRMED successful
                    # write -- same retry-until-it-works behavior
                    # _automation_loop already has. A run that bailed out
                    # early (no bank data yet, right after a restart; no
                    # device found) or a write that reached the register
                    # but failed there returns applied=False, so the very
                    # next tick tries this same anchor again rather than
                    # silently skipping it for the rest of the day.
                    if applied and current is not None:
                        ran_anchors.add(current)
                        _save_charge_plan_anchors(today, ran_anchors)
                except Exception as e:
                    LOG.warning("charge_plan: %s", e)
            else:
                # Not configured -- nothing to fast-retry towards, so don't
                # spin at FAST_RETRY_S forever; treat this like "published".
                published_since_start = True

            # Fast-retry only while nothing has published yet this process
            # lifetime (see FAST_RETRY_S above) -- once something has, fall
            # back to the normal cadence rather than looping every 5s
            # forever for no reason.
            interval = CHECK_S if published_since_start else FAST_RETRY_S
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=interval)
                break
            except asyncio.TimeoutError:
                pass

    async def _charge_plan_usage_ah(self, cfg: dict, kind: str, slot: str, today: date,
                                     zone: ZoneInfo, holidays: set[date],
                                     from_t) -> tuple[float, str | None, float, float]:
        """Returns (usage_ah, usage_source_date, usage_ah_full, usage_fraction)
        -- usage_ah is always usage_ah_full * usage_fraction; the other two
        are kept in the breakdown too so the UI can show the scaling, not
        just the already-scaled result. Only ever an ESTIMATE from the most
        recent comparable day, and only for the midnight slot.

        Once we're at any recompute anchor, usage_window has already
        happened -- its effect is already baked into the live remaining_ah
        (a real measurement, not a projection), so adding it again here
        would double-count that exact drain on top of the deficit that
        already reflects it. There is deliberately no "actual today"
        branch any more: an earlier version measured the actual Ah drawn
        06:00-10:00 today and added THAT into the recompute's needed_ah,
        which silently double-counted it every time (deficit_ah, computed
        from the post-drain remaining_ah, already accounts for the exact
        same Ah). The fix is simply not adding this term back in once
        we're past the window, for either day-kind.

        Before the recompute cut fully zeroes it out, usage_ah is scaled
        DOWN continuously as `from_t` moves through the window itself
        (see charge_planner.usage_fraction_remaining) -- the portion of the
        window already elapsed is real drain already showing up in
        remaining_ah, same reasoning as the recompute cut, just gradual:
        30 minutes into a 06:00-10:00 window, only 3.5 of the 4 hours'
        worth of the estimate is still ahead of us, so only 87.5% of it
        should still be added on top of the deficit."""
        if slot == "recompute":
            return 0.0, None, 0.0, 0.0
        uw = cfg.get("usage_window") or ["06:00", "10:00"]
        u_start, u_end = charge_planner.parse_hhmm(uw[0]), charge_planner.parse_hhmm(uw[1])
        ic = self.influx_cfg
        if not ic.get("token"):
            return 0.0, None, 0.0, 0.0
        try:
            src_day = charge_planner.previous_day_of_kind(today, kind, holidays)
            if src_day is None:
                return 0.0, None, 0.0, 0.0
            ah_start = await influx_query.value_near(
                self._http, ic["url"], ic["token"], ic["org"], ic["bucket"],
                "bank", {"role": "bank"}, "remaining_ah", datetime.combine(src_day, u_start, zone))
            ah_end = await influx_query.value_near(
                self._http, ic["url"], ic["token"], ic["org"], ic["bucket"],
                "bank", {"role": "bank"}, "remaining_ah", datetime.combine(src_day, u_end, zone))
            if ah_start is not None and ah_end is not None:
                usage_ah_full = max(0.0, ah_start - ah_end)
                fraction = charge_planner.usage_fraction_remaining(from_t, u_start, u_end)
                return (round(usage_ah_full * fraction, 2), str(src_day),
                        round(usage_ah_full, 2), round(fraction, 4))
        except Exception as e:
            LOG.warning("charge_plan: usage lookup failed for %s, treating as 0: %s", kind, e)
        return 0.0, None, 0.0, 0.0

    async def _run_charge_plan(self, mqtt, cfg: dict, slot: str, today: date,
                                zone: ZoneInfo, holidays: set[date], from_t, write: bool) -> tuple[bool, bool]:
        """One planner tick -- computes the FULL breakdown for BOTH day
        kinds (weekday and weekend_or_holiday), not just today's, so the
        Config page's preview can show "what would this look like on a
        weekday" and "on a weekend" side by side rather than only
        whichever one today happens to be. Only today's own kind's
        breakdown is ever actually applied to hardware.

        Each kind's breakdown comes from one of two formulas, chosen per
        kind by whether charge_plan.window1_target_pct has an entry for
        it: normally charge_planner.compute() (deficit + an ESTIMATED
        usage_window draw, blended across the whole day); if a target %
        is configured for this kind, charge_planner.compute_target()
        instead, which only ever applies at the midnight slot and targets
        a fixed battery level by Window 1's end directly rather than
        estimating -- see that function's docstring for why (an estimate
        from the most recent comparable day can be badly wrong when
        conditions actually changed, e.g. weather). See the per-kind loop
        below for exactly how each is invoked.

        `today` is the PLAN date, not necessarily the real calendar date:
        _charge_plan_loop passes tomorrow's date here once today's own
        off-peak windows have ended, to preview tomorrow's midnight run
        rather than a stale "nothing left today" snapshot (always with
        write=False -- the real midnight run for tomorrow fires on its
        own once the calendar date actually changes). The returned
        payload flags this explicitly (is_next_day_preview) rather than
        leaving it to be inferred. Every "today"/"today_kind" reference
        below means the PLAN date throughout, not literally today.

        `from_t` is the clock time this run is FROM -- only the portion of
        today's windows at/after that time counts, for both hours_remaining
        and the forecast solar clip, the same for both kinds since it's a
        function of clock time, not day type. This is the ACTUAL current
        time-of-day for an in-progress plan_date (so hours/solar remaining
        count down continuously between anchors, not just at each one), or
        00:00 for a next-day preview (plan_date hasn't started yet, so
        "now" doesn't apply -- see _charge_plan_loop). NOT the same as the
        anchor slot is keyed on below -- slot/usage_ah and the write
        throttle are still governed by the discrete recompute schedule,
        only hours/solar tracking real time.

        A preview run (write=False) reuses the last fetched forecast
        (self._last_forecast, refreshed every FORECAST_INTERVAL_S by
        _forecast_loop) rather than hitting Open-Meteo itself -- this runs
        every CHECK_S, far more often than the forecast itself changes. A
        real write fetches fresh, since that's the one moment per slot
        where the freshest possible number actually matters.

        Returns (published, applied):
          - `published` is whether this tick got far enough to compute and
            publish a breakdown at all -- False only for a bailed-out run
            (no device, no bank data yet, most commonly right after a
            restart before the first battery poll completes). The loop
            uses this to retry FAST (a few seconds) rather than wait out
            the normal CHECK_S until the page shows anything current --
            otherwise a page reload right after a restart (e.g. right
            after saving a config change) can sit on a stale retained
            value for up to a full CHECK_S for no reason other than poor
            luck on timing.
          - `applied` is whether a write was actually CONFIRMED successful
            -- False for a preview, for a bailed-out run, or for a write
            that reached the register but was rejected there. The loop
            uses this (not the `write` it was asked to attempt) to decide
            whether this anchor is done for the day -- a transient
            failure right after a restart must not permanently skip
            today's write the way trusting the input `write` flag alone
            would.
        """
        dev = next((d for d in self.devices if d.name == cfg.get("device")), None)
        if dev is None or not hasattr(dev, "write_holding"):
            LOG.warning("charge_plan: device %r not found or not writable", cfg.get("device"))
            return False, False

        # Read the cache _publish_bank fills once per poll tick, NOT a
        # fresh derive.bank_join(self.derive_state) call here -- see
        # _publish_bank's docstring for why calling it directly from this
        # unsynchronized timer could catch a straddled, still-mid-update
        # snapshot and report "not available" for an extended stretch even
        # though the poll loop's own view was fine the whole time.
        bank = self._last_bank
        if not bank or "remaining_ah" not in bank["fields"] or "nominal_ah" not in bank["fields"]:
            packs = [(name, p["tick_ts"], sorted(p["fields"].keys()))
                     for name, p in self.derive_state._last.items() if p["tags"].get("role") == "battery"]
            LOG.warning("charge_plan: bank Ah not available yet -- skipping this run, will retry (bank=%r packs=%r)",
                        bank, packs)
            return False, False
        # bank_join only compares packs with each other, so once EVERY pack
        # is silent it keeps returning their last readings, however old.
        # Nothing says what the bank holds now, so leave the register alone
        # and retry. The limit is two polls of the slowest pack if that is
        # longer, so a long poll_interval does not look like an outage.
        # abs(): a clock stepped backwards leaves a reading "from the
        # future", whose real age is unknown.
        packs = [n for n, t in self.tags.items() if t.get("role") == "battery"]
        max_age = max([derive.OFFLINE_S, *(2 * self.intervals[n] for n in packs)])
        age = time.time() - bank["tick_ts"]
        if abs(age) > max_age:
            LOG.warning("charge_plan: no battery has answered for %.0fs (limit %.0fs) -- "
                        "skipping this run, will retry", age, max_age)
            return False, False
        # SOME packs silent is different: plan on the rest, since declining to
        # run is worse (see below), but say so. A silent pack that is still
        # wired in takes its share of the charge, so the rate comes out low.
        if write and bank["fields"]["pack_count"] < len(packs):
            LOG.warning("charge_plan: planning on %d of %d batteries (%s Ah nominal) -- "
                        "the rest are not answering",
                        bank["fields"]["pack_count"], len(packs), bank["fields"]["nominal_ah"])
        # Prefer our own amp-hour count over the packs' reported figure.
        #
        # The Cubix packs derive theirs through a factory-broken capacity
        # table and it sticks: measured frozen at 15.49 Ah for 110 minutes
        # on the night of 2026-10-05 while cells fell 3231 -> 3187 mV and
        # current kept flowing, leaving each pack reporting ~10 Ah more
        # charge than it held, right through the overnight low this planner
        # sizes against. The count follows the shunt instead and tracked the
        # EG4 LL-S -- whose own counter is sound -- to within 1 Ah across the
        # same 13.6 hours, so the disagreement is theirs, not ours.
        #
        # Falls back to the reported figure whenever the count is not
        # trustworthy: before its first anchor, or after a sampling gap
        # (coulomb_valid False, see derive.DeriveState.coulomb_count). The
        # fallback is the worse number but it is always present, and a
        # planner that declines to run is worse than one running on the
        # pessimistic input. Which source was used rides along in the
        # published payload rather than being inferred downstream.
        coulomb_ah = bank["fields"].get("coulomb_remaining_ah")
        if bank["fields"].get("coulomb_valid") and isinstance(coulomb_ah, (int, float)):
            remaining_ah, ah_source = coulomb_ah, "counted"
        else:
            remaining_ah, ah_source = bank["fields"]["remaining_ah"], "bms"
        nominal_ah = bank["fields"]["nominal_ah"]

        fresult = None
        lat, lon = self.site_cfg.get("lat"), self.site_cfg.get("lon")
        if write and lat is not None and lon is not None:
            tz_name = self.site_cfg.get("tz") or "UTC"
            # A few quick retries, then the forecast the 15-minute loop
            # already holds, and only then zero. Treating solar as zero is
            # the most expensive way to be wrong: on 2026-10-17 a single
            # Open-Meteo 503 at midnight priced a whole 14-hour weekend
            # window as if no sun would rise, asked for 18 A instead of
            # ~15, and put ~28 Ah more into the bank by 10:00 than solar
            # needed it to -- while a forecast fetched minutes earlier sat
            # unused in self._last_forecast. The cached series carries
            # absolute timestamps and at least 48 h ahead, so a copy up to
            # an hour or so old describes today's window perfectly well.
            for attempt in range(3):
                try:
                    raw = await forecast.fetch_raw(self._http, lat, lon, tz_name)
                    fresult = forecast.model(raw, tz_name)
                    self._last_forecast = fresult   # keep the preview's cache fresh too
                    break
                except Exception as e:
                    LOG.warning("charge_plan: forecast fetch attempt %d/3 failed: %s",
                                attempt + 1, e)
                    if attempt < 2:
                        await asyncio.sleep(10)
            if fresult is None and self._last_forecast is not None:
                fresult = self._last_forecast
                LOG.warning("charge_plan: using the forecast cached by the "
                            "15-minute loop instead of a fresh fetch")
            if fresult is None:
                LOG.warning("charge_plan: no forecast available at all, "
                            "treating solar as 0")
        elif not write:
            fresult = self._last_forecast

        today_kind = automation.day_kind(today, holidays)
        target_pcts = cfg.get("window1_target_pct") or {}
        target2_pcts = cfg.get("window2_target_pct") or {}

        async def solar_for(windows: list) -> tuple[float, float]:
            """(solar_kwh, solar_hours) over just `windows`, from the same
            fresult every kind/window scope this tick shares -- a small
            helper since window1/window2 previews below need this restricted
            to their own single window, same as the full-windows_k callers."""
            if not fresult:
                return 0.0, 0.0
            return (charge_planner.solar_kwh_for_windows(fresult["series"], today, windows, from_t, zone),
                    charge_planner.solar_hours_for_windows(fresult["series"], today, windows, from_t, zone))

        by_kind = {}
        for kind in ("weekday", "weekend_or_holiday"):
            windows_k = charge_planner.windows_for_kind(cfg.get("windows") or {}, kind)
            target_pct = target_pcts.get(kind)
            target2_pct = target2_pcts.get(kind)

            # Window 1 / Window 2 previews -- ALWAYS computed (continuously,
            # from real time, same as everything else) whenever this kind
            # has a target configured, so the Config/Settings pages can
            # show both side by side rather than only whichever one
            # happens to govern the CURRENT slot. window1_calc doubles as
            # the actual midnight-slot write breakdown below (same
            # formula, same inputs) -- computed once here rather than
            # twice. Purely additional otherwise: by_kind[kind]'s own
            # top-level fields still drive the actual write exactly as
            # before; nothing here changes write behavior.
            #
            # Window 1: compute_target() -- shown even outside the
            # midnight slot (it just naturally reads 0 hours remaining
            # once Window 1 has passed, same as any other continuous
            # countdown here).
            #
            # Window 2: restricted to just window 2's own hours, usage_ah
            # forced to 0 -- Window 2 always starts after usage_window
            # ends, so there is never anything to estimate for it, the
            # same reasoning recompute's usage_ah=0 cut uses. With
            # window2_target_pct set for this kind it's compute_target()
            # aiming at that % by Window 2's end; otherwise compute(),
            # which aims at 100% of nominal. This is what a recompute
            # anchor actually computes once it's reached
            # (hours_remaining_from(windows_k, from_t) collapses to
            # Window 2 alone by then anyway); showing it continuously just
            # makes that visible before the anchor, not only after. Only
            # meaningful with a real second window, hence len(...) >= 2.
            window1_calc = window2_calc = None
            if target_pct and windows_k:
                w1 = [windows_k[0]]
                hours_w1 = charge_planner.hours_remaining_from(w1, from_t)
                solar_kwh_w1, solar_hours_w1 = await solar_for(w1)
                window1_calc = charge_planner.compute_target(
                    remaining_ah=remaining_ah, nominal_ah=nominal_ah, target_pct=target_pct,
                    solar_kwh=solar_kwh_w1, nominal_voltage_v=cfg.get("nominal_voltage_v") or 51.2,
                    hours_remaining=hours_w1,
                    min_a=cfg.get("min_a", 0), max_a=cfg.get("max_a", 45),
                    baseline_load_w=cfg.get("baseline_load_w") or 0.0,
                    solar_hours=solar_hours_w1,
                )
            if (target_pct or target2_pct) and len(windows_k) >= 2:
                w2 = [windows_k[1]]
                hours_w2 = charge_planner.hours_remaining_from(w2, from_t)
                solar_kwh_w2, solar_hours_w2 = await solar_for(w2)
                common = dict(
                    remaining_ah=remaining_ah, nominal_ah=nominal_ah,
                    solar_kwh=solar_kwh_w2, nominal_voltage_v=cfg.get("nominal_voltage_v") or 51.2,
                    hours_remaining=hours_w2,
                    min_a=cfg.get("min_a", 0), max_a=cfg.get("max_a", 45),
                    baseline_load_w=cfg.get("baseline_load_w") or 0.0,
                    solar_hours=solar_hours_w2,
                )
                window2_calc = (charge_planner.compute_target(target_pct=target2_pct, **common)
                                if target2_pct else charge_planner.compute(usage_ah=0.0, **common))

            # window1_target_pct at the midnight slot. (A recompute anchor
            # that is still inside Window 1 -- a single-window day -- uses
            # the same target via the recompute block just below.) Only
            # gates on `slot`, not on `now` directly -- from_t already
            # reflects real time for an in-progress plan (see the caller),
            # so this naturally stops contributing once window 1 has ended,
            # the same way the estimate path's usage taper does.
            if slot == "midnight" and target_pct and windows_k:
                by_kind[kind] = dict(window1_calc, usage_source_date=None, usage_ah=0.0,
                                      usage_ah_full=0.0, usage_fraction=0.0, calc_mode="window1_target",
                                      window1=window1_calc, window2=window2_calc)
                continue
            # Recompute anchors honor the target of whichever window they
            # fall INSIDE (or the next one ahead): Window 2's target when
            # the anchor is in Window 2 -- the weekday case, where every
            # recompute lands after Window 1 has ended -- and Window 1's
            # own target when the anchor is still in Window 1, which is
            # every recompute on a single-window day. This used to apply
            # only the Window 2 target and only with two windows, so on a
            # weekend (one 00:00-14:00 window, all anchors inside it) every
            # recompute fell through to the estimate path below and re-
            # planned to 100% -- charging past the 90% the midnight write
            # had correctly aimed for. The estimate path is now only for a
            # window with no target set at all.
            if slot == "recompute" and windows_k:
                idx = charge_planner.active_window_index(windows_k, from_t)
                t = target_pct if idx == 0 else target2_pct
                if t:
                    if idx == 1 and window2_calc is not None:
                        calc = window2_calc
                    else:
                        w = [windows_k[idx]]
                        solar_kwh_w, solar_hours_w = await solar_for(w)
                        calc = charge_planner.compute_target(
                            remaining_ah=remaining_ah, nominal_ah=nominal_ah, target_pct=t,
                            solar_kwh=solar_kwh_w, nominal_voltage_v=cfg.get("nominal_voltage_v") or 51.2,
                            hours_remaining=charge_planner.hours_remaining_from(w, from_t),
                            min_a=cfg.get("min_a", 0), max_a=cfg.get("max_a", 45),
                            baseline_load_w=cfg.get("baseline_load_w") or 0.0,
                            solar_hours=solar_hours_w,
                        )
                    by_kind[kind] = dict(calc, usage_source_date=None, usage_ah=0.0,
                                          usage_ah_full=0.0, usage_fraction=0.0,
                                          calc_mode="window1_target" if idx == 0 else "window2_target",
                                          window1=window1_calc, window2=window2_calc)
                    continue

            hours_remaining = charge_planner.hours_remaining_from(windows_k, from_t)
            usage_ah, usage_source, usage_ah_full, usage_fraction = await self._charge_plan_usage_ah(
                cfg, kind, slot, today, zone, holidays, from_t)
            solar_kwh, solar_hours = 0.0, 0.0
            if fresult:
                solar_kwh = charge_planner.solar_kwh_for_windows(
                    fresult["series"], today, windows_k, from_t, zone)
                solar_hours = charge_planner.solar_hours_for_windows(
                    fresult["series"], today, windows_k, from_t, zone)
            breakdown = charge_planner.compute(
                remaining_ah=remaining_ah, nominal_ah=nominal_ah, usage_ah=usage_ah,
                solar_kwh=solar_kwh, nominal_voltage_v=cfg.get("nominal_voltage_v") or 51.2,
                hours_remaining=hours_remaining,
                min_a=cfg.get("min_a", 0), max_a=cfg.get("max_a", 45),
                baseline_load_w=cfg.get("baseline_load_w") or 0.0,
                solar_hours=solar_hours,
            )
            # target_pct rides along even on this (estimate-formula) path --
            # not just None -- so a kind that has window1_target_pct
            # configured is identifiable as such at EVERY slot, not only
            # the midnight tick that actually used compute_target.
            # At recompute this branch is still what runs even for a
            # target-mode kind (usage_ah is correctly 0 there regardless of
            # mode -- recompute's cut doesn't depend on which midnight
            # formula ran), but the dashboard has no reason to show a
            # "+ usage: 0.0 Ah" line for a kind that no longer uses the
            # usage-estimate concept at all -- see the UI's target_pct
            # check, not calc_mode, for whether to render that line.
            by_kind[kind] = dict(breakdown, usage_source_date=usage_source,
                                  usage_ah_full=usage_ah_full, usage_fraction=usage_fraction,
                                  target_pct=target_pct, target_ah=None, calc_mode="estimate",
                                  window1=window1_calc, window2=window2_calc)

        result: dict = {}
        ok = None
        unchanged = False
        today_breakdown = by_kind[today_kind]
        if write:
            # Skip the write entirely if the register already reads this
            # value -- most of the time an hourly recompute agrees closely
            # with the last one, and there's no reason to re-send an
            # unchanged setting every anchor (register wear on whatever
            # backs this on the inverter's side is unknown, and it's just
            # log/bus noise otherwise). Still counts as a successful
            # handling of this anchor -- nothing needed to change.
            current_val = derive.last_value(self.derive_state, cfg["device"], cfg["key"])
            if current_val is not None and current_val == today_breakdown["applied_a"]:
                ok, unchanged = True, True
                LOG.warning("charge_plan %s: %s already %s A -- no write needed",
                            slot, cfg["key"], today_breakdown["applied_a"])
            else:
                result = await dev.write_holding(cfg["key"], today_breakdown["applied_a"])
                ok = bool(result.get("ok"))
                LOG.warning("charge_plan %s: %s -> %s A (%s)", slot, cfg["key"], today_breakdown["applied_a"],
                            "ok" if ok else result.get("error"))

        payload = {
            "by_kind": by_kind, "today_kind": today_kind,
            "slot": slot, "mode": ("applied" if write else "preview"),
            # `today` here is the PLAN date, not necessarily the real
            # calendar date -- see _charge_plan_loop's "preview tomorrow"
            # branch, which passes tomorrow's date once today's own
            # off-peak windows have ended. Flagged explicitly rather than
            # left for the dashboard to infer from a date comparison, so
            # "date": <tomorrow> reads as "this is what tomorrow's plan
            # looks like" and not a wrong "today".
            "date": str(today), "is_next_day_preview": (today != datetime.now(zone).date()),
            "applied_a": today_breakdown["applied_a"],
            "write_ok": ok, "write_error": result.get("error"), "write_unchanged": unchanged,
            "device": dev.name, "key": cfg["key"], "ts": round(time.time(), 3),
            "ah_source": ah_source,
            "bank_remaining_ah_bms": bank["fields"].get("remaining_ah"),
            "bank_remaining_ah_counted": bank["fields"].get("coulomb_remaining_ah"),
        }
        try:
            await mqtt.publish(f"{self.base_topic}/derived/charge_plan",
                                json.dumps(payload, separators=(",", ":")), qos=0, retain=True)
        except Exception as e:
            LOG.warning("charge_plan publish failed: %s", e)
        if write:
            # History is only worth keeping for the two real applied-per-
            # day runs -- writing every 60s preview tick would flood
            # Influx with a mostly-redundant series (bank Ah barely moves
            # minute to minute, and the forecast it reuses hasn't changed
            # either). Only today's own kind is meaningful history; the
            # hypothetical other kind isn't what actually happened.
            await self._write_influx([{"measurement": "charge_plan",
                                        "tags": {"role": "charge_plan", "slot": slot, "kind": today_kind},
                                        "fields": {k: v for k, v in today_breakdown.items() if k != "usage_source_date"},
                                        "timestamp": payload["ts"]}])
        return True, (ok is True)


def _sha(path: str) -> str:
    """Short digest of a mounted file, logged at startup.

    A hash is the only cheap way to tell a stale bind mount from a current
    one. Comparing it against the repo answers the question directly instead
    of by inference from behaviour.
    """
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()[:12]
    except Exception as e:
        return f"unreadable ({e})"


def _sha_glob(pattern: str) -> str:
    """Digest of every file matching pattern, concatenated in sorted order.

    Mirrors `cat app/*.py | sha256sum | cut -c1-12`, which is how deploy.sh
    computes the code hash this startup banner is checked against.
    """
    try:
        h = hashlib.sha256()
        for p in sorted(glob.glob(pattern)):
            with open(p, "rb") as f:
                h.update(f.read())
        return h.hexdigest()[:12]
    except Exception as e:
        return f"unreadable ({e})"


def _require_env(name: str) -> str:
    v = os.environ.get(name)
    if not v:
        raise SystemExit(f"{name} is not set -- check .env / docker-compose.yml")
    return v


async def _read_secret_file(path: str, what: str, timeout: float = 30.0) -> str:
    """Reads a secret generated by another container and shared only via a
    Docker volume file -- never an env var, never .env (see
    influx/entrypoint.sh for the InfluxDB admin token, mosquitto/
    init-passwd.sh for the poller MQTT password). Waits up to `timeout` for
    it to appear (the writer's own init can race this container's
    startup), then gives up and returns "" rather than blocking forever."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with open(path) as f:
                secret = f.read().strip()
            if secret:
                return secret
        except OSError:
            pass
        await asyncio.sleep(1)
    LOG.warning("%s never appeared after %.0fs -- %s (a restart will retry)",
                path, timeout, what)
    return ""


async def main():
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    LOG.info("starting eg4poll %s (%s)", VERSION, GIT_SHA)
    # deploy.sh parses these two lines back out of the container's logs to
    # prove the running code and config match the repo, rather than
    # inferring it from behaviour later.
    app_dir = os.path.dirname(os.path.abspath(__file__))
    LOG.info("code /app  sha256 %s", _sha_glob(os.path.join(app_dir, "*.py")))

    # The device/site config is now app-managed state (see devconfig.py),
    # written by the web Config page rather than hand-edited -- so unlike
    # code, there is nothing to compare this hash against; it is here
    # purely so a support log shows whether it changed between two runs.
    devcfg_path = os.environ.get("DEVCONFIG", "/data/config.yaml")
    cfg = devconfig.load(devcfg_path)
    LOG.info("config %s  sha256 %s", devcfg_path, _sha(devcfg_path))

    mqtt_cfg = {
        "host": _require_env("MQTT_HOST"),
        "port": int(os.environ.get("MQTT_PORT", 1883)),
        # Username is a fixed literal, not user-configurable -- mosquitto/acl's
        # `user poller` block requires this exact name. The password is
        # generated inside the mosquitto container itself (see
        # mosquitto/init-passwd.sh) and shared only via this file -- this
        # account is purely internal (eg4poll <-> its own bundled broker),
        # never exposed to a browser, so there is nothing for a human to type.
        "username": "poller",
        "password": await _read_secret_file(
            os.environ.get("MQTT_POLLER_PASS_FILE", "/mqtt-shared/mqtt-poller-pass"),
            "MQTT auth as poller will fail until it does",
        ),
        "base_topic": os.environ.get("MQTT_BASE_TOPIC", "energy"),
        "client_id": os.environ.get("MQTT_CLIENT_ID", "eg4poll"),
    }
    influx_cfg = {
        "url": os.environ.get("INFLUX_URL", "http://influxdb:8086"),
        "token": await _read_secret_file(
            os.environ.get("INFLUX_TOKEN_FILE", "/influx-shared/influx-admin-token"),
            "Influx writes disabled until it does",
        ),
        "org": os.environ.get("INFLUX_ORG", "eg4poll"),
        "bucket": os.environ.get("INFLUX_BUCKET", "energy"),
    }

    # One lock, shared between the HTTP arm/disarm API (webapp.py) and the
    # command handler that actually enforces it (Runner._commands). See
    # app/armlock.py -- built here regardless of whether Runner construction
    # below succeeds, so /api/arm stays a consistent, working endpoint even
    # in degraded mode (there's just nothing for it to gate yet).
    lock = armlock.ArmLock()

    # A bad config must never lock the user out of the page that would let
    # them fix it -- so the web API is built and started regardless of
    # whether Runner construction below succeeds. If it doesn't, the
    # process stays up in a degraded, poll-nothing state: reachable at
    # /api/config to inspect and fix, at which point PUT /api/config exits
    # the process (see webapp.py) and `restart: unless-stopped` retries
    # Runner construction from scratch.
    runner = None
    startup_error = None
    try:
        runner = Runner(cfg["devices"], mqtt_cfg, cfg["site"], influx_cfg, lock,
                         automations_cfg=cfg.get("automations"),
                         charge_plan_cfg=cfg.get("charge_plan"))
    except SystemExit as e:
        startup_error = str(e)
        LOG.error("config invalid -- polling disabled until fixed via the Config page: %s", startup_error)

    web_app = webapp.build_app(devcfg_path, runner, startup_error, lock)
    await webapp.start(web_app, port=int(os.environ.get("WEBAPP_PORT", 8081)))

    if runner is None:
        await asyncio.Event().wait()
        return

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, runner.stop)

    await runner.run()
    LOG.info("shutting down")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        sys.exit(0)
