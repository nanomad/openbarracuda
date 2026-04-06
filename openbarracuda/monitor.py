"""Razer Barracuda dongle HID monitor TUI."""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime

from textual import work
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.validation import Integer
from textual.widgets import (
    Button,
    DataTable,
    Footer,
    Header,
    Input,
    Label,
    RichLog,
    Select,
    Static,
    Switch,
    TabbedContent,
    TabPane,
)

from .protocol import (
    HidDevice,
    RegisterValue,
    SLEEP_BETWEEN_OUT,
    build_write_cmd,
    CMD_BATTERY,
    CMD_CHARGING,
    CMD_CONNECTION,
    CMD_EQ_PRESET,
    CMD_AUTO_POWEROFF,
    CMD_SERIAL,
    CMD_EDITION,
    CMD_SIDETONE_VOL,
    CMD_SET_AUTOPOWEROFF,
    CMD_SET_SIDETONE,
    CMD_SET_SIDETONE_VOL,
    CMD_SET_MIC_EQ_IDX,
    CMD_MIC_EQ_BANDS,
    CMD_SET_MIC_EQ_BAND,
    find_hidraw_device,
    parse_response_multi,
)


# ── Config ────────────────────────────────────────────────────────────

POLL_INTERVAL = 5.0  # seconds between poll cycles


@dataclass
class Register:
    class_id: int
    reg_id: int
    name: str
    fmt: str = "raw"  # "pct", "bool", "raw", "hex", "conn", "mins", "sidetone", "micmode", "miceq"


def _fmt_mins(value: int) -> str:
    return f"{value} min" if value else "Off"


def _fmt_sidetone(value: int) -> str:
    """Raw 0-15 maps to 0-100%."""
    pct = round(value * 100 / 15) if value <= 15 else value
    return f"{pct}% (raw {value})"


def _fmt_micmode(value: int) -> str:
    return {0: "Mic Off", 1: "Mic On + NC", 2: "Mic On"}.get(value, f"0x{value:02X}")


def _fmt_miceq(value: int) -> str:
    return {0: "Default", 1: "Mic Boost", 2: "Broadcast", 3: "Conference", 0xFF: "Custom"}.get(value, f"0x{value:02X}")


def _fmt_mic_eq_bands(bands: list[int]) -> str:
    """Format 10 mic EQ band values as dB offsets."""
    return " ".join(f"{b - 5:+d}" for b in bands)


KNOWN_REGISTERS: list[Register] = [
    # Core status (polled every cycle)
    Register(0x03, CMD_CONNECTION, "Connection", "conn"),
    Register(0x03, CMD_BATTERY, "Battery", "pct"),
    Register(0x03, CMD_CHARGING, "Charging", "bool"),
    # Device info
    Register(0x03, CMD_SERIAL, "Serial Number", "serial"),
    Register(0x03, CMD_EDITION, "Edition ID", "hex"),
    # Audio settings (class 0x03 = read)
    Register(0x03, CMD_EQ_PRESET, "EQ Active", "raw"),  # always 10 — firmware flag, not a preset index
    Register(0x03, CMD_AUTO_POWEROFF, "Auto Power Off", "mins"),
    Register(0x03, CMD_SIDETONE_VOL, "Sidetone Volume", "sidetone"),
    Register(0x03, CMD_MIC_EQ_BANDS, "Mic EQ Bands", "raw"),  # multi-byte, displayed separately
    # Audio settings (class 0x04 = write-only, shown for completeness)
    # Dongle firmware (class 0x06, special query)
    Register(0x06, 0x01, "Dongle Firmware", "firmware"),
    # Audio settings (class 0x04 = write-only, shown for completeness)
    Register(0x04, CMD_SET_SIDETONE, "Sidetone Enable", "bool"),
    Register(0x04, CMD_SET_SIDETONE_VOL, "Sidetone Vol (set)", "sidetone"),
    Register(0x04, CMD_SET_MIC_EQ_IDX, "Mic EQ Preset", "miceq"),
    Register(0x04, CMD_SET_AUTOPOWEROFF, "Auto Power Off (set)", "mins"),
]

# Extra registers for probe mode
# WARNING: NEVER probe class 0x04 — those are WRITE registers and sending
# them with arg=0 can brick firmware features (we bricked consumer control
# reporting this way and had to force-reflash to fix it).
PROBE_REGISTERS: list[tuple[int, int]] = [
    (0x03, i) for i in range(0x40)
    if not any(r.reg_id == i and r.class_id == 0x03 for r in KNOWN_REGISTERS)
]


