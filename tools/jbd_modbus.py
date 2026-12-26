#!/usr/bin/env python3
"""JBD BMS over its SECOND protocol: Modbus-RTU framing with vendor
function codes 0x78 (block read) and 0x79 (block write).

This is NOT the DD/A5/5A protocol app/jbd.py uses. That one is a dead end
for writes on this firmware: with the request checksum finally correct it
ACKs a parameter write and then silently does not apply it (proven by
reading the value back inside factory mode -- tools/jbd_debug_persist.py),
and its password registers 0x06/0x09 are not implemented at all
(tools/jbd_debug_auth.py). Writes there cannot be made to work.

This protocol is what the vendor's own PC tool uses, and on it writes
demonstrably DO stick: a user capture caught it changing the balance
delta 10 mV -> 15 mV -> 10 mV, with the value confirmed moving in the
settings block readback either side of each write.

Frame shapes, all CRC16-Modbus (poly 0xA001, little-endian on the wire),
every byte below verified against that capture:

  read  req: 01 78 <start:2> <end:2> 0000                <crc:2>
  read  rsp: 01 78 <start:2> <end:2> <len:2> <data:len>   <crc:2>
  write req: 01 79 <start:2> <end:2> <len:2> <payload>    <crc:2>
  write rsp: 01 79 <start:2> <end:2> 0000                <crc:2>

A write payload is NOT just the value: it carries a fixed 4-byte prefix
11 4A 42 44 ("\\x11JBD") ahead of the data, on every write the capture
contains. That constant is almost certainly why the GUI's password box
was irrelevant -- the tool sends this regardless of what is typed there.

Addresses are BYTE offsets within a block, not word indices: in block
0x1C the capture's write targeted 0x1C06 and the value that changed sat
at byte offset 6 of the same block's read. `end` is exclusive.
"""

import argparse
import sys
import time

import serial


def crc16(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def frame(addr: int, func: int, start: int, end: int, payload: bytes = b"") -> bytes:
    body = bytes([addr, func]) + start.to_bytes(2, "big") + end.to_bytes(2, "big") \
        + len(payload).to_bytes(2, "big") + payload
    c = crc16(body)
    return body + bytes([c & 0xFF, (c >> 8) & 0xFF])


def transact(ser, req: bytes, timeout: float = 2.0) -> bytes:
    ser.reset_input_buffer()
    ser.write(req)
    ser.flush()
    deadline = time.time() + timeout
    buf = b""
    while time.time() < deadline:
        chunk = ser.read(256)
        if chunk:
            buf += chunk
            # Header is 8 bytes; once we have it we know the full length.
            if len(buf) >= 8:
                need = 8 + int.from_bytes(buf[6:8], "big") + 2
                if len(buf) >= need:
                    buf = buf[:need]
                    break
        else:
            if buf:
                break
    if len(buf) < 10:
        raise TimeoutError(f"short/no response ({len(buf)} bytes: {buf.hex(' ')})")
    body, got = buf[:-2], int.from_bytes(buf[-2:], "little")
    if crc16(body) != got:
        raise ValueError(f"CRC mismatch: got {got:04X} want {crc16(body):04X} in {buf.hex(' ')}")
    return buf


def read_block(ser, start: int, end: int) -> bytes:
    rsp = transact(ser, frame(1, 0x78, start, end))
    n = int.from_bytes(rsp[6:8], "big")
    return rsp[8:8 + n]


def show(start: int, data: bytes) -> None:
    print(f"  block 0x{start:04X}: {len(data)} bytes")
    for off in range(0, len(data), 16):
        row = data[off:off + 16]
        words = " ".join(f"{int.from_bytes(row[i:i+2],'big'):5d}" for i in range(0, len(row) - 1, 2))
        print(f"    +{off:03d}  {row.hex(' '):<48}  {words}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("port")
    ap.add_argument("--baud", type=int, default=9600)
    ap.add_argument("--blocks", default="0x1C",
                    help="comma-separated block bases to read, e.g. 0x10,0x18,0x1C,0x20,0x28")
    ap.add_argument("--span", type=lambda x: int(x, 0), default=0xA0,
                    help="bytes to request per block (default 0xA0)")
    ap.add_argument("--find", default="",
                    help="comma-separated u16 values to locate (e.g. the capacity table)")
    args = ap.parse_args()

    bases = [int(b, 0) for b in args.blocks.split(",")]
    want = [int(v) for v in args.find.split(",") if v.strip()]

    ser = serial.Serial(args.port, args.baud, timeout=0.3)
    try:
        for base in bases:
            start = base << 8 if base <= 0xFF else base
            try:
                data = read_block(ser, start, start + args.span)
            except Exception as e:
                print(f"  block 0x{start:04X}: FAILED -- {e}")
                continue
            show(start, data)
            if want:
                words = [int.from_bytes(data[i:i+2], "big") for i in range(0, len(data) - 1, 2)]
                for v in want:
                    hits = [f"+{i*2}" for i, w in enumerate(words) if w == v]
                    print(f"      find {v:5d} -> {', '.join(hits) if hits else 'not in this block'}")
            print()
    finally:
        ser.close()


if __name__ == "__main__":
    main()
