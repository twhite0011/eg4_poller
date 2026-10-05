"""Derived values -- everything the poller deliberately does not compute.

Ported from the Node-RED flow this project used to run (nodered/flows.json,
"01 transform" + "02 bank join", now removed): PV current correction,
battery/pack power, trapezoidal energy integration, cell math, and
capacity-weighted bank aggregation across packs. The numbers below (PV_SLOPE,
PV_INTERCEPT, the inverter-vs-BMS offset noted in bank_join) are fitted
against real hardware, not placeholders -- see the notes on each.

Node-RED's flow context (flow.get/flow.set), which carried state between
invocations, is DeriveState below: one instance, held by Runner, passed into
every poll.
"""

import logging
import time
from typing import Any

LOG = logging.getLogger("eg4poll.derive")


def _num(x) -> float | None:
    return x if isinstance(x, (int, float)) and not isinstance(x, bool) else None


def _r(x, n: int) -> float | None:
    """Round to n decimals, passing None through -- matches the r() helper
    in the original Node-RED function and its Math.round(x * 10**n) / 10**n
    idiom. (Python's round() uses round-half-to-even at exact .5 boundaries
    where JS rounds half-away-from-zero; real sensor floats essentially
    never land exactly on that boundary, so the difference is immaterial.)
    float(x) before round(): round() on a plain int input returns an int,
    not a rounded float -- values here can originate as ints (register
    reads, JSON), and a field that's an int one tick and a float the next
    is exactly what trips InfluxDB's per-field type lock."""
    return None if x is None else round(float(x), n)


# PV current correction for the EG4 6000XP. This inverter has NO PV current
# register -- current is derived as P/V, and that derived value carries a
# fixed zero-point offset. Fitted against DC clamp readings, 11 points
# 0.3-4.5 A: R2 0.994, RMSE 0.107 A. Slope is within 3% of unity, so this is
# essentially pure offset (~0.63 A). Zero-crossing at raw 0.633 A, matching
# the observed first-light reading. Re-fit if the array changes; recheck
# seasonally (Hall offsets drift with temp).
PV_SLOPE = 1.0328
PV_INTERCEPT = -0.6537
# The MPPT drops out below ~120 V, so guard the divide.
PV_MIN_V = 20

# Energy integration. Trapezoidal between consecutive ticks. If the gap
# exceeds this, the poller was down and integrating across it would invent
# energy that never flowed -- skip the interval instead. 60 s = six missed
# 10 s ticks.
MAX_DT_S = 60

# Packs must share a tick within this window to be summed into the bank --
# stops a stalled device from quietly skewing the bank total.
MAX_SKEW_S = 2.0

# A pack silent for longer than this is OFFLINE, not merely out of sync, and
# is dropped from the bank until it reports again. Without this, a pack that
# lost its link stayed in _last with its final tick_ts forever, and the
# every-pack-fresh check in bank_join never passed again -- the bank stopped
# publishing for the whole outage, and the dashboard showed 0 W and no SOC.
# Six missed 5 s ticks: well past any same-tick jitter, well short of a real
# outage. Eviction is a read-time filter, not a delete: the stale entry stays
# in _last, and the pack simply reappears the moment transform() stashes a
# fresh reading for it on reconnect.
OFFLINE_S = 30.0