def format_value(reg: Register | None, value: int) -> str:
    if reg is None:
        return f"0x{value:02X} ({value})"
    match reg.fmt:
        case "pct":
            return f"{value}%"
        case "bool":
            return "Yes" if value else "No"
        case "conn":
            return "Connected" if value else "Disconnected"
        case "hex":
            return f"0x{value:02X}"
        case "mins":
            return _fmt_mins(value)
        case "sidetone":
            return _fmt_sidetone(value)
        case "micmode":
            return _fmt_micmode(value)
        case "miceq":
            return _fmt_miceq(value)
        case _:
            return str(value)


# ── Register state ────────────────────────────────────────────────────

@dataclass
class RegState:
    reg_id: int
    value: int = 0
    version: int = 0
    last_seen: float = 0.0
    seen_count: int = 0


# ── Textual messages ──────────────────────────────────────────────────

class RegisterUpdate(Message):
    def __init__(self, reg: Register, values: list[RegisterValue], raw_rx: bytes):
        super().__init__()
        self.reg = reg
        self.values = values
        self.raw_rx = raw_rx


class ProbeResult(Message):
    def __init__(self, class_id: int, reg_id: int, value: int, raw_rx: bytes):
        super().__init__()
        self.class_id = class_id
        self.reg_id = reg_id
        self.value = value
        self.raw_rx = raw_rx


# ── Settings options ──────────────────────────────────────────────────

MIC_EQ_OPTIONS: list[tuple[str, int]] = [
    ("Default", 0),
    ("Voice Boost", 1),
    ("Broadcast", 2),
    ("Conference", 3),
]

MIC_EQ_BAND_LABELS: list[str] = [
    "31Hz", "63Hz", "125Hz", "250Hz", "500Hz",
    "1kHz", "2kHz", "4kHz", "8kHz", "16kHz",
]

SIDETONE_VOL_OPTIONS: list[tuple[str, int]] = [
    (f"{round(i / 15 * 100)}%", i) for i in range(16)
]


# ── TUI App ──────────────────────────────────────────────────────────

