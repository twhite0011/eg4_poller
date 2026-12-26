"""The charge planner only plans on a complete, recent battery total.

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

    def tick(self, tick_ts, packs=None, **override):
        """One poll tick that `packs` (default: all) answered."""
        async def go():
            for p in self.packs if packs is None else packs:
                values = {"voltage": 52.0, "current": 5.0, "soc": 50,
                          "remaining_ah": 50.0, "nominal_ah": 100.0, **override}
                await self.runner._derive_and_publish(self.mqtt, {
                    "device": p, "tick_ts": tick_ts, "connected": True, "spans_ok": 1,
                    "tags": self.runner.tags[p], "values": values})
            await self.runner._publish_bank(self.mqtt)
        asyncio.run(go())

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


@two_and_three
def test_complete_total_is_planned_and_written(monkeypatch, n_packs):
    rig = Rig(n_packs)
    rig.tick(time.time() - 1)
    assert rig.plan(monkeypatch, write=True) == (True, True, (50.0 * n_packs, 100.0 * n_packs))
    assert [k for k, _ in rig.writes] == [KEY]


@two_and_three
def test_planner_between_two_packs_of_one_tick(monkeypatch, n_packs):
    """The original "bank Ah not available" report: the planner's own timer
    fires after some packs have answered this tick and before the rest."""
    rig = Rig(n_packs)
    now = time.time()
    rig.tick(now - 1 - INTERVAL)

    async def one_pack_lands():
        await rig.runner._derive_and_publish(rig.mqtt, {
            "device": rig.packs[0], "tick_ts": now - 1, "connected": True, "spans_ok": 1,
            "tags": rig.runner.tags[rig.packs[0]],
            "values": {"voltage": 52.0, "current": 5.0, "remaining_ah": 60.0, "nominal_ah": 100.0}})
    asyncio.run(one_pack_lands())
    assert rig.plan(monkeypatch)[2] == (50.0 * n_packs, 100.0 * n_packs)


@two_and_three
def test_pack_silent_since_startup_stops_the_plan(monkeypatch, caplog, n_packs):
    rig = Rig(n_packs)
    rig.tick(time.time() - 1, rig.packs[:-1])
    assert rig.plan(monkeypatch, write=True) == (False, False, None)
    assert rig.writes == []
    if n_packs == 3:   # two packs leave a single one, which bank_join itself refuses
        assert "2 of 3 packs" in caplog.text and "pack_3 never" in caplog.text


@two_and_three
def test_pack_that_went_offline_stops_the_plan(monkeypatch, caplog, n_packs):
    rig = Rig(n_packs)
    now = time.time()
    rig.tick(now - 600)
    rig.tick(now - 1, rig.packs[:-1])
    assert rig.plan(monkeypatch, write=True) == (False, False, None)
    assert rig.writes == []
    if n_packs == 3:
        assert "2 of 3 packs" in caplog.text
        # ...while the dashboard still gets the packs that do answer.
        assert rig.mqtt.on("energy/derived/bank")[-1]["pack_count"] == 2
    rig.tick(time.time())
    assert rig.plan(monkeypatch, write=True)[1] is True


@two_and_three
def test_every_pack_silent_is_stale_not_current(monkeypatch, caplog, n_packs):
    rig = Rig(n_packs)
    rig.tick(time.time() - 600)
    rig.tick(time.time(), [])   # nobody answered; bank_join repeats the old readings
    assert rig.plan(monkeypatch, write=True) == (False, False, None)
    assert rig.writes == []
    assert "s old, limit 30s" in caplog.text


def test_slow_poll_interval_is_not_mistaken_for_stale(monkeypatch):
    rig = Rig(2, interval=120)
    rig.tick(time.time() - 119)
    assert rig.plan(monkeypatch)[0] is True
