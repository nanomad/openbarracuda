"""Razer Barracuda dongle HID monitor TUI."""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime

from textual import work
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.widgets import DataTable, Footer, Header, RichLog, Static

from .protocol import (
    HidDevice,
    RegisterValue,
    CMD_BATTERY,
    CMD_CHARGING,
    CMD_CONNECTION,
    CMD_EQ_PRESET,
    CMD_AUTO_POWEROFF,
    CMD_SERIAL,
    CMD_EDITION,
    CMD_SIDETONE_VOL,
    CMD_SET_EQ,
    CMD_SET_AUTOPOWEROFF,
    CMD_SET_SIDETONE,
    CMD_SET_SIDETONE_VOL,
    CMD_SET_MIC_MODE,
    CMD_SET_MIC_EQ_IDX,
    find_hidraw_device,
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
    return {0: "Off", 1: "Low", 2: "High"}.get(value, f"0x{value:02X}")


def _fmt_miceq(value: int) -> str:
    return {0: "Default", 1: "Mic Boost", 2: "Broadcast", 3: "Conference", 0xFF: "Custom"}.get(value, f"0x{value:02X}")


KNOWN_REGISTERS: list[Register] = [
    # Core status (polled every cycle)
    Register(0x03, CMD_CONNECTION, "Connection", "conn"),
    Register(0x03, CMD_BATTERY, "Battery", "pct"),
    Register(0x03, CMD_CHARGING, "Charging", "bool"),
    # Device info
    Register(0x03, CMD_SERIAL, "Serial Number", "hex"),
    Register(0x03, CMD_EDITION, "Edition ID", "hex"),
    # Audio settings (class 0x03 = read)
    Register(0x03, CMD_EQ_PRESET, "EQ Preset", "raw"),
    Register(0x03, CMD_AUTO_POWEROFF, "Auto Power Off", "mins"),
    Register(0x03, CMD_SIDETONE_VOL, "Sidetone Volume", "sidetone"),
    # Audio settings (class 0x04 = write-only, shown for completeness)
    Register(0x04, CMD_SET_SIDETONE, "Sidetone Enable", "bool"),
    Register(0x04, CMD_SET_SIDETONE_VOL, "Sidetone Vol (set)", "sidetone"),
    Register(0x04, CMD_SET_MIC_MODE, "Mic Mode", "micmode"),
    Register(0x04, CMD_SET_MIC_EQ_IDX, "Mic EQ Preset", "miceq"),
    Register(0x04, CMD_SET_EQ, "EQ Preset (set)", "raw"),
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
        max-height: 50%;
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

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="status-bar"):
            yield Static("DISCONNECTED", id="conn-status")
            yield Static("Battery: --", id="batt-status")
            yield Static("Charging: --", id="charge-status")
            yield Static("Probe: OFF", id="probe-status")
        with Vertical():
            yield DataTable(id="registers")
            yield DataTable(id="probe-results")
            yield RichLog(id="hex-log", highlight=True, markup=True, max_lines=200)
        yield Footer()

    def on_mount(self) -> None:
        reg_table = self.query_one("#registers", DataTable)
        self._col_keys = reg_table.add_columns("Class", "ID", "Name", "Value", "Ver", "Age", "Count")
        self._row_keys: dict[str, object] = {}
        for reg in KNOWN_REGISTERS:
            rk = f"{reg.class_id:02x}:{reg.reg_id:02x}"
            row_key = reg_table.add_row(
                f"0x{reg.class_id:02X}",
                f"0x{reg.reg_id:02X}",
                reg.name,
                "--",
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

    def _read_all(self) -> None:
        """Read all known registers."""
        for reg in KNOWN_REGISTERS:
            if self.app._exit:  # noqa: SLF001
                return
            self._read_register(reg)

    def _read_register(self, reg: Register) -> bool:
        """Read a register using Synapse's exact sequence."""
        values = self.hid.query_register(reg.class_id, reg.reg_id)
        if values:
            self.post_message(RegisterUpdate(reg, values, b""))
            return True
        return False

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
