# JBD (Eco-Worthy Cubix) register findings

What was learned by probing two Eco-Worthy Cubix 100 packs (JBD BMS) over
RS485 between 2026-09-11 and 2026-10-04. The board reports itself as
`JBD48200000`.

The BMS speaks two protocols on the same port. The poller uses the `DD`
protocol, which most of this page covers. The vendor's PC tool uses a
[Modbus-style one](#second-protocol-modbus-0x78--0x79).

**Reads work on both. `DD` writes to the capacity tiers are acknowledged but
do not change anything.** Modbus-style writes do take effect, but nobody has
found the tiers' address there. The project's own scripts have not changed
any BMS setting.

Three confidence levels are used below:

- **Confirmed**: the value matched a labelled field in the pack's own app.
- **Matches live data**: the raw value equals a field already decoded from
  the `0x03` frame, on both packs.
- **Unconfirmed**: a guess from the value's shape. Do not build on it.

## Frames

```
Read:   DD A5 <reg> 00 <chk_hi> <chk_lo> 77
Write:  DD 5A <reg> <len> <data...> <chk_hi> <chk_lo> 77
```

All values are big-endian. The request and response checksums differ:

```
Request:   (0x10000 - (reg + len + sum(data))) & 0xFFFF
Response:  (0x10000 - (len + sum(data))) & 0xFFFF
```

Leaving `reg` out of a write request makes the BMS ignore it silently. Reads
have no data, so either formula gives them the right checksum.

## Factory mode

| Action | Frame | Result |
|---|---|---|
| Enter | `DD 5A 00 02 56 78 FF 30 77` | Empty ack |
| Exit and save | `DD 5A 01 02 28 28 FF AD 77` | From bms-tools; used in the 09-15 tests, reply not recorded here |
| Exit and discard | `DD 5A 01 02 00 00 FF FD 77` | From bms-tools; used in the 09-15 tests, reply not recorded here |

Factory mode opens with a write of `56 78` to register `0x00` and closes with
a write to register `0x01`, not `0x00`.

## Capacity tiers (confirmed)

Each tier is its own 2-byte register, in mV. It is not the single 20-byte
block at `0x2F` that is commonly documented; on this firmware `0x2F` returns
2 bytes. All ten values matched the app, and both packs read the same.

| Tier | Register | Value (mV) |
|---|---|---|
| 100% | `0x47` | 3350 |
| 90% | `0x42` | 3330 |
| 80% | `0x32` | 3329 |
| 70% | `0x43` | 3325 |
| 60% | `0x33` | 3322 |
| 50% | `0x44` | 3301 |
| 40% | `0x34` | 3280 |
| 30% | `0x45` | 3280 |
| 20% | `0x35` | 3219 |
| 10% | `0x46` | 3220 |

The 10% and 20% tiers are inverted (10% reads higher than 20%). Correcting
that was the reason for this work, and it is still not corrected.

30% and 40% hold the same value, so matching values alone cannot tell `0x34`
from `0x45`. That assignment rests on the pattern of the other registers.

## Write history

Tests that wrote a tier used register `0x45` (30%).

| Date | Attempt | Result |
|---|---|---|
| 09-11 | Enter factory mode, then write | No response in 20 s |
| 09-11 | Same, after reading `0x10`-`0xA2` and `0xAA` in order ("read priming") | No response in 8 s |
| 09-15 | Corrected checksum, writing the tier's own value back | Ack |
| 09-15 | Corrected checksum, writing a value 1 mV higher | Ack, but the value did not change, even when read back before leaving factory mode |
| 09-15 | Default password sent to `0x06` first | `0x06` timed out |
| 09-15 | Password reset sent to `0x09` | `0x09` timed out |

The silence on 09-11 was this project's own bug: the request checksum left out
the register byte (fixed in `1dbbe92`). It did not show that the BMS refuses
writes, and it means the read-priming idea never got a fair test.

With the checksum fixed, the BMS acknowledges a tier write without applying
it. The reason is not known. The password registers do not answer on this
firmware.

An ack is therefore not proof of a write. Always read the value back.

Some comments in `app/jbd.py` and `tools/jbd_capacity_table.py` still say a
password is needed. They predate the 09-15 tests.

## Second protocol: Modbus `0x78` / `0x79`

`tools/jbd_modbus.py` reads this protocol. It can only read, on purpose.

```
Read request:    01 78 <start:2> <end:2> 00 00 <crc:2>
Read response:   01 78 <start:2> <end:2> <len:2> <data...> <crc:2>
Write request:   01 79 <start:2> <end:2> <len:2> <payload...> <crc:2>
Write response:  01 79 <start:2> <end:2> 00 00 <crc:2>
```

The CRC is CRC16-Modbus, low byte first. Addresses are byte offsets, and `end`
is exclusive. Every captured write payload starts with `11 4A 42 44`.

The frames come from a capture of the vendor's PC tool changing the balance
delta from 10 to 15 mV and back. The value moved both times, so these writes
take effect. Reads were then checked on one pack.

| Address | Contents | Basis |
|---|---|---|
| `0x1C04` | Balance start voltage | Capture, and read from a pack |
| `0x1C06` | Balance delta (mV) | Capture, and read from a pack |
| `0x3000` | Live cell voltages (mV) | Read from a pack |
| `0x3800` | Cell capacity calibration, a 4-point percent/mV curve at +104, protection thresholds | Read from a pack; exact fields unconfirmed |
| `0x4000` | All zeros | Read from a pack |

Cell undervoltage protect read 2700 mV here, with release at 2900 mV. Those
do not match the `0x1A` / `0x1B` values below, one more reason to treat those
guesses as unconfirmed.

About 40 block addresses were swept and none held the ten capacity tiers. The
next useful step is a capture of the vendor's tool changing one tier, or an
answer from Eco-Worthy or Jiabaida. Do not guess an address on a live BMS.

Until the tiers can be fixed, the poller works around them by counting
amp-hours itself, starting from each full charge (`app/derive.py`).

## Other registers

### Confirmed against the app

| Register | Value | Field |
|---|---|---|
| `0x10` | 10000 | Total battery capacity (10 mAh units) |
| `0x11` | 8000 | Total cycle capacity (10 mAh units) |
| `0x12` | 3600 | Cell full voltage (mV) |
| `0x13` | 2700 | Cell minimal voltage (mV) |
| `0x14` | 30 | Delta to balance (mV) |
| `0x2A` | 3400 | Balancer start voltage (mV) |

### Matches live data

| Register | Pack 1 | Pack 2 | Same value as |
|---|---|---|---|
| `0x15` | 13497 | 13495 | Production date, `0x03` offset 10-11 |
| `0x17` | 35 | 26 | Cycle count, `0x03` offset 8-9 |

### Unconfirmed

| Register | Value | Guess |
|---|---|---|
| `0x18` / `0x19` | 3381 / 3231 | Cell overvoltage protect / release (mV) |
| `0x1A` / `0x1B` | 2731 / 2781 | Cell undervoltage protect / release (mV) |
| `0x1C` / `0x1D` | 3381 / 3231 | Same values as `0x18` / `0x19`; reason unknown |
| `0x1E` / `0x1F` | 2531 / 2581 | Another protect / release pair |
| `0x20` / `0x21` | 5840 / 5440 | Pack overvoltage protect / release (10 mV) |
| `0x22` / `0x23` | 4000 / 4800 | Pack undervoltage protect / release (10 mV) |
| `0x24`-`0x27` | 3650, 3400, 2500, 3000 | Unknown |
| `0x28` / `0x29` | 12000 / -12000 (signed) | Charge / discharge overcurrent; scale unknown |
| `0x2B`-`0x2E` | 10, 2, 0, 0 | Unknown |
| `0x2F` | 16 | Possibly cell count |
| `0x36`-`0x3D` | 3750, 2500, 226, 247, 259, 257, 771, 771 | Unknown |
| `0x3F` | 572 | Unknown |
| `0x16` | 0 (pack 1), 6 (pack 2) | Unknown; differs between packs |
| `0x3E` | 3160 (pack 1), 2648 (pack 2) | Unknown; differs between packs |
| `0x30`, `0x31`, `0x40`, `0x41`, `0x48`-`0x51` | 0 | Unknown |
| `0x05`, `0xA2` | ASCII | Model string |
| `0xA0` | ASCII `JBD48200000` | Board ID |
| `0xA1` | ASCII | Serial or production code |
| `0xAA` | 24 bytes | Unknown |

`0x0A`-`0x0C` and `0x0F` replied, but failed the driver's checksum check, so
their contents were not decoded. For `0x0A`-`0x0C` the checksum is off by
exactly the register number. `0x52`-`0x9F` did not answer.

## Repeating this safely

- Stop the poller first (`docker compose stop eg4poll`). Two programs on one
  RS485 port corrupt each other's frames.
- `tools/jbd_scan_registers.py`, `tools/jbd_modbus.py` and
  `tools/jbd_capacity_table.py read` only send reads.
- `tools/jbd_capacity_table.py write --confirm`, `tools/jbd_debug_persist.py`
  and `tools/jbd_debug_auth.py` send writes to a live BMS. The two debug
  scripts start writing as soon as they run, with no confirmation.
- `jbd_capacity_table.py write --confirm` does not leave factory mode if a
  write fails partway.