# Our own coulomb counter, independent of the pack's reported SOC.
#
# Why it exists: the Cubix packs' SOC/remaining_ah is derived through a
# voltage->capacity table that left the factory broken (30% and 40% hold
# the same voltage, 10% and 20% are inverted and 1 mV apart), so their
# reported Ah sticks -- measured sitting at exactly 15.49 Ah for 217
# minutes across three days while real cell voltage swung 3151-3234 mV.
# The charge planner sizes the overnight rate off bank remaining_ah, so a
# stuck value quietly mis-plans. Eco-Worthy confirmed the table defect;
# it cannot be corrected over the wire (the BMS acknowledges EEPROM
# writes with success and discards them -- verified against their own
# JBD Tools, both under load and idle), so a firmware update is the only
# vendor fix and this has to work around it meanwhile.
#
# What is NOT broken is the shunt. Integrating each pack's own reported
# current across one full charge landed within 1.8% of the LL-S's own
# counter, and gave 91-95 Ah on 100 Ah Cubix packs whose *reported* Ah
# had only moved ~85 because it started pinned at the 15 Ah freeze. So
# this counts amp-hours off the measurement the BMS gets right and
# ignores the lookup it gets wrong.
#
# The anchor is the pack declaring 100%. That one SOC transition IS
# trustworthy even on the broken packs -- it is a real voltage-triggered
# full-charge reset, not a table lookup: all three packs declared it
# within 5 minutes of each other at cell_max 3488-3536 mV with current
# tapered to 0-5 A, each snapping remaining_ah to exactly 100.00. The
# cell_max floor below is a guard so a malformed frame reporting 100%
# cannot anchor us at the wrong place.
COULOMB_ANCHOR_SOC = 100.0
COULOMB_ANCHOR_CELL_MV = 3450
# ...or the pack's own remaining_ah having snapped to its nominal, which is
# the same full-charge reset seen from the other side. Both are needed, not
# just the cell-voltage one: cell_max only sits above 3450 mV while charge
# current is actually being pushed in, and falls back to ~3400 mV within
# minutes of the charger stopping. A pack sitting genuinely full at rest
# therefore cannot satisfy the voltage test, so a counter invalidated by a
# sample gap while the bank was already full would have stayed unusable
# until the NEXT day's charge -- which is exactly what the replay of
# 2026-10-03/04 showed happening to cubix_1 after its adapter was borrowed.
COULOMB_ANCHOR_NOMINAL_FRAC = 0.995


