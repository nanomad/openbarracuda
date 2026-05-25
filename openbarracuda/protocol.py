"""Razer Barracuda dongle HID protocol.

Protocol decoded from Razer Synapse 4 middleware logs and JS bundles.
The dongle uses a "PA" (0x50 0x41) magic header protocol.

Synapse behavior (exact match):
- setRemoteMode(1) is sent BEFORE EVERY register query
- After writing, read up to MAX_RETRY_IN times with SLEEP_IN ms waits
- Response matching: scan for register ID in sub-frame markers
- If dongle returns a "busy" flag, wait 10ms and retry the write
- Timing: 5ms between out, 5ms between out→in, 5ms between reads

Command format: 02 80 LEN 00 00 50 41 SUBCMD 00 CLASS ID [ARGS...] (64 bytes)
Response sub-frames: ... 00 04 00 REG VER1 VER2 VALUE ...
"""

from __future__ import annotations

import os
import select
import subprocess
import tempfile
import time
import wave
from dataclasses import dataclass

PACKET_SIZE = 64
MAGIC = bytes([0x50, 0x41])  # "PA"
RESP_MAGIC = bytes([0x50, 0x49])  # "PI" — response magic
SUBCMD_READ = 0x08
SUBCMD_POLL = 0x0E
RESPONSE_MARKER_SHORT = bytes([0x00, 0x04, 0x00])  # single-byte value responses
# Multi-byte responses (e.g. serial number) use 00 LL 00 where LL = data length

# USB identifiers
USB_VID = 0x1532
USB_PIDS = [0x0584, 0x0550]

# Timing — matches Synapse AudioMxicMabelT1_ecr constructor
SLEEP_BETWEEN_OUT = 0.005  # 5ms between writes
SLEEP_BETWEEN_OUT_IN = 0.005  # 5ms after write before first read
SLEEP_BETWEEN_IN = 0.005  # 5ms between read attempts
SLEEP_BUSY_RETRY = 0.010  # 10ms when dongle reports busy
MAX_RETRY_IN = 10  # max read attempts per command
MAX_RETRY_OUT = 20  # max write retries

# Command IDs — Read registers (class 0x03)
CMD_REMOTE_MODE = 0xE1  # "Set Remote Mode" — must send before queries
CMD_SERIAL = 0x00  # "Get Serial Number"
CMD_EDITION = 0x01  # "Get Edition ID"
CMD_SPEAKER_EQ_BANDS = 0x15  # "Get Speaker EQ Bands" — multi-byte, 10 bands (5=0dB center). Always flat — firmware doesn't process speaker EQ (THX does)
CMD_MIC_EQ_BANDS = 0x17  # "Get Mic EQ Bands" — multi-byte, 10 bands (5=0dB center)
CMD_SIDETONE_VOL = 0x19  # "Get Sidetone Volume" — raw 0-15 (maps to 0-100%)
CMD_EQ_PRESET = 0x1E  # "Get Speaker Preset EQ Status"
CMD_CONNECTION = 0x20  # "Get wireless Connection Status"
CMD_BATTERY = 0x21  # "Get Battery Status" — 0-100%
CMD_CHARGING = 0x2A  # "Get charging status"
CMD_AUTO_POWEROFF = 0x2C  # "Get Auto power off Status" — 0=off, 15/30/60 mins

# Command IDs — Write registers (class 0x04)
CMD_SET_MIC_EQ_IDX = 0x96  # "Set Mic Preset EQ Index" — 0=default, 1=boost, 2=broadcast, 3=conference, 0xFF=custom
CMD_SET_SIDETONE = 0x98  # "Set Sidetone status" — 0=off, 1=on
CMD_SET_SIDETONE_VOL = 0x99  # "Set Sidetone Volume" — 0x00-0x0F (0-100%)
CMD_SET_EQ = 0x9E  # "Set Speaker Preset EQ Status"
CMD_SET_AUTOPOWEROFF = 0xAC  # "Set Auto power off Status" — 0=off, 0x0F=15, 0x1E=30, 0x3C=60 mins
CMD_SET_MIC_MODE = 0xD6  # "Set Mic Mode" — 0=off, 1=low, 2=high

# Command IDs — Mic EQ bands (class 0x0D)
CMD_SET_MIC_EQ_BAND = 0x97  # "Set Mic Customer EQ Band" — [0, 10, b0..b9] (5=0dB center)

