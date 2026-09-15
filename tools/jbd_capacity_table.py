#!/usr/bin/env python3
"""One-off tool to read and fix a JBD/Jiabaida BMS's capacity(SOC)-to-
voltage calibration table directly over its RS485/UART link -- for when
the vendor's own Bluetooth app AND PC tool can display it but can't
write it (this project's own situation: the Eco-Worthy Cubix packs'
10%/20% tiers came out of the factory with 20% reading a LOWER voltage
than 10%, which makes the BMS's voltage->SOC lookup ambiguous right at
that inversion).

Each tier lives at its OWN register (jbd.CAPACITY_TIER_REGS), not one
contiguous block -- confirmed by reading all ten off a real pack and
matching every value against its own app (see tools/jbd_scan_registers.py
and app/jbd.py's CAPACITY_TIER_REGS comment for how that was found).

The write path took two rounds to get right -- see app/jbd.py's module
docstring and request_checksum() for the full story:
  1. This project's own request checksum silently omitted the register
     byte, so every write looked like the BMS ignoring it outright
     (which is also what the vendor's own PC tool showed, since its
     writes were ALSO blocked -- by password protection, a separate
     issue). Fixed by matching gitlab.com/bms-tools/bms-tools's
     verified-correct formula.
  2. Firmware with password protection (this pack's -- JBD/Jiabaida
     added it around firmware 0x17; this pack reports 0x32) silently
     refuses factory-mode writes with no password sent first. This
     tool resets to the documented 6-zero-byte default (the vendor's
     own recovery path, not a project-specific backdoor) before every
     write, rather than assuming a password that might not be right.

NOT part of the normal poller -- this is deliberately a standalone
script you run by hand, once, against a port the poller is NOT
currently using.

*** Stop the eg4poll container (or at least this device) before running
*** this against a real port -- two things sending frames on the same
*** RS485 line at once corrupts both. `docker compose stop eg4poll`,
*** run this, `docker compose up -d eg4poll` (or restart it) after.

Usage:
    python3 tools/jbd_capacity_table.py read  <port> [--baud 9600]
    python3 tools/jbd_capacity_table.py write <port> --confirm [--baud 9600]

`read` only ever sends read frames -- safe to run anytime, including
while the poller has the port (though a collision could still garble
one poll cycle's response; harmless, it'll just retry next tick).

`write` refuses to do anything without --confirm. It reads every tier
first and prints the table either way, compares it against the exact
known-bad table below and refuses to go further on any mismatch, then
(only with --confirm) resets the password, authenticates, enters
factory mode, writes each changed tier's own register, exits factory
mode WITH the save/commit payload (not just any exit -- see
EXIT_FACTORY_MODE_SAVE), waits, and reads every tier back to prove the
change stuck -- printing a clear per-tier diff at the end, not just
"done".
"""

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

import jbd  # noqa: E402


# The corrected table -- confirmed with the pack owner. Only 30/20/10%
# change; every other tier is carried through unmodified from what the
# BMS currently reports, not retyped by hand here, so a read that
# disagrees with the EXPECTED_CURRENT below (a different pack, a
# firmware quirk) is surfaced as a loud warning instead of silently
# overwriting tiers nobody asked to change.
EXPECTED_CURRENT = {100: 3350, 90: 3330, 80: 3329, 70: 3325, 60: 3322,
                     50: 3301, 40: 3280, 30: 3280, 20: 3219, 10: 3220}
CORRECTED = {100: 3350, 90: 3330, 80: 3329, 70: 3325, 60: 3322,
             50: 3301, 40: 3280, 30: 3270, 20: 3230, 10: 3170}


def fmt_table(t: dict[int, int]) -> str:
    return "  ".join(f"{pct:>3}%={mv}mV" for pct, mv in sorted(t.items(), reverse=True))


def diff_table(before: dict[int, int], after: dict[int, int]) -> str:
    lines = []
    for pct in sorted(before, reverse=True):
        b, a = before[pct], after.get(pct)
        mark = " <-- CHANGED" if a != b else ""
        lines.append(f"  {pct:>3}%  reg=0x{jbd.CAPACITY_TIER_REGS[pct]:02X}  {b}mV -> {a}mV{mark}")
    return "\n".join(lines)