class DeriveState:
    """Per-device state carried between polls. Two independent stores:
    _energy (integration accumulators, keyed by an integration key -- "pv"
    or a device name) and _last (each device's most recent derived fields,
    keyed by device name, used by bank_join to find and join packs)."""

    def __init__(self):
        self._energy: dict[str, dict[str, float]] = {}
        self._last: dict[str, dict[str, Any]] = {}
        # device -> (problem, fault_signature) as of the last poll -- lets
        # _log_fault_change log only on a real transition, not every ~5s
        # tick. See _log_fault_change below.
        self._fault: dict[str, tuple[bool, str]] = {}
        # device -> {"ah", "ts", "anchor_ts", "valid"} for coulomb_count below.
        self._coulomb: dict[str, dict[str, Any]] = {}

    def integrate(self, key: str, tick_ts: float, charge_w: float, discharge_w: float) -> dict:
        prev = self._energy.get(key)
        in_wh = out_wh = 0.0
        if prev and tick_ts > prev["ts"]:
            dt = tick_ts - prev["ts"]
            if 0 < dt <= MAX_DT_S:
                in_wh = ((prev["chg"] + charge_w) / 2) * dt / 3600
                out_wh = ((prev["dis"] + discharge_w) / 2) * dt / 3600
            # else: gap too large (or clock went backwards) -- skip rather
            # than invent energy that never flowed.

        tot_in = (prev["tot_in"] if prev else 0.0) + in_wh
        tot_out = (prev["tot_out"] if prev else 0.0) + out_wh
        self._energy[key] = {
            "ts": tick_ts, "chg": charge_w, "dis": discharge_w,
            "tot_in": tot_in, "tot_out": tot_out,
        }
        return {
            "energy_in_wh_delta": _r(in_wh, 5),
            "energy_out_wh_delta": _r(out_wh, 5),
            "energy_in_kwh": _r(tot_in / 1000, 5),
            "energy_out_kwh": _r(tot_out / 1000, 5),
            "energy_net_kwh": _r((tot_in - tot_out) / 1000, 5),
        }


    def seed_coulomb(self, device: str, ah: float, anchor_ts: float, valid: bool) -> None:
        """Install a count rebuilt from history (see
        influx_query.coulomb_since_anchor, called at poller startup).

        Deliberately leaves `ts`/`amps` unset: the next live poll is then
        the first point of a fresh integration interval rather than being
        paired with a sample from before the restart, which would integrate
        across the downtime using a current reading from the wrong side of
        it. The rebuild already accounted for that interval from the stored
        series; counting it twice, with a stale endpoint, would not."""
        # was_full False so a pack restored while sitting at full still takes
        # its one legitimate anchor on the next poll, then stops.
        self._coulomb[device] = {"ah": ah, "ts": None, "amps": None,
                                 "anchor_ts": anchor_ts, "valid": valid,
                                 "was_full": False}

    def coulomb_count(self, device: str, tick_ts: float, amps: float,
                      nominal_ah: float | None, soc: float | None,
                      cell_max_mv: float | None, reported_ah: float | None = None) -> dict:
        """Trapezoidal amp-hour integration for one pack, re-anchored to
        nominal every time the pack reaches a genuine full charge.

        Deliberately refuses to report a number it cannot stand behind:
        `valid` stays False until the first anchor of this process's life,
        and goes back to False after any sample gap longer than MAX_DT_S
        (a poller restart, or the pack being unplugged -- which happens on
        this system, the adapters get borrowed for BMS work). Current that
        flowed while nobody was counting is simply unknown, and carrying on
        as if it were zero would bake that error in silently until the next
        full charge. An invalid reading is published anyway, for continuity
        of the series, but flagged so nothing downstream trusts it.

        Accuracy is bounded by the shunt's zero-offset, which could not be
        cleanly measured -- there is no guaranteed true-rest period here and
        the inverter's own battery current reads ~1.12 A low, so it cannot
        arbitrate. Any residual offset integrates into drift between
        anchors, which is what coulomb_anchor_age_h is for: the longer
        since the last full charge, the less the number is worth."""
        prev = self._coulomb.get(device)
        ah = prev["ah"] if prev else 0.0
        valid = bool(prev and prev["valid"])
        anchor_ts = prev["anchor_ts"] if prev else None

        if prev is not None and prev["ts"] is not None:
            dt = tick_ts - prev["ts"]
            if 0 < dt <= MAX_DT_S:
                ah += ((prev["amps"] + amps) / 2) * dt / 3600
            elif dt > MAX_DT_S:
                valid = False

        at_full_voltage = cell_max_mv is not None and cell_max_mv >= COULOMB_ANCHOR_CELL_MV
        at_full_capacity = (reported_ah is not None and nominal_ah
                            and reported_ah >= nominal_ah * COULOMB_ANCHOR_NOMINAL_FRAC)
        is_full = bool(soc is not None and soc >= COULOMB_ANCHOR_SOC
                       and (at_full_voltage or at_full_capacity) and nominal_ah)

        # Anchor on ENTERING the full state, not for every poll spent in it.
        # The condition stays true for a while after charging ends -- the pack
        # reports 100% and its Ah only creeps below nominal -- so re-anchoring
        # each tick pinned the count at nominal and silently discarded the
        # discharge happening underneath it: the BMS figure fell while ours sat
        # at 100.00 with an anchor age frozen at 0.0 h. Re-anchoring is correct
        # each time the pack genuinely reaches full again, which is a rising
        # edge, so that is what this tracks.
        anchored = is_full and not (prev and prev.get("was_full"))
        if anchored:
            ah, valid, anchor_ts = float(nominal_ah), True, tick_ts

        # Clamped only for the published figure -- an integrator that has
        # drifted past the ends of the pack is still wrong, but a negative
        # or over-full Ah reading would be actively misleading to anything
        # reading this. The drift stays visible via coulomb_vs_bms_ah in
        # bank_join and via the anchor age.
        if nominal_ah:
            ah = min(max(ah, 0.0), float(nominal_ah))

        self._coulomb[device] = {"ah": ah, "ts": tick_ts, "amps": amps,
                                 "anchor_ts": anchor_ts, "valid": valid,
                                 "was_full": is_full}
        out = {"coulomb_remaining_ah": _r(ah, 3), "coulomb_valid": valid}
        if anchor_ts is not None:
            out["coulomb_anchor_age_h"] = _r((tick_ts - anchor_ts) / 3600, 3)
        return out


# Which decoded fields actually indicate a FAULT, per driver -- JBD
# (app/jbd.py) exposes "faults" (a list, turned into faults_list by the
# passthrough loop below); the EG4 LL-S (app/eg4ll.py) exposes separate
# warning/protection/error strings instead. Checking all of them generically
# means this needs no per-driver branch, and picks up whichever ones a given
# pack actually has. Deliberately NOT status_state: standby/charging/
# discharging is normal operational state, not a fault -- it changes
# constantly in ordinary use, and including it here would log a spurious
# "fault cleared" on every routine charge<->discharge transition.
_FAULT_DETAIL_KEYS = ("warning_active", "protection_active",
                      "error_active", "faults_list")


