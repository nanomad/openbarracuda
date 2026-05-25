"""Razer Barracuda headset state machine.

Polls the dongle via HID, tracks connection/battery/charging state,
and notifies listeners via callbacks. No DBus or audio dependencies.

Device class layout follows openrazer conventions (USB_VID, USB_PID,
METHODS) so the device definition can be ported to openrazer later.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Callable

from .protocol import (
    CMD_AUTO_POWEROFF,
    CMD_BATTERY,
    CMD_CHARGING,
    CMD_CONNECTION,
    CMD_EDITION,
    CMD_EQ_PRESET,
    CMD_SERIAL,
    HidDevice,
    find_hidraw_device,
)

log = logging.getLogger(__name__)

# openrazer-compatible device definition
USB_VID = 0x1532
USB_PID = 0x0584
DEVICE_TYPE = "headset"
DEVICE_NAME = "Razer Barracuda 2.4"
METHODS = [
    "get_device_type_headset",
    "get_serial",
    "get_firmware",
    "get_battery",
    "is_charging",
    "get_idle_time",
    "set_idle_time",
]

DISCONNECT_THRESHOLD = 5


@dataclass
class HeadsetState:
    """Current headset state, updated by the polling loop."""

    connected: bool = False
    battery: int = -1
    charging: bool = False
    serial: str = ""
    dongle_firmware: str = ""
    eq_preset: int = -1
    auto_poweroff: int = -1
    edition: int = -1


@dataclass
class HeadsetCallbacks:
    """Callbacks fired on state changes. All are optional."""

    on_connect: Callable[[], None] | None = None
    on_disconnect: Callable[[], None] | None = None
    on_battery: Callable[[int], None] | None = None
    on_charging: Callable[[bool], None] | None = None


class Headset:
    """Razer Barracuda headset state machine.

    Manages HID communication and tracks device state.
    Does not depend on DBus or PipeWire — those are wired
    externally via callbacks.
    """

    USB_VID = USB_VID
    USB_PID = USB_PID
    DEVICE_TYPE = DEVICE_TYPE

    def __init__(self, callbacks: HeadsetCallbacks | None = None):
        self.hid = HidDevice()
        self.state = HeadsetState()
        self.callbacks = callbacks or HeadsetCallbacks()
        self._consecutive_failures = 0

    @property
    def is_open(self) -> bool:
        return self.hid.is_open

    def open(self) -> bool:
        """Find and open the dongle. Returns True on success."""
        path = find_hidraw_device()
        if path is None:
            return False
        try:
            self.hid.path = path
            self.hid.open()
            log.info("Dongle found at %s", path)
            return True
        except (FileNotFoundError, PermissionError) as e:
            log.debug("Cannot open %s: %s", path, e)
            return False

    def close(self) -> None:
        self.hid.close()

    def handle_failure(self) -> None:
        """Increment consecutive failures and disconnect if threshold reached."""
        self._consecutive_failures += 1
        if self._consecutive_failures >= DISCONNECT_THRESHOLD:
            self._set_disconnected()

    def poll_connection(self) -> bool:
        """Poll connection status. Returns True if headset responded."""
        try:
            conn = self.hid.get_connection_status()
        except OSError as e:
            log.warning("OSError during poll_connection: %s", e)
            self.hid.close()
            self.handle_failure()
            return False

        if conn is None:
            self.handle_failure()
            if self._consecutive_failures < DISCONNECT_THRESHOLD:
                log.debug(
                    "No response (%d/%d)",
                    self._consecutive_failures,
                    DISCONNECT_THRESHOLD,
                )
            return False

        self._consecutive_failures = 0

        if conn:
            self._set_connected()
        else:
            self._set_disconnected()
        return True

    def poll_battery(self) -> None:
        """Poll battery and charging status."""
        battery = self.hid.get_battery()
        if battery is not None and battery != self.state.battery:
            self.state.battery = battery
            log.info("Battery: %d%%", battery)
            if self.callbacks.on_battery:
                self.callbacks.on_battery(battery)

        charging = self.hid.get_charging()
        if charging is not None and charging != self.state.charging:
            self.state.charging = charging
            log.info("Charging: %s", charging)
            if self.callbacks.on_charging:
                self.callbacks.on_charging(charging)

    def read_device_info(self) -> None:
        """Read static device info (serial, firmware, edition)."""
        serial = self.hid.get_serial()
        if serial:
            self.state.serial = serial
            log.info("Serial: %s", serial)

        firmware = self.hid.get_firmware()
        if firmware:
            self.state.dongle_firmware = firmware
            log.info("Dongle firmware: %s", firmware)

    # -- openrazer-compatible methods --

    def get_device_type(self) -> str:
        return self.DEVICE_TYPE

    def get_device_name(self) -> str:
        return DEVICE_NAME

    def get_serial(self) -> str:
        if not self.state.serial:
            self.read_device_info()
        return self.state.serial

    def get_firmware(self) -> str:
        if not self.state.dongle_firmware:
            self.read_device_info()
        return self.state.dongle_firmware

    def get_battery(self) -> float:
        """Returns battery 0-100 as float, or -1 if unavailable."""
        return float(self.state.battery)

    def is_charging(self) -> bool:
        return self.state.charging

    # -- Internal state transitions --

    def _set_connected(self) -> None:
        if not self.state.connected:
            self.state.connected = True
            log.info("Headphones connected")
            if self.callbacks.on_connect:
                self.callbacks.on_connect()

    def _set_disconnected(self) -> None:
        if self.state.connected:
            self.state.connected = False
            self.state.battery = -1
            log.info("Headphones disconnected")
            if self.callbacks.on_disconnect:
                self.callbacks.on_disconnect()