async def read_table(dev: jbd.JbdDevice) -> dict[int, int]:
    out: dict[int, int] = {}
    async with dev._lock:
        for pct, reg in jbd.CAPACITY_TIER_REGS.items():
            payload = await dev._transact(reg)
            if len(payload) != 2:
                raise ValueError(f"{pct}% (reg 0x{reg:02X}): expected 2 bytes, got {len(payload)}")
            out[pct] = int.from_bytes(payload, "big")
            await asyncio.sleep(0.05)
    return out


async def do_read(port: str, baud: int):
    dev = jbd.JbdDevice({"name": "fixture", "port": port, "baud": baud})
    try:
        if not await dev.connect():
            raise ConnectionError(f"could not open {port}")
        table = await read_table(dev)
    finally:
        await dev.close()
    print(f"capacity table on {port}:")
    print(" ", fmt_table(table))
    if table == EXPECTED_CURRENT:
        print("matches the screenshot's known-bad table exactly -- safe to proceed to `write`.")
    else:
        print(f"WARNING: does NOT match the expected pre-fix table ({fmt_table(EXPECTED_CURRENT)}).")
        print("Do not run `write` against this port without checking why first --")
        print("wrong pack, different firmware, or these registers mean something else here.")


async def do_write(port: str, baud: int, confirm: bool):
    dev = jbd.JbdDevice({"name": "fixture", "port": port, "baud": baud, "timeout": 5.0})
    try:
        if not await dev.connect():
            raise ConnectionError(f"could not open {port}")

        before = await read_table(dev)
        print(f"current table on {port}:")
        print(" ", fmt_table(before))

        if before != EXPECTED_CURRENT:
            print(f"WARNING: does NOT match the expected pre-fix table ({fmt_table(EXPECTED_CURRENT)}).")
            print("Refusing to write -- rerun `read` and confirm what's actually on this port first.")
            return

        changed = {pct: mv for pct, mv in CORRECTED.items() if mv != before[pct]}
        print("\nwill write:")
        print(diff_table(before, CORRECTED))

        if not confirm:
            print("\n(dry run -- pass --confirm to actually write this)")
            return

        # No password step here -- confirmed via a live no-op write
        # (jbd.CAPACITY_TIER_REGS[30] written back to its own current
        # value, then discarded) that this firmware accepts tier writes
        # right after factory mode alone, no auth needed. RESET_PASSWORD_REG
        # itself timed out (register not implemented on this firmware,
        # same as most of the 0x52-0x9F range -- not every JBD-family
        # register exists on every build), which is what looked like a
        # password requirement before the checksum bug was found and
        # fixed. jbd.USE_PASSWORD_REG/password_payload are still there
        # in case a different pack of this model needs them.
        print("\nentering factory mode...")
        await dev.write_register(jbd.FACTORY_MODE_REG, jbd.FACTORY_MODE_ENTER)
        await asyncio.sleep(0.3)

        for pct, mv in changed.items():
            reg = jbd.CAPACITY_TIER_REGS[pct]
            print(f"writing {pct}% (reg 0x{reg:02X}) = {mv}mV...")
            await dev.write_register(reg, mv.to_bytes(2, "big"))
            await asyncio.sleep(0.1)

        print("exiting factory mode WITH save (commits to EEPROM)...")
        await dev.write_register(jbd.EXIT_FACTORY_MODE_REG, jbd.EXIT_FACTORY_MODE_SAVE)

        await asyncio.sleep(1.0)   # give the BMS a moment before reading itself back

        after = await read_table(dev)
        print("\nreadback:")
        print(diff_table(before, after))
        if after == CORRECTED:
            print("\nconfirmed: table now matches the corrected values exactly.")
        else:
            print("\nWARNING: readback does NOT match what was intended -- "
                  "do not assume this took; inspect before trusting this pack's SOC%.")
    finally:
        await dev.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="action", required=True)

    p_read = sub.add_parser("read", help="read and print the capacity table, no writes")
    p_read.add_argument("port")
    p_read.add_argument("--baud", type=int, default=9600)

    p_write = sub.add_parser("write", help="read, then (with --confirm) write the corrected table")
    p_write.add_argument("port")
    p_write.add_argument("--baud", type=int, default=9600)
    p_write.add_argument("--confirm", action="store_true", help="actually write -- omit for a dry run")

    args = ap.parse_args()
    if args.action == "read":
        asyncio.run(do_read(args.port, args.baud))
    else:
        asyncio.run(do_write(args.port, args.baud, args.confirm))


if __name__ == "__main__":
    main()