def _fault_signature(fields: dict) -> str:
    parts = [f"{k}={fields[k]}" for k in _FAULT_DETAIL_KEYS if fields.get(k)]
    return "; ".join(parts)


def _log_fault_change(state: DeriveState, device: str, fields: dict) -> None:
    """LOG.warning() on a real fault state transition only -- not on every
    poll a fault stays active, not on startup if the pack is already
    nominal, and not on an ordinary status_state change (see
    _FAULT_DETAIL_KEYS). This is the only place any of status_state/
    warning_active/protection_active/error_active/faults/problem reach the
    container's own logs; otherwise they only ever flow through
    MQTT/InfluxDB/the dashboard.
    """
    problem = bool(fields.get("problem"))
    cur = (problem, _fault_signature(fields))
    prev = state._fault.get(device)
    if prev == cur:
        return
    state._fault[device] = cur
    if problem:
        state_ctx = f" (state={fields['status_state']})" if fields.get("status_state") else ""
        LOG.warning("%s: fault -- %s%s", device,
                    cur[1] or "problem=true (no decoded detail)", state_ctx)
    elif prev is not None:
        LOG.warning("%s: fault cleared", device)
    # prev is None and not problem: first poll ever, already nominal --
    # nothing changed, nothing to log.


def transform(state: DeriveState, envelope: dict) -> dict | None:
    """Raw poller envelope -> derived fields, for one device.

    Returns None if the poll had nothing to derive from (poller.py already
    publishes the raw envelope regardless; this is skipped, not an error).
    Otherwise returns {"fields", "cell_fields", "measurement", "tags"} --
    ready for an Influx write and an energy/derived/<device> MQTT publish.
    """
    v = envelope.get("values")
    if not v:
        return None
    if not envelope.get("connected") or envelope.get("spans_ok") == 0:
        return None

    tags = dict(envelope.get("tags") or {})
    tick_ts = envelope.get("tick_ts") or time.time()

    fields: dict[str, Any] = {}
    cell_fields: dict[str, Any] = {}

    def add(k, val):
        if val is not None:
            fields[k] = val

    def add_cell(k, val):
        if val is not None:
            cell_fields[k] = val

    # Pass raw values through unchanged. Arrays are expanded; Influx has no
    # array type, so cells_mv becomes cell_01..cell_16.
    for k, val in v.items():
        if val is None:
            continue
        if isinstance(val, list):
            if k == "cells_mv":
                for i, mv in enumerate(val):
                    add_cell(f"cell_{i + 1:02d}_mv", mv)
            elif k == "temperatures_c":
                for i, t in enumerate(val):
                    add(f"temp_{i + 1}_c", t)
            elif k in ("balancing_cells", "faults"):
                add(f"{k}_count", len(val))
                if val:
                    add(f"{k}_list", ",".join(str(x) for x in val))
            continue
        add(k, val)

    # ---- Derived: inverter ----
    if tags.get("role") == "inverter":
        chg, dis, bv = _num(v.get("battery_charge_w")), _num(v.get("battery_discharge_w")), _num(v.get("battery_voltage"))

        if chg is not None and dis is not None:
            net = chg - dis
            add("battery_net_w", net)
            # DIAGNOSTIC ONLY. This inverter has no battery current register,
            # so this is net/volts, and it reads ~1.1 A low. Characterised
            # across 12.5-48.1 A: gap +1.116 / +1.202 / +1.033 A -- a fixed
            # offset, not a gain error. Same character as the PV channel;
            # the two likely share sense hardware. DELIBERATELY NOT
            # CORRECTED -- ground truth for battery power/current is
            # bank.current / bank.power_w (two independent BMS shunts).
            # Kept because this is the number the inverter itself acts on.
            if bv:
                add("battery_current_derived", _r(net / bv, 3))

        pv_total_raw = pv_total_corr = 0.0
        saw_pv = False
        for n in (1, 2):
            pv, pp = _num(v.get(f"pv{n}_voltage")), _num(v.get(f"pv{n}_power"))
            if pv is None or pp is None:
                continue
            saw_pv = True
            pv_total_raw += pp
            if pv < PV_MIN_V:
                # 0.0, not 0: the normal path below (PV above threshold)
                # always writes a float here via _r(). A bare int 0 -- which
                # is exactly what every night/low-light tick would send --
                # conflicts with that float in InfluxDB's per-field type
                # lock, and since these share a point with pv_total_w_corrected/
                # grid_power/eps_power (one line-protocol line per tick),
                # a single conflicting field drops the WHOLE point, not just
                # this one -- which is why grid/PV/load all went missing
                # together while bank (a separate measurement/point) kept
                # writing fine.
                add(f"pv{n}_current_corrected", 0.0)
                add(f"pv{n}_power_corrected", 0.0)
                continue
            raw_a = pp / pv
            corr_a = max(0.0, PV_SLOPE * raw_a + PV_INTERCEPT)
            add(f"pv{n}_current", _r(raw_a, 3))
            add(f"pv{n}_current_corrected", _r(corr_a, 3))
            cw = _r(corr_a * pv, 1)
            add(f"pv{n}_power_corrected", cw)
            pv_total_corr += cw
        if saw_pv:
            add("pv_total_w", pv_total_raw)
            add("pv_total_w_corrected", _r(pv_total_corr, 1))
            # PV only flows one way, so the "in" side carries it. Integrates
            # the CORRECTED figure -- the inverter's own pv1_today_kwh
            # accumulates the uncorrected one and overstates by ~20%.
            e = state.integrate("pv", tick_ts, pv_total_corr, 0)
            add("pv_energy_wh_delta", e["energy_in_wh_delta"])
            add("pv_energy_kwh", e["energy_in_kwh"])

    # ---- Derived: batteries (both JBD and EG4 LL-S) ----
    if tags.get("role") == "battery":
        volts, amps = _num(v.get("voltage")), _num(v.get("current"))
        if volts is not None and amps is not None:
            p = _r(volts * amps, 1)  # signed: + charging
            add("power_w", p)
            # Unsigned split -- exactly one is non-zero at a time, so each
            # can be integrated independently.
            add("charge_w", max(0.0, p))
            add("discharge_w", max(0.0, -p))
            add("charge_a", _r(max(0.0, amps), 3))
            add("discharge_a", _r(max(0.0, -amps), 3))

            e = state.integrate(envelope["device"], tick_ts, max(0.0, p), max(0.0, -p))
            for k, val in e.items():
                add(k, val)

        mv = [x for x in (v.get("cells_mv") or []) if x > 0]
        if mv:
            mx, mn = max(mv), min(mv)
            add("cell_max_mv", mx)
            add("cell_min_mv", mn)
            add("cell_delta_mv", mx - mn)
            add("cell_avg_mv", _r(sum(mv) / len(mv), 1))
            add("cell_max_index", mv.index(mx) + 1)
            add("cell_min_index", mv.index(mn) + 1)
            # Cross-check: cell sum vs the pack's own reported voltage. A gap
            # of more than ~0.05 V means a bad read or a miscounted cell.
            cell_sum = _r(sum(mv) / 1000, 3)
            add("cell_sum_v", cell_sum)
            if volts is not None:
                add("cell_sum_delta_v", _r(cell_sum - volts, 3))

        # Our own amp-hour count, independent of the pack's own SOC -- see
        # DeriveState.coulomb_count. Needs cell_max_mv, so it runs after the
        # cell block above rather than beside the energy integration.
        if amps is not None:
            for k, val in state.coulomb_count(
                envelope["device"], tick_ts, amps,
                _num(v.get("nominal_ah")), _num(v.get("soc")),
                fields.get("cell_max_mv"), _num(v.get("remaining_ah")),
            ).items():
                fields[k] = val

        # The LL-S reports 0 for any absent probe beyond the first two.
        temps_raw = v.get("temperatures_c") or []
        temps = [t for i, t in enumerate(temps_raw) if i < 2 or t != 0]
        if temps:
            add("temp_max_c", max(temps))
            add("temp_min_c", min(temps))

        _log_fault_change(state, envelope["device"], fields)

    # Stash for the cross-device join.
    state._last[envelope["device"]] = {"tick_ts": tick_ts, "tags": tags, "fields": fields}

    measurement = "inverter" if tags.get("role") == "inverter" else "battery"
    return {
        "fields": fields, "cell_fields": cell_fields,
        "measurement": measurement, "tags": tags, "tick_ts": tick_ts,
    }