# Register tuples (class, id) for convenience
REG_CONNECTION = (0x03, CMD_CONNECTION)
REG_BATTERY = (0x03, CMD_BATTERY)
REG_CHARGING = (0x03, CMD_CHARGING)
REG_EQ_PRESET = (0x03, CMD_EQ_PRESET)
REG_AUTO_POWEROFF = (0x03, CMD_AUTO_POWEROFF)
REG_SIDETONE_VOL = (0x03, CMD_SIDETONE_VOL)
REG_SERIAL = (0x03, CMD_SERIAL)
REG_EDITION = (0x03, CMD_EDITION)


@dataclass
class RegisterValue:
    reg_id: int
    version: int
    value: int


def build_read_cmd(class_id: int, reg_id: int) -> bytes:
    """Build a 64-byte register read command."""
    buf = bytearray(PACKET_SIZE)
    buf[0] = 0x02  # report ID
    buf[1] = 0x80
    buf[2] = 0x08  # length
    buf[5] = MAGIC[0]
    buf[6] = MAGIC[1]
    buf[7] = SUBCMD_READ
    buf[9] = class_id
    buf[10] = reg_id
    return bytes(buf)


def build_write_cmd(class_id: int, reg_id: int, *args: int) -> bytes:
    """Build a 64-byte register write command.

    Write commands use the same SUBCMD_READ (0x08) opcode as reads.
    The class_id determines read vs write (0x03=read, 0x04=write).
    Extra args are placed starting at byte[11].

    All write commands use args (0, 1, <value>) at bytes [11..13].

    From Synapse raw packets:
      SET EQ:         ... 04 9E 00 01 00   (args: 0, 1, 0)
      SET AutoOff 60: ... 04 AC 00 01 3C   (args: 0, 1, 60)
      SET AutoOff 15: ... 04 AC 00 01 0F   (args: 0, 1, 15)
      SET Sidetone:   ... 04 98 00 01 01   (args: 0, 1, 1=on)
      SET SidetoneVol:... 04 99 00 01 07   (args: 0, 1, 7)
    """
    buf = bytearray(PACKET_SIZE)
    buf[0] = 0x02
    buf[1] = 0x80
    buf[2] = 0x08 + len(args)  # length includes args
    buf[5] = MAGIC[0]
    buf[6] = MAGIC[1]
    buf[7] = SUBCMD_READ
    buf[9] = class_id
    buf[10] = reg_id
    for i, arg in enumerate(args):
        buf[11 + i] = arg
    return bytes(buf)


def build_remote_mode_cmd(enable: bool = True) -> bytes:
    """Build a 'Set Remote Mode' command. Must be sent before register queries."""
    buf = bytearray(PACKET_SIZE)
    buf[0] = 0x02
    buf[1] = 0x80
    buf[2] = 0x07
    buf[5] = MAGIC[0]
    buf[6] = MAGIC[1]
    buf[7] = SUBCMD_POLL
    buf[9] = 0x02
    buf[10] = CMD_REMOTE_MODE
    buf[11] = 0x01 if enable else 0x00
    return bytes(buf)


def build_firmware_cmd() -> bytes:
    """Build the dongle firmware version query (class 0x06, id 0x01)."""
    buf = bytearray(PACKET_SIZE)
    buf[0] = 0x02
    buf[1] = 0x80
    buf[2] = 0x0B  # length
    buf[5] = MAGIC[0]
    buf[6] = MAGIC[1]
    buf[7] = SUBCMD_READ
    buf[9] = 0x06
    buf[10] = 0x01
    buf[11] = 0xC2
    buf[12] = 0x03
    buf[13] = 0xF8
    buf[14] = 0x5F
    buf[15] = 0x04
    return bytes(buf)


def _find_subframes(data: bytes) -> list[tuple[int, int, int, int]]:
    """Find all sub-frames in a response packet.

    Sub-frames have the format: 00 LL 00 REG VER1 VER2 [DATA...]
    where LL is the data length (04 for single-byte, 12+ for multi-byte).

    Returns list of (reg_id, version, value, frame_end_offset).
    For single-byte responses, value is the byte. For multi-byte, value is
    the first data byte (use parse_response_multi for full data).
    """
    frames = []
    i = 0
    while i < len(data) - 6:
        # Match 00 LL 00 where LL >= 04 (minimum: reg + ver1 + ver2 + 1 byte data)
        if data[i] == 0x00 and data[i + 1] >= 0x04 and data[i + 2] == 0x00:
            data_len = data[i + 1]
            reg_id = data[i + 3]
            ver1 = data[i + 4]
            ver2 = data[i + 5]
            value = data[i + 6] if i + 6 < len(data) else 0
            version = (ver1 << 8) | ver2
            frame_end = i + 3 + data_len
            frames.append((reg_id, version, value, frame_end))
            i = frame_end
        else:
            i += 1
    return frames