class BarracudaMonitor(App):
    TITLE = "Razer Barracuda Monitor"
    BINDINGS = [
        ("q", "quit", "Quit"),
        ("p", "toggle_probe", "Probe Mode"),
        ("r", "force_read", "Force Read"),
        ("s", "fast_scan", "Fast Scan"),
        ("d", "toggle_hex", "Toggle Hex"),
    ]
    CSS = """
    #status-bar {
        height: 3;
        background: $surface;
        padding: 0 1;
    }
    #status-bar Static {
        width: 1fr;
    }
    #conn-status { color: $error; }
    #conn-status.connected { color: $success; }
    #batt-status { color: $warning; }
    #charge-status { color: $accent; }
    #registers {
        height: 1fr;
        max-height: 60%;
    }
    #probe-results {
        height: auto;
        max-height: 25%;
        display: none;
    }
    #probe-results.visible {
        display: block;
    }
    #hex-log {
        height: 1fr;
        min-height: 5;
    }
    #hex-log.hidden {
        display: none;
    }
    #settings-panel {
        padding: 1 2;
    }
    .setting-row {
        height: 3;
        margin-bottom: 1;
    }
    .setting-row Label {
        width: 25;
        padding: 1 1 0 0;
    }
    .setting-row Select {
        width: 35;
    }
    .setting-row Input {
        width: 35;
    }
    .setting-row Switch {
        margin-top: 1;
    }
    .eq-section-label {
        margin-top: 1;
        text-style: bold;
        height: 2;
        padding: 0 0 0 1;
    }
    #eq-labels {
        height: 2;
    }
    #eq-labels Label {
        width: 8;
        text-align: center;
    }
    #eq-inputs {
        height: 3;
    }
    #eq-inputs Input {
        width: 8;
    }
    #eq-db {
        height: 2;
    }
    #eq-db Static {
        width: 8;
        text-align: center;
    }
    #settings-status {
        margin-top: 1;
        height: 3;
        color: $text-muted;
    }
    """

    DISCONNECT_THRESHOLD = 5  # consecutive failures before marking disconnected

    def __init__(self):
        super().__init__()
        self.hid = HidDevice()
        self.reg_states: dict[int, RegState] = {}
        self.probe_enabled = False
        self.hex_visible = True
        self.probe_idx = 0
        self._poll_cycle = 0
        self._force_read = False
        self._consecutive_failures = 0
        self._reg_name_map: dict[tuple[int, int], Register] = {
            (r.class_id, r.reg_id): r for r in KNOWN_REGISTERS
        }
        self._logfile = open("barracuda.log", "a")
        # Track device-side values so we only write on actual user changes.
        # None means "not yet loaded" — all changes are suppressed until load.
        self._device_values: dict[str, int | bool | None] = {
            "autopoweroff_on": None,
            "autopoweroff": None,
            "sidetone": None,
            "sidetone_vol": None,
            "mic_eq": None,
        }
        self._mic_eq_bands: list[int] | None = None  # raw wire values (5=0dB)

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="status-bar"):
            yield Static("DISCONNECTED", id="conn-status")
            yield Static("Battery: --", id="batt-status")
            yield Static("Charging: --", id="charge-status")
            yield Static("Probe: OFF", id="probe-status")
        with TabbedContent("Monitor", "Settings"):
            with TabPane("Monitor", id="monitor-tab"):
                yield DataTable(id="registers")
                yield DataTable(id="probe-results")
                yield RichLog(id="hex-log", highlight=True, markup=True, max_lines=200)
            with TabPane("Settings", id="settings-tab"):
                with Vertical(id="settings-panel"):
                    with Horizontal(classes="setting-row"):
                        yield Label("Auto Power Off")
                        yield Switch(id="sw-autopoweroff", disabled=True)
                    with Horizontal(classes="setting-row"):
                        yield Label("  Timeout (minutes)")
                        yield Input(
                            placeholder="15-60",
                            id="inp-autopoweroff",
                            validators=[Integer(minimum=15, maximum=60)],
                            disabled=True,
                        )
                    with Horizontal(classes="setting-row"):
                        yield Label("Sidetone")
                        yield Switch(id="sw-sidetone", disabled=True)
                    with Horizontal(classes="setting-row"):
                        yield Label("Sidetone Volume")
                        yield Select(SIDETONE_VOL_OPTIONS, id="sel-sidetone-vol", allow_blank=False, disabled=True)
                    with Horizontal(classes="setting-row"):
                        yield Label("Mic EQ Preset")
                        yield Select(MIC_EQ_OPTIONS, id="sel-mic-eq", allow_blank=False, disabled=True)
                    yield Static("Mic EQ Bands (-12 to +7 dB, 0=flat)", classes="eq-section-label")
                    with Horizontal(id="eq-labels"):
                        for freq in MIC_EQ_BAND_LABELS:
                            yield Label(freq)
                    with Horizontal(id="eq-inputs"):
                        for i in range(10):
                            yield Input(
                                placeholder="0",
                                id=f"inp-mic-eq-{i}",
                                validators=[Integer(minimum=-12, maximum=7)],
                                disabled=True,
                            )
                    with Horizontal(id="eq-db"):
                        for i in range(10):
                            yield Static("", id=f"db-mic-eq-{i}")
                    yield Button("Apply Mic EQ", id="btn-apply-mic-eq", disabled=True)
                    yield Static("", id="settings-status")
        yield Footer()

    def on_mount(self) -> None:
        reg_table = self.query_one("#registers", DataTable)
        self._col_keys = reg_table.add_columns("Class", "ID", "Name", "Value", "Ver", "Age", "Count")
        self._row_keys: dict[str, object] = {}
        for reg in KNOWN_REGISTERS:
            rk = f"{reg.class_id:02x}:{reg.reg_id:02x}"
            # Wide placeholder for multi-byte registers so column sizes correctly
            if reg.reg_id == CMD_MIC_EQ_BANDS:
                placeholder = " --  --  --  --  --  --  --  --  --  -- "
            elif reg.reg_id == CMD_SERIAL:
                placeholder = "---------------"
            else:
                placeholder = "--"
            row_key = reg_table.add_row(
                f"0x{reg.class_id:02X}",
                f"0x{reg.reg_id:02X}",
                reg.name,
                placeholder,
                "--",
                "--",
                "0",
            )
            self._row_keys[rk] = row_key

        probe_table = self.query_one("#probe-results", DataTable)
        probe_table.add_columns("Class", "ID", "Value", "Raw")

        self._log("[bold]Starting monitor...[/bold]")
        self.run_poller()
        self.set_interval(1.0, self._update_ages)

    def _log(self, msg: str) -> None:
        log = self.query_one("#hex-log", RichLog)
        ts = datetime.now().strftime("%H:%M:%S")
        log.write(f"[dim]{ts}[/dim] {msg}")
        self._logfile.write(f"{ts} {msg}\n")
        self._logfile.flush()

    @work(thread=True)
    def run_poller(self) -> None:
        try:
            path = find_hidraw_device()
            if path is None:
                self._log("[red]Device not found[/red]")
                return
            self.hid.path = path
            self.hid.open()
            self._log(f"Opened {path}")
        except (FileNotFoundError, PermissionError) as e:
            self._log(f"[red]{e}[/red]")
            return

        self._load_settings()

        try:
            self._poll_loop()
        finally:
            self.hid.close()

    def _poll_loop(self) -> None:
        while not self.app._exit:  # noqa: SLF001
            self._poll_cycle += 1

            # Check if device is still there
            if not self.hid.is_open:
                self._try_reconnect()
                for _ in range(int(POLL_INTERVAL * 10)):
                    if self.app._exit:  # noqa: SLF001
                        return
                    time.sleep(0.1)
                continue

            try:
                if self._force_read:
                    self._force_read = False
                    self._read_all()
                elif self.probe_enabled and self._poll_cycle % 3 == 0:
                    self._probe_next()
                else:
                    self._read_core_registers()
            except OSError:
                self._log("[red]Device disconnected[/red]")
                self.hid.close()
                status = self.query_one("#conn-status", Static)
                status.update("DONGLE UNPLUGGED")
                status.remove_class("connected")

            for _ in range(int(POLL_INTERVAL * 10)):
                if self.app._exit:  # noqa: SLF001
                    return
                time.sleep(0.1)

    def _try_reconnect(self) -> None:
        path = find_hidraw_device()
        if path:
            try:
                self.hid.path = path
                self.hid.open()
                self._log(f"[green]Reconnected to {path}[/green]")
                self._load_settings()
            except (FileNotFoundError, PermissionError):
                pass

    def _read_core_registers(self) -> None:
        """Poll core registers with priorities:

        - Connection: every cycle (5s)
        - Battery/Charging: every 3rd cycle (~15s), matching Synapse timing
        """
        first_poll = self._poll_cycle == 1

        # Always check connection
        conn_reg = KNOWN_REGISTERS[0]  # Connection
        if self._read_register(conn_reg):
            self._consecutive_failures = 0
        else:
            self._consecutive_failures += 1
            if self._consecutive_failures >= self.DISCONNECT_THRESHOLD:
                status = self.query_one("#conn-status", Static)
                status.update("DISCONNECTED")
                status.remove_class("connected")
                self.query_one("#batt-status", Static).update("Battery: --")
                self.query_one("#charge-status", Static).update("Charging: --")
                self._log("[dim]No response — headphones off[/dim]")
            else:
                self._log(f"[dim]No response ({self._consecutive_failures}/{self.DISCONNECT_THRESHOLD})[/dim]")
            return

        # Battery/Charging every 3rd cycle, or on first poll
        if first_poll or self._poll_cycle % 3 == 0:
            self._read_register(KNOWN_REGISTERS[1])  # Battery
            self._read_register(KNOWN_REGISTERS[2])  # Charging

        # Settings registers every 6th cycle (~30s), or on first poll
        if first_poll or self._poll_cycle % 6 == 0:
            self._read_register(KNOWN_REGISTERS[5])  # EQ Active
            self._read_register(KNOWN_REGISTERS[6])  # Auto Power Off
            self._read_register(KNOWN_REGISTERS[7])  # Sidetone Volume
            self._read_mic_eq_bands()

    def _read_all(self) -> None:
        """Read all known registers."""
        for reg in KNOWN_REGISTERS:
            if self.app._exit:  # noqa: SLF001
                return
            self._read_register(reg)

    def _read_register(self, reg: Register) -> bool:
        """Read a register using Synapse's exact sequence."""
        if reg.reg_id == CMD_MIC_EQ_BANDS:
            self._read_mic_eq_bands()
            return True
        if reg.reg_id == CMD_SERIAL:
            self._read_multi_byte(reg, decode_ascii=True)
            return True
        if reg.fmt == "firmware":
            self._read_firmware(reg)
            return True
        values = self.hid.query_register(reg.class_id, reg.reg_id)
        if values:
            self.post_message(RegisterUpdate(reg, values, b""))
            return True
        return False

    def _read_multi_byte(self, reg: Register, decode_ascii: bool = False) -> None:
        """Read a multi-byte register and update the monitor table."""
        raw = self.hid._query_raw(reg.class_id, reg.reg_id)  # noqa: SLF001
        if raw:
            multi = parse_response_multi(raw, reg.reg_id)
            if multi:
                if decode_ascii:
                    value = bytes(multi).decode("ascii", errors="replace").rstrip("\x00")
                else:
                    value = " ".join(f"0x{b:02X}" for b in multi)
                rk = f"{reg.class_id:02x}:{reg.reg_id:02x}"
                if rk in self._row_keys:
                    table = self.query_one("#registers", DataTable)
                    table.update_cell(self._row_keys[rk], self._col_keys[3], value)
                    table.update_cell(self._row_keys[rk], self._col_keys[5], "now")
                if self.hex_visible:
                    self._log(f"[green]Q:{reg.name}[/green] → {value}")

    def _read_firmware(self, reg: Register) -> None:
        """Read dongle firmware version using the special query."""
        fw = self.hid.get_firmware()
        if fw:
            rk = f"{reg.class_id:02x}:{reg.reg_id:02x}"
            if rk in self._row_keys:
                table = self.query_one("#registers", DataTable)
                table.update_cell(self._row_keys[rk], self._col_keys[3], fw)
                table.update_cell(self._row_keys[rk], self._col_keys[5], "now")
            if self.hex_visible:
                self._log(f"[green]Q:Dongle Firmware[/green] → {fw}")

    def _read_mic_eq_bands(self) -> None:
        """Read mic EQ bands (multi-byte) and update the monitor table."""
        raw = self.hid._query_raw(0x03, CMD_MIC_EQ_BANDS)  # noqa: SLF001
        if raw:
            multi = parse_response_multi(raw, CMD_MIC_EQ_BANDS)
            if multi and len(multi) == 10:
                bands = list(multi)
                rk = f"03:{CMD_MIC_EQ_BANDS:02x}"
                if rk in self._row_keys:
                    table = self.query_one("#registers", DataTable)
                    table.update_cell(self._row_keys[rk], self._col_keys[3], _fmt_mic_eq_bands(bands))
                    table.update_cell(self._row_keys[rk], self._col_keys[5], "now")
                if self.hex_visible:
                    self._log(f"[green]Q:Mic EQ Bands[/green] → {_fmt_mic_eq_bands(bands)}")

    def _probe_next(self) -> None:
        if self.probe_idx >= len(PROBE_REGISTERS):
            self.probe_idx = 0
        class_id, reg_id = PROBE_REGISTERS[self.probe_idx]
        self.probe_idx += 1
        values = self.hid.query_register(class_id, reg_id)
        for rv in values:
            if rv.reg_id == reg_id and (class_id, reg_id) not in self._reg_name_map:
                self.post_message(ProbeResult(class_id, reg_id, rv.value, b""))

    # ── Message handlers ──────────────────────────────────────────────

    def on_register_update(self, event: RegisterUpdate) -> None:
        now = time.monotonic()
        table = self.query_one("#registers", DataTable)

        if not event.values:
            if self.hex_visible:
                self._log(f"[yellow]{event.reg.name}[/yellow]: no data in response")
            return

        log_parts = []
        for rv in event.values:
            if rv.reg_id not in self.reg_states:
                self.reg_states[rv.reg_id] = RegState(rv.reg_id)
            state = self.reg_states[rv.reg_id]
            state.value = rv.value
            state.version = rv.version
            state.last_seen = now
            state.seen_count += 1

            # Match by (class, reg) — prefer the queried class, fallback to any
            reg = self._reg_name_map.get((event.reg.class_id, rv.reg_id))
            if reg is None:
                for known in KNOWN_REGISTERS:
                    if known.reg_id == rv.reg_id:
                        reg = known
                        break
            rk = f"{reg.class_id:02x}:{reg.reg_id:02x}" if reg else None

            if rk is not None and rk in self._row_keys:
                row_key = self._row_keys[rk]
                table.update_cell(row_key, self._col_keys[3], format_value(reg, rv.value))
                table.update_cell(row_key, self._col_keys[4], f"{rv.version >> 8}.{rv.version & 0xFF}")
                table.update_cell(row_key, self._col_keys[5], "now")
                table.update_cell(row_key, self._col_keys[6], str(state.seen_count))

            # Update status bar
            if rv.reg_id == CMD_CONNECTION:
                status_w = self.query_one("#conn-status", Static)
                if rv.value:
                    status_w.update("CONNECTED")
                    status_w.add_class("connected")
                else:
                    status_w.update("DISCONNECTED")
                    status_w.remove_class("connected")
            elif rv.reg_id == CMD_BATTERY:
                self.query_one("#batt-status", Static).update(f"Battery: {rv.value}%")
            elif rv.reg_id == CMD_CHARGING:
                self.query_one("#charge-status", Static).update(
                    f"Charging: {'Yes' if rv.value else 'No'}"
                )

            name = reg.name if reg else f"0x{rv.reg_id:02X}"
            log_parts.append(f"{name}={format_value(reg, rv.value)}")

        if self.hex_visible:
            asked = event.reg.name
            self._log(f"[green]Q:{asked}[/green] → {', '.join(log_parts)}")

    def on_probe_result(self, event: ProbeResult) -> None:
        table = self.query_one("#probe-results", DataTable)
        table.add_row(
            f"0x{event.class_id:02X}",
            f"0x{event.reg_id:02X}",
            f"{event.value} (0x{event.value:02X})",
            event.raw_rx[:20].hex(" "),
        )
        self._log(
            f"[bold yellow]PROBE[/bold yellow] 0x{event.class_id:02X}:0x{event.reg_id:02X} = {event.value}"
        )

    def _update_ages(self) -> None:
        now = time.monotonic()
        table = self.query_one("#registers", DataTable)
        for known in KNOWN_REGISTERS:
            rk = f"{known.class_id:02x}:{known.reg_id:02x}"
            if rk in self._row_keys and known.reg_id in self.reg_states:
                state = self.reg_states[known.reg_id]
                age = int(now - state.last_seen)
                label = f"{age}s" if age < 120 else f"{age // 60}m"
                table.update_cell(self._row_keys[rk], self._col_keys[5], label)

    # ── Settings ─────────────────────────────────────────────────────

    def _set_select(self, selector: str, value: int) -> None:
        """Set a Select widget's value, ignoring if value isn't in options."""
        sel = self.query_one(selector, Select)
        valid = {v for _, v in sel._options}  # noqa: SLF001
        if value in valid:
            sel.value = value
        else:
            self._log(f"[yellow]{selector}: unknown value {value} (0x{value:02X})[/yellow]")

    @work(thread=True)
    def _load_settings(self) -> None:
        """Read current settings from the headset and populate controls."""
        if not self.hid.is_open:
            return

        values = self.hid.query_register(0x03, CMD_AUTO_POWEROFF)
        if values:
            v = values[0].value
            enabled = v > 0
            self._device_values["autopoweroff_on"] = enabled
            self._device_values["autopoweroff"] = v if enabled else None
            self.query_one("#sw-autopoweroff", Switch).value = enabled
            if enabled:
                self.query_one("#inp-autopoweroff", Input).value = str(v)
            self.query_one("#inp-autopoweroff", Input).disabled = not enabled

        values = self.hid.query_register(0x03, CMD_SIDETONE_VOL)
        if values:
            vol = values[0].value
            self._device_values["sidetone"] = vol > 0
            self._device_values["sidetone_vol"] = vol
            self.query_one("#sw-sidetone", Switch).value = vol > 0
            self._set_select("#sel-sidetone-vol", vol)

        # Mic EQ bands (multi-byte read)
        raw = self.hid._query_raw(0x03, CMD_MIC_EQ_BANDS)  # noqa: SLF001
        if raw:
            multi = parse_response_multi(raw, CMD_MIC_EQ_BANDS)
            if multi and len(multi) == 10:
                self._mic_eq_bands = list(multi)
                for i, val in enumerate(self._mic_eq_bands):
                    db = val - 5
                    self.query_one(f"#inp-mic-eq-{i}", Input).value = str(db)
                    self.query_one(f"#db-mic-eq-{i}", Static).update(f"{db:+d}dB")
                    self.query_one(f"#inp-mic-eq-{i}", Input).disabled = False
                self.query_one("#btn-apply-mic-eq", Button).disabled = False

        # Enable controls that have been loaded
        self.query_one("#sw-autopoweroff", Switch).disabled = self._device_values["autopoweroff_on"] is None
        self.query_one("#sw-sidetone", Switch).disabled = self._device_values["sidetone"] is None
        self.query_one("#sel-sidetone-vol", Select).disabled = self._device_values["sidetone_vol"] is None
        # Mic EQ preset is write-only — no read register, enable unconditionally
        # once any setting has loaded (i.e. device is reachable)
        self.query_one("#sel-mic-eq", Select).disabled = False
        self._device_values["mic_eq"] = self.query_one("#sel-mic-eq", Select).value
        self._settings_status("Settings loaded from headset")

    def _settings_status(self, msg: str) -> None:
        self.query_one("#settings-status", Static).update(msg)
        self._log(f"[blue]Settings:[/blue] {msg}")

    @work(thread=True)
    def _write_setting(self, reg_id: int, *args: int, label: str = "") -> None:
        """Send a write command to the headset (remote mode → write → read ack, matching Synapse)."""
        if not self.hid.is_open:
            self._settings_status("Cannot write: device not open")
            return
        # Synapse always sends remote mode before every write
        self.hid._set_remote_mode(True)  # noqa: SLF001
        time.sleep(SLEEP_BETWEEN_OUT)
        cmd = build_write_cmd(0x04, reg_id, *args)
        ok = self.hid.write(cmd)
        if ok:
            # Read back the acknowledgment — firmware may need this to commit
            time.sleep(SLEEP_BETWEEN_OUT)
            self.hid.read_for_register(reg_id)  # consume ack
            self._settings_status(f"{label} applied")
        else:
            self._settings_status(f"Failed to write {label}")

    def on_select_changed(self, event: Select.Changed) -> None:
        sel_id = event.select.id
        value = event.value
        if value is Select.BLANK:
            return
        # Map widget ID → device value key
        key_map = {
            "sel-sidetone-vol": "sidetone_vol",
            "sel-mic-eq": "mic_eq",
        }
        key = key_map.get(sel_id)
        if key is None:
            return
        # Only write if the value differs from what the device reported
        if self._device_values[key] is None or value == self._device_values[key]:
            return
        self._device_values[key] = value
        cmd_map = {
            "sel-sidetone-vol": (CMD_SET_SIDETONE_VOL, "Sidetone volume"),
            "sel-mic-eq": (CMD_SET_MIC_EQ_IDX, "Mic EQ preset"),
        }
        reg_id, label = cmd_map[sel_id]
        self._write_setting(reg_id, 0, 1, value, label=label)

    def on_switch_changed(self, event: Switch.Changed) -> None:
        sw_id = event.switch.id
        if sw_id == "sw-sidetone":
            if self._device_values["sidetone"] is None or event.value == self._device_values["sidetone"]:
                return
            self._device_values["sidetone"] = event.value
            self._write_setting(
                CMD_SET_SIDETONE, 0, 1, 1 if event.value else 0,
                label="Sidetone",
            )
        elif sw_id == "sw-autopoweroff":
            if self._device_values["autopoweroff_on"] is None or event.value == self._device_values["autopoweroff_on"]:
                return
            self._device_values["autopoweroff_on"] = event.value
            inp = self.query_one("#inp-autopoweroff", Input)
            inp.disabled = not event.value
            if event.value:
                # Turning on: send current input value (or default 15)
                try:
                    mins = int(inp.value)
                except ValueError:
                    mins = 15
                    inp.value = "15"
                self._device_values["autopoweroff"] = mins
                self._write_setting(CMD_SET_AUTOPOWEROFF, 0, 1, mins, label="Auto power off")
            else:
                # Turning off: send 0
                self._device_values["autopoweroff"] = 0
                self._write_setting(CMD_SET_AUTOPOWEROFF, 0, 1, 0, label="Auto power off")

    def on_input_submitted(self, event: Input.Submitted) -> None:
        inp_id = event.input.id
        if inp_id == "inp-autopoweroff":
            if event.validation_result and not event.validation_result.is_valid:
                self._settings_status("Invalid value (15-60)")
                return
            value = int(event.value)
            if self._device_values["autopoweroff"] is None or value == self._device_values["autopoweroff"]:
                return
            self._device_values["autopoweroff"] = value
            self._write_setting(CMD_SET_AUTOPOWEROFF, 0, 1, value, label="Auto power off")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "btn-apply-mic-eq":
            if self._mic_eq_bands is None:
                return
            for i in range(10):
                inp = self.query_one(f"#inp-mic-eq-{i}", Input)
                try:
                    db = max(-12, min(7, int(inp.value)))
                    inp.value = str(db)
                    self._mic_eq_bands[i] = db + 5
                    self.query_one(f"#db-mic-eq-{i}", Static).update(f"{db:+d}dB")
                except ValueError:
                    self._settings_status(f"Invalid value in band {i}")
                    return
            self._write_mic_eq_bands()

    @work(thread=True)
    def _write_mic_eq_bands(self) -> None:
        """Send all 10 mic EQ bands to the headset."""
        if not self.hid.is_open or self._mic_eq_bands is None:
            self._settings_status("Cannot write: device not open")
            return
        # Switch to custom mic EQ preset first
        self.hid._set_remote_mode(True)  # noqa: SLF001
        time.sleep(SLEEP_BETWEEN_OUT)
        cmd = build_write_cmd(0x04, CMD_SET_MIC_EQ_IDX, 0, 1, 0xFF)
        self.hid.write(cmd)
        time.sleep(SLEEP_BETWEEN_OUT)
        self.hid.read_for_register(CMD_SET_MIC_EQ_IDX)  # consume ack
        time.sleep(SLEEP_BETWEEN_OUT)
        # Send all 10 bands
        self.hid._set_remote_mode(True)  # noqa: SLF001
        time.sleep(SLEEP_BETWEEN_OUT)
        cmd = build_write_cmd(0x0D, CMD_SET_MIC_EQ_BAND, 0, 10, *self._mic_eq_bands)
        ok = self.hid.write(cmd)
        if ok:
            time.sleep(SLEEP_BETWEEN_OUT)
            self.hid.read_for_register(CMD_SET_MIC_EQ_BAND)  # consume ack
            self._settings_status("Mic EQ bands applied")
        else:
            self._settings_status("Failed to write mic EQ bands")

    # ── Actions ───────────────────────────────────────────────────────

    def action_toggle_probe(self) -> None:
        self.probe_enabled = not self.probe_enabled
        self.query_one("#probe-status", Static).update(
            f"Probe: {'ON' if self.probe_enabled else 'OFF'}"
        )
        results = self.query_one("#probe-results", DataTable)
        if self.probe_enabled:
            results.add_class("visible")
        else:
            results.remove_class("visible")
        self._log(f"Probe mode: {'enabled' if self.probe_enabled else 'disabled'}")

    def action_force_read(self) -> None:
        self._force_read = True
        self._log("[bold]Force reading all registers...[/bold]")

    def action_fast_scan(self) -> None:
        self._log("[bold yellow]Starting fast scan...[/bold yellow]")
        self._run_fast_scan()

    @work(thread=True)
    def _run_fast_scan(self) -> None:
        self.query_one("#probe-results", DataTable).add_class("visible")
        found = 0
        total = len(PROBE_REGISTERS)
        for idx, (class_id, reg_id) in enumerate(PROBE_REGISTERS):
            if self.app._exit:  # noqa: SLF001
                return
            values = self.hid.query_register(class_id, reg_id)
            if values:
                for rv in values:
                    if rv.reg_id == reg_id and (class_id, reg_id) not in self._reg_name_map:
                        found += 1
                        self.post_message(ProbeResult(class_id, reg_id, rv.value, b""))
                self._log(f"[dim]Scan [{idx+1}/{total}] 0x{class_id:02X}:0x{reg_id:02X}[/dim]")
            else:
                self._log(f"[red]Timeout at 0x{class_id:02X}:0x{reg_id:02X}[/red]")
        self._log(f"[bold green]Scan complete: {found} new registers found[/bold green]")

    def action_toggle_hex(self) -> None:
        self.hex_visible = not self.hex_visible
        log = self.query_one("#hex-log", RichLog)
        if self.hex_visible:
            log.remove_class("hidden")
        else:
            log.add_class("hidden")


def main():
    app = BarracudaMonitor()
    app.run()


if __name__ == "__main__":
    main()
