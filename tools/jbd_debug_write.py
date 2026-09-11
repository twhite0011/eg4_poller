#!/usr/bin/env python3
"""Diagnostic: exit factory mode defensively, then attempt exactly one
tier write with extra timing/logging, to see exactly where a write
transaction is failing."""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

import jbd  # noqa: E402


async def main(port: str, baud: int):
    dev = jbd.JbdDevice({"name": "dbg", "port": port, "baud": baud, "timeout": 20.0})
    if not await dev.connect():
        print("connect failed")
        return

    try:
        print("defensively exiting factory mode (in case a prior attempt left it open)...")
        try:
            resp = await dev.write_register(jbd.FACTORY_MODE_REG, jbd.FACTORY_MODE_EXIT)
            print("  exit response:", resp.hex(" "))
        except Exception as e:
            print("  exit attempt raised (may be harmless if it wasn't open):", repr(e))

        await asyncio.sleep(0.3)

        print("\nreading 30% tier (reg 0x45) before touching anything...")
        async with dev._lock:
            payload = await dev._transact(jbd.CAPACITY_TIER_REGS[30])
        print("  current 30%% raw:", payload.hex(" "), "=", int.from_bytes(payload, "big"), "mV")

        print("\nentering factory mode...")
        resp = await dev.write_register(jbd.FACTORY_MODE_REG, jbd.FACTORY_MODE_ENTER)
        print("  enter response:", resp.hex(" "))

        await asyncio.sleep(0.5)

        print("\nwriting 30% tier (reg 0x45) = 3270 mV as a test...")
        resp = await dev.write_register(jbd.CAPACITY_TIER_REGS[30], (3270).to_bytes(2, "big"))
        print("  write response:", resp.hex(" "))

    finally:
        await asyncio.sleep(0.3)
        print("\nexiting factory mode (commit)...")
        try:
            resp = await dev.write_register(jbd.FACTORY_MODE_REG, jbd.FACTORY_MODE_EXIT)
            print("  exit response:", resp.hex(" "))
        except Exception as e:
            print("  exit FAILED:", repr(e))
        await dev.close()


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 9600))