def parse_response(data: bytes) -> list[RegisterValue]:
    """Parse response sub-frames, returning live register values only.

    Scans for 00 LL 00 REG VER1 VER2 DATA markers.
    Only ver=1.x (live data) is returned; ver=2.x (static tail) is skipped.
    """
    results: dict[int, RegisterValue] = {}
    for reg_id, version, value, _ in _find_subframes(data):
        ver1 = version >> 8
        if ver1 < 2 and reg_id not in results:
            results[reg_id] = RegisterValue(reg_id, version, value)
    return list(results.values())


def parse_response_multi(data: bytes, target_reg: int) -> bytes | None:
    """Parse a multi-byte response for a specific register.

    Returns the full data payload (after reg+version) or None if not found.
    Used for serial number and other multi-byte responses.
    """
    i = 0
    while i < len(data) - 6:
        if data[i] == 0x00 and data[i + 1] >= 0x04 and data[i + 2] == 0x00:
            data_len = data[i + 1]
            reg_id = data[i + 3]
            ver1 = data[i + 4]
            if reg_id == target_reg and ver1 < 2:
                # Data starts after reg + ver1 + ver2 (3 bytes into the data area)
                payload_start = i + 6  # skip 00 LL 00 REG VER1 VER2
                payload_end = i + 3 + data_len
                if payload_end <= len(data):
                    return bytes(data[payload_start:payload_end])
            i = i + 3 + data_len
        else:
            i += 1
    return None


def _parse_firmware_response(data: bytes) -> str | None:
    """Parse dongle firmware version from a firmware query response.

    Scans for the pattern: 07 00 01 C2 04 VER[0] VER[1] VER[2] VER[3]
    where 07 is the data length, 01 is the reg, C2 04 are fixed bytes.
    """
    for i in range(len(data) - 8):
        if (data[i] == 0x07
                and data[i + 1] == 0x00
                and data[i + 2] == 0x01
                and data[i + 3] == 0xC2
                and data[i + 4] == 0x04):
            v = data[i + 5 : i + 9]
            return f"{v[0]}.{v[1]}.{v[2]}.{v[3]}"
    return None


def _response_has_register(data: bytes, reg_id: int) -> bool:
    """Check if a response contains a sub-frame for the given register."""
    for frame_reg, version, _, _ in _find_subframes(data):
        if frame_reg == reg_id and (version >> 8) < 2:
            return True
    return False


def _response_is_fresh(data: bytes, subcmd: int) -> bool:
    """Check if a response is a fresh reply (not stale buffered data).

    Fresh responses have "PI" magic at byte[2:4] and echo our subcmd at byte[4].
    """
    if len(data) < 5:
        return False
    return data[2:4] == RESP_MAGIC and data[4] == subcmd


SINK_NAME = "alsa_output.usb-1532_Razer_Barracuda_2.4"

# Pre-generate a tiny silence WAV in a temp file
_silence_path: str | None = None


def _get_silence_path() -> str:
    global _silence_path
    if _silence_path is None or not os.path.exists(_silence_path):
        fd, path = tempfile.mkstemp(suffix=".wav")
        os.close(fd)
        with wave.open(path, "w") as f:
            f.setnchannels(2)
            f.setsampwidth(2)
            f.setframerate(48000)
            f.writeframes(b"\x00" * 4800 * 4)  # 50ms of silence
        _silence_path = path
    return _silence_path


def wake_dongle() -> bool:
    """Wake the dongle by sending a brief silent audio burst to its sink."""
    try:
        silence = _get_silence_path()
        proc = subprocess.run(
            ["pw-play", "--target", SINK_NAME, silence],
            capture_output=True,
            timeout=3,
        )
        return proc.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False


def find_hidraw_device() -> str | None:
    """Find the hidraw device path for the Razer Barracuda dongle."""
    for entry in os.listdir("/sys/class/hidraw/"):
        uevent_path = f"/sys/class/hidraw/{entry}/device/uevent"
        try:
            with open(uevent_path) as f:
                content = f.read()
            # HID_ID format: 0003:00001532:00000584
            vid_str = f"{USB_VID:08X}".upper()
            if vid_str in content.upper():
                for pid in USB_PIDS:
                    pid_str = f"{pid:08X}".upper()
                    if pid_str in content.upper():
                        return f"/dev/{entry}"
        except OSError:
            continue
    return None


