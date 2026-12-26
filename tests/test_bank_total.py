"""The charge planner's battery total: complete, or unavailable -- never partial.

Needs no hardware, broker or database:

    pip install -r requirements.txt pytest
    python -m pytest tests
"""

import asyncio
import json
import pathlib
import sys
import time
from datetime import date
from zoneinfo import ZoneInfo

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))

import charge_planner  # noqa: E402
import poller  # noqa: E402

INTERVAL = 4
KEY = "set_ac_charge_current"
PLAN = {
    "enabled": True, "device": "inverter_1", "key": KEY, "min_a": 0, "max_a": 45,
    "windows": {"weekday": [["00:00", "06:00"]], "weekend_or_holiday": [["00:00", "06:00"]]},
}

# Named rather than written inline: tools/check_secrets.py takes a dotted
# decorator for a user@host and would block the commit.
two_and_three = pytest.mark.parametrize("n_packs", [2, 3])
mid_tick = pytest.mark.parametrize(
    "n_packs, n_done", [(n, done) for n in (2, 3) for done in range(n + 1)])


class FakeMqtt:
    def __init__(self):
        self.sent = []

    async def publish(self, topic, payload, **_):
        self.sent.append((topic, json.loads(payload)))

    def on(self, topic):
        return [p for t, p in self.sent if t == topic]


class Rig:
    """A real Runner whose devices are never polled -- the tests hand it
    readings, and register writes are recorded instead of sent."""

    def __init__(self, n_packs, interval=INTERVAL):
        self.packs = [f"pack_{i + 1}" for i in range(n_packs)]
        devices = [{"name": "inverter_1", "type": "modbus", "role": "inverter",
                    "port": "/dev/null-inv", "poll_interval": interval,
                    "register_map": str(ROOT / "config/eg4_6000xp_registers.yaml")}]
        devices += [{"name": p, "type": "jbd", "role": "battery",
                     "port": f"/dev/null-{p}", "poll_interval": interval} for p in self.packs]
        self.runner = poller.Runner(devices, {}, {"tz": "UTC"}, {}, charge_plan_cfg=PLAN)
        self.mqtt = FakeMqtt()
        self.writes = []

        async def record(key, value, dry_run=False):
            self.writes.append((key, value))
            return {"ok": True}
        self.runner.devices[0].write_holding = record

    def read(self, pack, tick_ts, remaining=50.0, **override):
        values = {"voltage": 52.0, "current": 5.0, "soc": 50,
                  "remaining_ah": remaining, "nominal_ah": 100.0, **override}
        asyncio.run(self.runner._derive_and_publish(self.mqtt, {
            "device": pack, "tick_ts": tick_ts, "connected": True, "spans_ok": 1,
            "tags": self.runner.tags[pack], "values": values}))

    def read_all(self, tick_ts, **kw):
        for p in self.packs:
            self.read(p, tick_ts, **kw)

    def plan(self, monkeypatch, write=False):
        """Run the planner once. Returns (published, applied, Ah it used)."""
        used = []
        compute = charge_planner.compute

        def spy(**kw):
            used.append((kw["remaining_ah"], kw["nominal_ah"]))
            return compute(**kw)
        monkeypatch.setattr(charge_planner, "compute", spy)
        published, applied = asyncio.run(self.runner._run_charge_plan(
            self.mqtt, PLAN, "recompute", date(2026, 9, 7), ZoneInfo("UTC"), set(),
            charge_planner.parse_hhmm("00:00"), write))
        monkeypatch.setattr(charge_planner, "compute", compute)
        return published, applied, (used[0] if used else None)

    @property
    def banks(self):
        return self.mqtt.on("energy/derived/bank")


@mid_tick
def test_planner_mid_tick_uses_every_pack(monkeypatch, n_packs, n_done):
    """The reported bug: the planner runs while some packs have answered the
    current tick and others are still being read."""
    rig = Rig(n_packs)
    tick = time.time() - 1
    rig.read_all(tick - INTERVAL)
    for p in rig.packs[:n_done]:
        rig.read(p, tick)

    published, _, used = rig.plan(monkeypatch)
    assert published
    assert used == (50.0 * n_packs, 100.0 * n_packs)


