#!/usr/bin/env python3
"""Diagnostic: does a tier write actually take effect WHILE still inside
factory mode (before exit), or does even the in-session read show the
old value? And does a longer wait after exit-with-save change anything?
Uses the 30% tier, writing a value 1mV off its current reading so it's
unambiguous but trivially reversible, and always attempts to restore
the original value afterward regardless of outcome."""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

import jbd  # noqa: E402

REG = jbd.CAPACITY_TIER_REGS[30]


async def read_tier(dev):
    async with dev._lock:
        return int.from_bytes(await dev._transact(REG), "big")


async def main(port: str, baud: int):
    dev = jbd.JbdDevice({"name": "dbgp", "port": port, "baud": baud, "timeout": 5.0})
    if not await dev.connect():
        print("connect failed")
        return

    original = None
    try:
        original = await read_tier(dev)
        test_value = original + 1
        print(f"original 30% = {original} mV; test value = {test_value} mV")

        print("\nentering factory mode...")
        await dev.write_register(jbd.FACTORY_MODE_REG, jbd.FACTORY_MODE_ENTER)
        await asyncio.sleep(0.2)

        print(f"writing 30% = {test_value} mV...")
        await dev.write_register(REG, test_value.to_bytes(2, "big"))
        await asyncio.sleep(0.2)

        print("reading back WHILE STILL in factory mode (before exit)...")
        mid = await read_tier(dev)
        print(f"  -> {mid} mV -- {'write took effect in-session' if mid == test_value else 'write did NOT take effect even in-session'}")

        print("\nexiting factory mode WITH save...")
        await dev.write_register(jbd.EXIT_FACTORY_MODE_REG, jbd.EXIT_FACTORY_MODE_SAVE)

        for wait_s in (1.0, 2.0, 3.0):
            await asyncio.sleep(wait_s)
            after = await read_tier(dev)
            print(f"  {wait_s}s after exit: 30% = {after} mV -- {'STUCK' if after == test_value else 'reverted/unchanged'}")

    finally:
        # Always try to leave the pack in its original state.
        if original is not None:
            try:
                print(f"\nrestoring original value {original} mV...")
                await dev.write_register(jbd.FACTORY_MODE_REG, jbd.FACTORY_MODE_ENTER)
                await asyncio.sleep(0.2)
                await dev.write_register(REG, original.to_bytes(2, "big"))
                await asyncio.sleep(0.2)
                await dev.write_register(jbd.EXIT_FACTORY_MODE_REG, jbd.EXIT_FACTORY_MODE_SAVE)
                await asyncio.sleep(1.0)
                final = await read_tier(dev)
                print(f"  30% now reads {final} mV -- {'restored OK' if final == original else 'MISMATCH, needs attention'}")
            except Exception as e:
                print("  restore attempt raised:", repr(e))
        await dev.close()


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 9600))
