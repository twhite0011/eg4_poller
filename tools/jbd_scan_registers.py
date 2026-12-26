#!/usr/bin/env python3
"""Read-only diagnostic: probe a range of JBD register numbers and print
whatever comes back for each. Never writes anything -- safe to run
against a live pack at any time. Used to locate the capacity-voltage
table when it isn't at the commonly-documented 0x2F on a given BMS's
firmware (see tools/jbd_capacity_table.py)."""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

import jbd  # noqa: E402


async def scan(port: str, baud: int, lo: int, hi: int):
    dev = jbd.JbdDevice({"name": "scan", "port": port, "baud": baud})
    if not await dev.connect():
        print(f"could not open {port}")
        return
    try:
        for reg in range(lo, hi + 1):
            async with dev._lock:
                try:
                    payload = await dev._transact(reg)
                    hexstr = payload.hex(" ")
                    as_u16 = []
                    if len(payload) % 2 == 0:
                        as_u16 = [int.from_bytes(payload[i:i+2], "big") for i in range(0, len(payload), 2)]
                    print(f"0x{reg:02X}  len={len(payload):2d}  hex=[{hexstr}]  u16={as_u16}")
                except Exception as e:
                    print(f"0x{reg:02X}  ERROR: {e}")
            await asyncio.sleep(0.05)
    finally:
        await dev.close()


if __name__ == "__main__":
    port = sys.argv[1]
    baud = int(sys.argv[2]) if len(sys.argv) > 2 else 9600
    lo = int(sys.argv[3], 0) if len(sys.argv) > 3 else 0x00
    hi = int(sys.argv[4], 0) if len(sys.argv) > 4 else 0x50
    asyncio.run(scan(port, baud, lo, hi))