@two_and_three
def test_total_never_mixes_ticks(monkeypatch, n_packs):
    rig = Rig(n_packs)
    tick = time.time() - 1
    rig.read_all(tick - INTERVAL, remaining=50.0)
    for p in rig.packs[:-1]:
        rig.read(p, tick, remaining=60.0)
    assert rig.plan(monkeypatch)[2][0] == 50.0 * n_packs
    rig.read(rig.packs[-1], tick, remaining=60.0)
    assert rig.plan(monkeypatch)[2][0] == 60.0 * n_packs


@two_and_three
def test_pack_that_never_reported_makes_total_unavailable(monkeypatch, caplog, n_packs):
    """After a restart with one pack offline, the rest are not the bank."""
    rig = Rig(n_packs)
    for p in rig.packs[:-1]:
        rig.read(p, time.time() - 1)

    assert rig.plan(monkeypatch, write=True) == (False, False, None)
    assert rig.writes == []
    assert rig.banks == []
    assert "bank Ah not available" in caplog.text
    assert f"{rig.packs[-1]}: no reading" in caplog.text


@two_and_three
def test_pack_that_stops_makes_total_unavailable(monkeypatch, caplog, n_packs):
    rig = Rig(n_packs)
    now = time.time()
    rig.read_all(now - 600)
    n_before = len(rig.banks)
    for p in rig.packs[:-1]:
        rig.read(p, now - 1)

    assert rig.plan(monkeypatch, write=True) == (False, False, None)
    assert rig.writes == []
    assert len(rig.banks) == n_before
    assert f"{rig.packs[-1]}: last read 60" in caplog.text


@two_and_three
def test_every_pack_stopped_is_stale_not_current(monkeypatch, n_packs):
    """Packs that agree with each other can still all be old."""
    rig = Rig(n_packs)
    rig.read_all(time.time() - 600)
    assert rig.plan(monkeypatch, write=True) == (False, False, None)
    assert rig.writes == []


@two_and_three
def test_read_without_ah_uses_last_complete_total_or_none(monkeypatch, n_packs):
    """A JBD poll can return cells but no basic block, so no Ah."""
    rig = Rig(n_packs)
    tick = time.time() - 1
    for p in rig.packs[:-1]:
        rig.read(p, tick)
    rig.read(rig.packs[-1], tick, remaining=None, nominal_ah=None)
    assert rig.plan(monkeypatch)[0] is False

    rig = Rig(n_packs)
    rig.read_all(tick - INTERVAL)
    for p in rig.packs[:-1]:
        rig.read(p, tick)
    rig.read(rig.packs[-1], tick, remaining=None, nominal_ah=None)
    assert rig.plan(monkeypatch)[2] == (50.0 * n_packs, 100.0 * n_packs)


def test_slow_poll_interval_is_not_mistaken_for_stale(monkeypatch):
    rig = Rig(2, interval=120)
    rig.read_all(time.time() - 119)
    assert rig.plan(monkeypatch)[0] is True


@two_and_three
def test_published_bank_is_always_every_pack(n_packs):
    rig = Rig(n_packs)
    tick = time.time() - 9
    for i in range(3):
        rig.read_all(tick + i * INTERVAL)
    assert len(rig.banks) == 3
    assert {(b["pack_count"], b["nominal_ah"]) for b in rig.banks} == {(n_packs, 100.0 * n_packs)}


def test_complete_total_is_written(monkeypatch):
    rig = Rig(3)
    rig.read_all(time.time() - 1)
    published, applied, used = rig.plan(monkeypatch, write=True)
    assert (published, applied, used) == (True, True, (150.0, 300.0))
    assert [k for k, _ in rig.writes] == [KEY]
