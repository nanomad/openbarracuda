# Razer Barracuda 2.4 HID Protocol

Reverse-engineered from Razer Synapse 4 middleware logs and extracted JS bundles.

## Overview

The dongle (VID `1532`, PID `0584`) exposes a vendor-defined HID interface (usage page `0xFF00`) on USB interface 3. Communication uses 64-byte interrupt transfers with a custom "PA" protocol.

## Packet Format

### Command (host → dongle)

```
Byte  0:    0x02              Report ID
Byte  1:    0x80              Protocol marker
Byte  2:    LEN               Payload length (0x07-0x12)
Bytes 3-4:  0x00 0x00         Reserved
Bytes 5-6:  0x50 0x41         Magic "PA"
Byte  7:    SUBCMD            0x08=register read/write, 0x0E=remote mode
Byte  8:    0x00              Reserved
Byte  9:    CLASS             Register class (0x02, 0x03, 0x04, 0x06, 0x0D)
Byte 10:    REG_ID            Register ID
Bytes 11+:  [ARGS...]         Optional arguments
Remaining:  0x00 padding to 64 bytes
```

### Response (dongle → host)

Responses contain sub-frames with the marker pattern:

```
0x00 LL 0x00 REG VER1 VER2 [DATA...]
```

- `LL` = data length (0x04 for single-byte, larger for multi-byte like serial)
- `REG` = register ID that was queried
- `VER1.VER2` = data version (1.x = live, 2.x = stale/cached — skip these)
- `DATA` = value bytes

Multiple sub-frames can appear in a single 64-byte response.

## Communication Protocol

Synapse sends `setRemoteMode(1)` **before every single register read**. The sequence for each query is:

1. Write: `setRemoteMode(1)` (subcmd 0x0E, class 0x02, reg 0xE1, arg 0x01)
2. Read response (confirm remote mode active)
3. Write: register query (subcmd 0x08, class/reg/args)
4. Read response(s), matching by register ID in sub-frames

### Timing (from Synapse `AudioMxicMabelT1_ecr` constructor)

- 5ms between writes
- 5ms between write and first read
- 5ms between read attempts
- 10ms retry delay when dongle reports busy
- Max 10 read retries, 20 write retries

## Register Map

### Read Registers (class 0x03)

| Reg ID | Name | Value |
|--------|------|-------|
| 0x00 | Serial Number | Multi-byte ASCII (e.g. "IN2530D17300533") |
| 0x01 | Edition ID | 0=standard, 128=quartz pink, 129=mercury white |
| 0x19 | Sidetone Volume | Raw 0-15 (maps to 0-100% in Synapse UI) |
| 0x1E | Speaker EQ Preset | Current EQ preset index |
| 0x20 | Connection Status | 0=disconnected, 1=connected |
| 0x21 | Battery Level | 0-100 (direct percentage) |
| 0x2A | Charging Status | 0=not charging, 1=charging |
| 0x2C | Auto Power Off | 0=disabled, 15/30/60=minutes |

### Write Registers (class 0x04)

All write commands use args format `[0x00, 0x01, value]`.

| Reg ID | Name | Values |
|--------|------|--------|
| 0x96 | Mic EQ Preset Index | 0=default, 1=mic boost, 2=broadcast, 3=conference, 0xFF=custom |
| 0x98 | Sidetone Enable | 0=off, 1=on |
| 0x99 | Sidetone Volume | 0x00-0x0F (0-100%) |
| 0x9E | Speaker EQ Activate | Applies the current EQ preset |
| 0xAC | Auto Power Off | 0x00=off, 0x0F=15min, 0x1E=30min, 0x3C=60min |
| 0xD6 | Mic Mode | 0=off, 1=low (noise cancellation), 2=high |

### Mic EQ Bands (class 0x0D)

| Reg ID | Name | Args |
|--------|------|------|
| 0x97 | Mic Custom EQ Bands | `[0x00, 0x0A, b0, b1, ..., b9]` — 10 bands |

Band values: 5 = 0dB (center), 0xF4 (-12 signed) = -12dB, 0x0C = +12dB.

Bands correspond to: 31Hz, 63Hz, 125Hz, 250Hz, 500Hz, 1kHz, 2kHz, 4kHz, 8kHz, 16kHz.

### Special Commands

| Class:Reg | Name | Notes |
|-----------|------|-------|
| 0x02:0xE1 | Remote Mode | 0=Local, 1=Remote. Sent before every query |
| 0x06:0x01 | Dongle Firmware | Args: `C2 03 F8 5F 04`. **Must be sent in Local mode** (setRemoteMode(0) first). Response uses non-standard sub-frame: `07 00 01 C2 04 VER[4]` |

## Host-Side DSP (THX DLL, NOT firmware)

These features are processed by the THX V3 APO DLL on Windows — they do not send HID commands to the dongle:

- Bass Boost
- Sound Normalization
- Voice Clarity
- THX Spatial Audio
- Haptic Intensity

## USB Descriptor Quirks

- Output terminal type is `0x0301` (Speaker) — should be `0x0302` (Headphones)
- S/PDIF (IEC958) output terminal is listed but non-functional
- Both require WirePlumber overrides to fix icon and hide bogus profiles

## Safety Warning

**NEVER probe class 0x04 registers with unknown values.** Class 0x04 commands are writes, and sending arg=0 to unknown registers can persistently disable firmware features (e.g. consumer control HID reports). Recovery requires force-reflashing the firmware via a patched updater.