class HidDevice:
    """Low-level HID device wrapper using hidraw.

    Matches Synapse AudioMxicMabelT1_ecr timing and retry behavior.
    """

    def __init__(self, path: str | None = None):
        self.path = path
        self.fd: int | None = None

    def open(self) -> None:
        if self.path is None:
            self.path = find_hidraw_device()
        if self.path is None:
            raise FileNotFoundError("Razer Barracuda dongle not found")
        self.fd = os.open(self.path, os.O_RDWR)
        self._drain()
        self._set_remote_mode(True)

    def close(self) -> None:
        if self.fd is not None:
            try:
                self._set_remote_mode(False)
            except OSError:
                pass
            os.close(self.fd)
            self.fd = None

    @property
    def is_open(self) -> bool:
        return self.fd is not None

    def _set_remote_mode(self, enable: bool) -> bytes | None:
        """Send 'Set Remote Mode' and return the response."""
        cmd = build_remote_mode_cmd(enable)
        if not self._write_with_retry(cmd):
            return None
        time.sleep(SLEEP_BETWEEN_OUT_IN)
        return self._read_once()

    def _drain(self) -> None:
        """Drain any pending reads from the dongle."""
        while self.fd is not None:
            r, _, _ = select.select([self.fd], [], [], 0.001)
            if r:
                os.read(self.fd, 256)
            else:
                break

    def _check_busy(self) -> bool:
        """Check if the dongle has pending data indicating it's busy.

        Returns True if busy (caller should wait SLEEP_BUSY_RETRY before retrying).
        """
        if self.fd is None:
            return False
        r, _, _ = select.select([self.fd], [], [], 0.001)
        if r:
            data = os.read(self.fd, 256)
            # Synapse checks for "input report flag: 70" (0x46)
            # This appears when the dongle is still processing
            if len(data) > 1 and data[1] == 0x0D:
                return True
        return False

    def _write_with_retry(self, data: bytes) -> bool:
        """Write a command, retrying up to MAX_RETRY_OUT times on busy."""
        if self.fd is None:
            return False
        for attempt in range(MAX_RETRY_OUT):
            if self._check_busy():
                time.sleep(SLEEP_BUSY_RETRY)
                continue
            try:
                os.write(self.fd, data)
                return True
            except OSError:
                if attempt < MAX_RETRY_OUT - 1:
                    time.sleep(SLEEP_BETWEEN_OUT)
                    continue
                return False
        return False

    def write(self, data: bytes) -> bool:
        return self._write_with_retry(data)

    def _read_once(self, timeout: float = 0.050) -> bytes | None:
        """Non-blocking read with a short timeout."""
        if self.fd is None:
            return None
        r, _, _ = select.select([self.fd], [], [], timeout)
        if r:
            try:
                return os.read(self.fd, 256)
            except OSError:
                return None
        return None

    def read(self, timeout: float = 5.0) -> bytes | None:
        """Read a response, retrying up to MAX_RETRY_IN times.

        Uses short non-blocking reads matching Synapse's fast polling.
        Falls back to longer timeout if no data arrives quickly.
        """
        if self.fd is None:
            return None
        # Fast path: try MAX_RETRY_IN quick reads (Synapse style)
        for _ in range(MAX_RETRY_IN):
            resp = self._read_once(timeout=SLEEP_BETWEEN_IN)
            if resp is not None:
                return resp
        # Slow fallback: block for remaining timeout
        remaining = timeout - (MAX_RETRY_IN * SLEEP_BETWEEN_IN)
        if remaining > 0:
            return self._read_once(timeout=remaining)
        return None

    def read_for_register(self, reg_id: int, subcmd: int = SUBCMD_READ) -> bytes | None:
        """Read responses until we find one containing our target register.

        Matches Synapse getElectronTransferInResult: reads up to MAX_RETRY_IN
        times, checking each response for the target register in sub-frames.
        Skips stale responses from previous commands.
        """
        if self.fd is None:
            return None
        for _ in range(MAX_RETRY_IN):
            resp = self._read_once(timeout=SLEEP_BETWEEN_IN)
            if resp is None:
                continue
            # Check if this response is fresh and contains our register
            if _response_is_fresh(resp, subcmd) and _response_has_register(resp, reg_id):
                return resp
            # Even stale frames might have our data (dongle batches responses)
            if _response_has_register(resp, reg_id):
                return resp
            time.sleep(SLEEP_BETWEEN_IN)
        # Last resort: one longer blocking read
        resp = self._read_once(timeout=0.100)
        if resp is not None and _response_has_register(resp, reg_id):
            return resp
        return None

    def get_connection_status(self) -> bool | None:
        """Query wireless connection status. Returns True/False or None on error."""
        values = self._query(0x03, CMD_CONNECTION)
        for rv in values:
            if rv.reg_id == CMD_CONNECTION:
                return rv.value == 1
        return None

    def get_battery(self) -> int | None:
        """Query battery level. Returns 0-100 or None on error."""
        values = self._query(0x03, CMD_BATTERY)
        for rv in values:
            if rv.reg_id == CMD_BATTERY:
                return rv.value
        return None

    def get_charging(self) -> bool | None:
        """Query charging status. Returns True/False or None on error."""
        values = self._query(0x03, CMD_CHARGING)
        for rv in values:
            if rv.reg_id == CMD_CHARGING:
                return rv.value == 1
        return None

    def get_serial(self) -> str | None:
        """Query serial number. Returns ASCII string or None."""
        resp = self._query_raw(0x03, CMD_SERIAL)
        if resp is None:
            return None
        payload = parse_response_multi(resp, CMD_SERIAL)
        if payload:
            return payload.decode("ascii", errors="replace")
        return None

    def get_firmware(self) -> str | None:
        """Query dongle firmware version. Returns version string or None.

        Synapse sends setRemoteMode(0) before this command — the firmware
        query runs in Local mode, not Remote mode.
        Response contains: ... 07 00 01 C2 04 VER[0] VER[1] VER[2] VER[3] ...
        The sub-frame marker differs from standard registers (no leading 00).
        """
        # Switch to Local mode first (Synapse behavior)
        self._set_remote_mode(False)
        time.sleep(SLEEP_BETWEEN_OUT)

        cmd = build_firmware_cmd()
        if not self._write_with_retry(cmd):
            return None
        time.sleep(SLEEP_BETWEEN_OUT_IN)

        # Read responses — firmware doesn't use standard sub-frame format,
        # so just grab the first response
        for _ in range(MAX_RETRY_IN):
            resp = self._read_once(timeout=SLEEP_BETWEEN_IN)
            if resp is not None and len(resp) > 18:
                # Look for the firmware signature: XX 07 00 01 C2 04 VER[4]
                fw = _parse_firmware_response(resp)
                if fw is not None:
                    return fw
            time.sleep(SLEEP_BETWEEN_IN)
        return None
        return None

    def query_register(self, class_id: int, reg_id: int) -> list[RegisterValue]:
        """Send a register read command and parse the response."""
        return self._query(class_id, reg_id)

    def _query_raw(self, class_id: int, reg_id: int) -> bytes | None:
        """Send a register read and return the raw matched response."""
        self._set_remote_mode(True)
        time.sleep(SLEEP_BETWEEN_OUT)

        cmd = build_read_cmd(class_id, reg_id)
        if not self._write_with_retry(cmd):
            return None
        time.sleep(SLEEP_BETWEEN_OUT_IN)

        resp = self.read_for_register(reg_id, SUBCMD_READ)
        if resp is not None:
            return resp

        # Dongle might be asleep — wake and retry
        wake_dongle()
        time.sleep(0.050)
        self._set_remote_mode(True)
        time.sleep(SLEEP_BETWEEN_OUT)

        cmd = build_read_cmd(class_id, reg_id)
        if not self._write_with_retry(cmd):
            return None
        time.sleep(SLEEP_BETWEEN_OUT_IN)
        return self.read_for_register(reg_id, SUBCMD_READ)

    def _query_raw_cmd(self, cmd: bytes, reg_id: int) -> bytes | None:
        """Send an arbitrary command and return the raw matched response."""
        self._set_remote_mode(True)
        time.sleep(SLEEP_BETWEEN_OUT)

        if not self._write_with_retry(cmd):
            return None
        time.sleep(SLEEP_BETWEEN_OUT_IN)
        return self.read_for_register(reg_id, SUBCMD_READ)

    def _query(self, class_id: int, reg_id: int) -> list[RegisterValue]:
        """Send a single register read matching Synapse's exact sequence:

        1. setRemoteMode(1)
        2. Send register read command
        3. Read responses, matching by register ID
        4. Parse sub-frames

        If the dongle doesn't respond, tries waking it with a silent audio
        burst and retries once.
        """
        resp = self._query_raw(class_id, reg_id)
        if resp is None:
            return []
        return parse_response(resp)

    def send_keepalive(self) -> bool:
        """Send remote mode enable as a keepalive. Call periodically."""
        resp = self._set_remote_mode(True)
        return resp is not None

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, *args):
        self.close()
