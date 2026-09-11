#!/usr/bin/env python3
"""One-off tool to read and fix a JBD/Jiabaida BMS's capacity(SOC)-to-
voltage calibration table (register 0x2F) directly over its RS485/UART
link -- for when the vendor's Bluetooth app can display it but can't
write it (this project's own situation: the Eco-Worthy Cubix packs'
10%/20% tiers came out of the factory with 20% reading a LOWER voltage
than 10%, which makes the BMS's voltage->SOC lookup ambiguous right at
that inversion).

NOT part of the normal poller -- this is deliberately a standalone
script you run by hand, once, against a port the poller is NOT
currently using. See app/jbd.py's build_write_request/write_register
docstrings for the write protocol itself (factory-mode unlock, the
register, the commit-on-exit requirement).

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

`write` refuses to do anything without --confirm. It reads the table
first and prints it either way, enters factory mode, writes the
corrected table below, exits factory mode (the actual EEPROM commit),
waits, and reads it back to prove the change stuck -- printing a clear
per-tier diff at the end, not just "done".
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
# firmware quirk, register 0x2F meaning something else on this BMS)
# is surfaced as a loud warning instead of silently overwriting tiers
# nobody asked to change.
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
        lines.append(f"  {pct:>3}%  {b}mV -> {a}mV{mark}")
    return "\n".join(lines)


async def read_table(dev: jbd.JbdDevice) -> dict[int, int]:
    if not await dev.connect():
        raise ConnectionError(f"could not open {dev.port}")
    async with dev._lock:
        payload = await dev._transact(jbd.CAPACITY_TABLE_REG)
    return jbd.decode_capacity_table(payload)


async def do_read(port: str, baud: int):
    dev = jbd.JbdDevice({"name": "fixture", "port": port, "baud": baud})
    try:
        table = await read_table(dev)
    finally:
        await dev.close()
    print(f"register 0x{jbd.CAPACITY_TABLE_REG:02X} on {port}:")
    print(" ", fmt_table(table))
    if table == EXPECTED_CURRENT:
        print("matches the screenshot's known-bad table exactly -- safe to proceed to `write`.")
    else:
        print("WARNING: does NOT match the expected pre-fix table "
              f"({fmt_table(EXPECTED_CURRENT)}).")
        print("Do not run `write` against this port without checking why first --")
        print("wrong pack, different firmware, or 0x2F means something else here.")


async def do_write(port: str, baud: int, confirm: bool):
    dev = jbd.JbdDevice({"name": "fixture", "port": port, "baud": baud})
    try:
        before = await read_table(dev)
        print(f"current table on {port}:")
        print(" ", fmt_table(before))

        if before != EXPECTED_CURRENT:
            print("WARNING: does NOT match the expected pre-fix table "
                  f"({fmt_table(EXPECTED_CURRENT)}).")
            print("Refusing to write -- rerun `read` and confirm what's actually on this port first.")
            return

        print("\nwill write:")
        print(diff_table(before, CORRECTED))

        if not confirm:
            print("\n(dry run -- pass --confirm to actually write this)")
            return

        print("\nentering factory mode...")
        await dev.write_register(jbd.FACTORY_MODE_REG, jbd.FACTORY_MODE_ENTER)

        print(f"writing register 0x{jbd.CAPACITY_TABLE_REG:02X}...")
        await dev.write_register(jbd.CAPACITY_TABLE_REG, jbd.encode_capacity_table(CORRECTED))

        print("exiting factory mode (this is what commits it to EEPROM)...")
        await dev.write_register(jbd.FACTORY_MODE_REG, jbd.FACTORY_MODE_EXIT)

        await asyncio.sleep(1.0)   # give the BMS a moment before reading itself back

        after = await read_table(dev)
        print("\nreadback:")
        print(diff_table(before, after))
        if after == CORRECTED:
            print("\nconfirmed: table now matches the corrected values exactly.")
        else:
            print("\nWARNING: readback does NOT match what was intended -- "
                  "do not assume this took; inspect before trusting the pack's SOC%.")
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
