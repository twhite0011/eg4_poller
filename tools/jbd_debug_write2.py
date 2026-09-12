#!/usr/bin/env python3
"""Diagnostic v2: test whether reading registers 0x10-0xA2 (+0xAA) in order
right after entering factory/EEPROM mode is what "arms" the BMS to accept
a subsequent parameter write -- per community reverse-engineering of the
JBDTool PC software's own traffic (a plain factory-mode-then-write, with
no read priming in between, got zero response in the first attempt).

Writes 30% (reg 0x45) back to its OWN currently-read value -- a genuine
no-op even if the write succeeds, so this is safe to run regardless of
outcome.
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

import jbd  # noqa: E402

READ_PRIME_REGS = list(range(0x10, 0xA3)) + [0xAA]


async def main(port: str, baud: int):
    dev = jbd.JbdDevice({"name": "dbg2", "port": port, "baud": baud, "timeout": 8.0})
    if not await dev.connect():
        print("connect failed")
        return

    try:
        print("defensively exiting factory mode first...")
        try:
            await dev.write_register(jbd.FACTORY_MODE_REG, jbd.FACTORY_MODE_EXIT)
        except Exception as e:
            print("  (harmless if it wasn't open):", repr(e))
        await asyncio.sleep(0.3)

        print("reading current 30% tier (reg 0x45) as our no-op target value...")
        async with dev._lock:
            current_30 = int.from_bytes(await dev._transact(jbd.CAPACITY_TIER_REGS[30]), "big")
        print(f"  current 30% = {current_30} mV -- will write this same value back")

        print("\nentering factory mode...")
        await dev.write_register(jbd.FACTORY_MODE_REG, jbd.FACTORY_MODE_ENTER)
        await asyncio.sleep(0.3)

        print(f"priming: reading {len(READ_PRIME_REGS)} registers 0x10..0xA2 + 0xAA, in order...")
        ok, failed = 0, 0
        async with dev._lock:
            for reg in READ_PRIME_REGS:
                try:
                    await dev._transact(reg)
                    ok += 1
                except Exception:
                    failed += 1
                await asyncio.sleep(0.02)
        print(f"  primed: {ok} ok, {failed} failed/no-response (expected -- most of that range is unimplemented here)")

        print(f"\nwriting 30% tier (reg 0x45) = {current_30} mV (no-op value) as the real test...")
        try:
            resp = await dev.write_register(jbd.CAPACITY_TIER_REGS[30], current_30.to_bytes(2, "big"))
            print("  SUCCESS -- write response:", resp.hex(" "), "(empty is a normal ack)")
        except Exception as e:
            print("  STILL FAILED:", repr(e))

    finally:
        await asyncio.sleep(0.3)
        print("\nexiting factory mode (commit)...")
        try:
            resp = await dev.write_register(jbd.FACTORY_MODE_REG, jbd.FACTORY_MODE_EXIT)
            print("  exit response:", resp.hex(" "))
        except Exception as e:
            print("  exit FAILED:", repr(e))
        await asyncio.sleep(0.5)

        print("\nreading 30% tier back to confirm it's still the same (no-op, so it must be unchanged)...")
        async with dev._lock:
            after = int.from_bytes(await dev._transact(jbd.CAPACITY_TIER_REGS[30]), "big")
        print(f"  30% now reads {after} mV -- {'OK, unchanged' if after == current_30 else 'MISMATCH -- investigate before trusting this pack'}")

        await dev.close()


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 9600))
