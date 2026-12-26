#!/usr/bin/env python3
"""Diagnostic: does sending the default (6-zero-byte) password via
USE_PASSWORD_REG (0x06) -- BEFORE entering factory mode, matching
bmstools' enterFactory() order exactly -- make a tier write actually
take effect? The last test showed writes get ACKed but silently don't
change anything, even read back in-session -- which a no-op write can't
tell apart from a genuinely-working write, so this uses a real +1mV
change and checks the in-session read immediately after writing.

Always attempts to restore the original value afterward."""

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
    dev = jbd.JbdDevice({"name": "dbga", "port": port, "baud": baud, "timeout": 5.0})
    if not await dev.connect():
        print("connect failed")
        return

    original = None
    try:
        original = await read_tier(dev)
        test_value = original + 1
        print(f"original 30% = {original} mV; test value = {test_value} mV")

        print("\nsending default password (reg 0x06) BEFORE factory mode...")
        try:
            resp = await dev.write_register(jbd.USE_PASSWORD_REG, jbd.password_payload(jbd.DEFAULT_PASSWORD))
            print("  password response:", resp.hex(" "), "(empty ack)")
        except Exception as e:
            print("  password step FAILED:", repr(e))
        await asyncio.sleep(0.2)

        print("entering factory mode...")
        await dev.write_register(jbd.FACTORY_MODE_REG, jbd.FACTORY_MODE_ENTER)
        await asyncio.sleep(0.2)

        print(f"writing 30% = {test_value} mV...")
        await dev.write_register(REG, test_value.to_bytes(2, "big"))
        await asyncio.sleep(0.2)

        print("reading back WHILE STILL in factory mode...")
        mid = await read_tier(dev)
        print(f"  -> {mid} mV -- {'TOOK EFFECT' if mid == test_value else 'still did not take effect'}")

        print("\nexiting factory mode WITH save...")
        await dev.write_register(jbd.EXIT_FACTORY_MODE_REG, jbd.EXIT_FACTORY_MODE_SAVE)
        await asyncio.sleep(1.0)
        after = await read_tier(dev)
        print(f"after exit+save: 30% = {after} mV -- {'STUCK' if after == test_value else 'reverted/unchanged'}")

    finally:
        if original is not None:
            try:
                print(f"\nrestoring original value {original} mV...")
                await dev.write_register(jbd.USE_PASSWORD_REG, jbd.password_payload(jbd.DEFAULT_PASSWORD))
                await asyncio.sleep(0.2)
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