def last_value(state: DeriveState, device: str, key: str) -> Any | None:
    """The most recent decoded value of `key` for `device` (raw fields
    pass through transform() unchanged, per its own docstring, so this
    covers register-backed values like set_ac_charge_current too, not
    just derived ones) -- None if that device hasn't reported yet, or
    never had this field. Used by app/poller.py's charge planner to skip
    a write that would just repeat the register's current value."""
    return (state._last.get(device) or {}).get("fields", {}).get(key)


def bank_join(state: DeriveState) -> dict | None:
    """Aggregate every battery pack whose tick_ts is within MAX_SKEW_S of
    the newest. Called once per tick, after every device's transform().

    Requires EVERY pack this state has ever seen to be fresh -- not just
    "at least 2" -- ported from the original Node-RED flow's 02_bank_join
    (node_red_flow/flows.json), which used to accept any 2-of-N as good
    enough and got bitten by it: the packs' state updates land a few
    hundred ms apart even on a shared tick, so requiring only 2 let this
    publish a PARTIAL sum the instant any two agreed, then republish the
    correct full sum a moment later once the rest caught up -- a phantom
    oscillation that was never a real change, just two different subsets
    of the same tick. Requiring the full set closes that; the cost is an
    honest "no update" during a brief startup window (before every pack's
    first-ever reading) or while a pack is genuinely offline, rather than
    a silently wrong sum missing a pack -- but only a BRIEF one: a pack
    silent past OFFLINE_S is evicted and the rest carry on (pack_count
    shows the shortfall), rather than freezing the bank for the outage."""
    seen = [p for p in state._last.values() if p["tags"].get("role") == "battery"]
    if not seen:
        return None
    newest = max(p["tick_ts"] for p in seen)
    packs = [p for p in seen if newest - p["tick_ts"] <= OFFLINE_S]
    if len(packs) < 2:
        return None

    fresh = [p for p in packs if newest - p["tick_ts"] <= MAX_SKEW_S]
    if len(fresh) < len(packs):
        return None

    def total(f):
        return sum(p["fields"].get(f, 0) for p in fresh)

    def have(f):
        return all(isinstance(p["fields"].get(f), (int, float)) and not isinstance(p["fields"].get(f), bool)
                   for p in fresh)

    fields: dict[str, Any] = {"pack_count": len(fresh)}

    # Bank current from the BMS shunts -- two direct measurements, versus
    # the inverter's derived P/V.
    if have("current"):
        fields["current"] = round(total("current"), 3)
    if have("power_w"):
        p = round(total("power_w"), 1)
        fields["power_w"] = p
        fields["charge_w"] = max(0.0, p)
        fields["discharge_w"] = max(0.0, -p)
    # Bank energy is the SUM of the per-pack deltas, not a re-integration of
    # bank power -- keeps the bank total consistent with the packs by
    # construction, rather than letting them drift apart.
    if have("energy_in_wh_delta") and have("energy_out_wh_delta"):
        fields["energy_in_wh_delta"] = round(total("energy_in_wh_delta"), 5)
        fields["energy_out_wh_delta"] = round(total("energy_out_wh_delta"), 5)
    if have("energy_in_kwh") and have("energy_out_kwh"):
        fields["energy_in_kwh"] = round(total("energy_in_kwh"), 5)
        fields["energy_out_kwh"] = round(total("energy_out_kwh"), 5)
        fields["energy_net_kwh"] = round(fields["energy_in_kwh"] - fields["energy_out_kwh"], 5)
    if have("remaining_ah"):
        fields["remaining_ah"] = round(total("remaining_ah"), 2)

    # Bank-level coulomb count: the per-pack figures summed, plus how far
    # they have diverged from what the packs themselves claim. That
    # divergence is the whole point of running this alongside rather than
    # instead of the BMS values -- it is the number to watch over a few
    # cycles before anything (the charge planner above all) is switched
    # over to trusting this. Only summed when EVERY joined pack has a valid
    # count: one unanchored pack makes the bank total meaningless, and a
    # partial sum presented as a bank figure is exactly the class of bug
    # the pack_count/OFFLINE_S work above exists to avoid.
    if have("coulomb_remaining_ah") and all(p["fields"].get("coulomb_valid") for p in fresh):
        fields["coulomb_remaining_ah"] = round(total("coulomb_remaining_ah"), 2)
        fields["coulomb_valid"] = True
        ages = [p["fields"]["coulomb_anchor_age_h"] for p in fresh
                if isinstance(p["fields"].get("coulomb_anchor_age_h"), (int, float))]
        if ages:
            fields["coulomb_anchor_age_h"] = round(max(ages), 3)
        if isinstance(fields.get("remaining_ah"), (int, float)):
            fields["coulomb_vs_bms_ah"] = round(
                fields["coulomb_remaining_ah"] - fields["remaining_ah"], 2)
    else:
        fields["coulomb_valid"] = False
    if have("nominal_ah"):
        fields["nominal_ah"] = round(total("nominal_ah"), 2)

    # Bank SOC weighted by pack capacity -- a plain average is wrong the
    # moment the packs differ in size.
    if have("soc") and have("nominal_ah"):
        cap = total("nominal_ah")
        if cap > 0:
            weighted = sum(p["fields"]["soc"] * p["fields"]["nominal_ah"] for p in fresh)
            fields["soc"] = round(weighted / cap, 2)

    # SOC spread between packs: the inter-brand counter drift, measured. The
    # packs are voltage-locked, so a persistent gap is calibration, not state.
    if have("soc"):
        socs = [p["fields"]["soc"] for p in fresh]
        fields["soc_spread"] = max(socs) - min(socs)

    # Load sharing. A ratio drifting from 1.0 over time points at unequal
    # cable or terminal resistance -- the pack carrying more does more cycling.
    if have("current"):
        amps = [abs(p["fields"]["current"]) for p in fresh]
        tot = sum(amps)
        if tot > 1:  # ignore near-idle, where percentages are meaningless
            for p, a in zip(fresh, amps):
                fields[f"share_{p['tags'].get('device')}_pct"] = round((a / tot) * 1000) / 10
            fields["share_imbalance_pct"] = round((max(amps) - min(amps)) / tot * 1000) / 10

    # Worst cell across the whole bank, and the widest spread within any pack.
    maxes = [p["fields"]["cell_max_mv"] for p in fresh if isinstance(p["fields"].get("cell_max_mv"), (int, float))]
    mins = [p["fields"]["cell_min_mv"] for p in fresh if isinstance(p["fields"].get("cell_min_mv"), (int, float))]
    if maxes and mins:
        fields["cell_max_mv"] = max(maxes)
        fields["cell_min_mv"] = min(mins)
        fields["cell_delta_mv"] = max(maxes) - min(mins)
    deltas = [p["fields"]["cell_delta_mv"] for p in fresh if isinstance(p["fields"].get("cell_delta_mv"), (int, float))]
    if deltas:
        fields["worst_pack_delta_mv"] = max(deltas)

    temps = [p["fields"]["temp_max_c"] for p in fresh if isinstance(p["fields"].get("temp_max_c"), (int, float))]
    if temps:
        fields["temp_max_c"] = max(temps)

    # Inverter cross-check. RESOLVED: fixed offset of ~1.12 A, not a gain
    # error (see the note in transform()). Left uncorrected by choice; the
    # BMS shunts are ground truth. Kept as a drift monitor: if the gap moves
    # away from ~1.12 A, a sensor has changed and is worth investigating.
    #
    # Found by role rather than a hardcoded device name -- device names are
    # user-configurable (see devconfig.py), so "the inverter" has to be
    # looked up, not assumed to be called "inverter_1".
    inv = next((p for p in state._last.values() if p["tags"].get("role") == "inverter"), None)
    if inv and abs(inv["tick_ts"] - newest) <= MAX_SKEW_S:
        d = inv["fields"].get("battery_current_derived")
        if isinstance(d, (int, float)) and isinstance(fields.get("current"), (int, float)):
            fields["inverter_current_derived"] = d
            fields["inverter_vs_bms_a"] = round(d - fields["current"], 3)

    return {
        "fields": fields,
        "measurement": "bank",
        "tags": {"role": "bank"},
        "tick_ts": newest,
    }
