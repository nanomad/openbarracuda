"""DBus service exposing headset state.

Interface names and method signatures match openrazer conventions
so clients (polychromatic, etc.) can consume them with minimal changes.

openrazer uses:
  org.razer.device.misc  → getDeviceType, getSerial, getFirmware, getDeviceName
  org.razer.device.power → getBattery, isCharging

We use the same method signatures under org.openbarracuda.device.* so both
openrazer-aware clients and our own CLI can talk to us.
"""

from __future__ import annotations

from dbus_next.aio import MessageBus
from dbus_next.service import PropertyAccess, ServiceInterface, method, signal, dbus_property


SERVICE_NAME = "org.openbarracuda"
OBJECT_PATH = "/org/openbarracuda/device"


class DeviceMiscInterface(ServiceInterface):
    """org.openbarracuda.device.misc — matches openrazer razer.device.misc."""

    def __init__(self):
        super().__init__("org.openbarracuda.device.misc")
        self._device_type = "headset"
        self._device_name = "Razer Barracuda 2.4"
        self._serial = ""
        self._dongle_firmware = ""
        self._driver_version = "0.2.1"

    @method()
    def getDeviceType(self) -> "s":
        return self._device_type

    @method()
    def getDeviceName(self) -> "s":
        return self._device_name

    @method()
    def getSerial(self) -> "s":
        return self._serial

    @method()
    def getDongleFirmware(self) -> "s":
        return self._dongle_firmware

    @method()
    def getDriverVersion(self) -> "s":
        return self._driver_version

    def update_device_info(self, serial: str, dongle_firmware: str) -> None:
        self._serial = serial
        self._dongle_firmware = dongle_firmware


class DevicePowerInterface(ServiceInterface):
    """org.openbarracuda.device.power — matches openrazer razer.device.power."""

    def __init__(self):
        super().__init__("org.openbarracuda.device.power")
        self._battery = -1.0
        self._charging = False
        self._connected = False

    @method()
    def getBattery(self) -> "d":
        return self._battery

    @method()
    def isCharging(self) -> "b":
        return self._charging

    @dbus_property(access=PropertyAccess.READ)
    def Connected(self) -> "b":
        return self._connected

    @dbus_property(access=PropertyAccess.READ)
    def Battery(self) -> "d":
        return self._battery

    @dbus_property(access=PropertyAccess.READ)
    def Charging(self) -> "b":
        return self._charging

    # -- Signals --

    @signal()
    def BatteryChanged(self, level: "d") -> "d":
        return level

    @signal()
    def ChargingChanged(self, charging: "b") -> "b":
        return charging

    @signal()
    def ConnectionChanged(self, connected: "b") -> "b":
        return connected

    # -- Update methods (called by daemon) --

    def update_connected(self, connected: bool) -> None:
        if connected != self._connected:
            self._connected = connected
            self.ConnectionChanged(connected)
            self.emit_properties_changed({"Connected": connected})

    def update_battery(self, level: float) -> None:
        if level != self._battery:
            self._battery = level
            self.BatteryChanged(level)
            self.emit_properties_changed({"Battery": level})

    def update_charging(self, charging: bool) -> None:
        if charging != self._charging:
            self._charging = charging
            self.ChargingChanged(charging)
            self.emit_properties_changed({"Charging": charging})


class DBusInterfaces:
    """Container for all DBus interfaces exposed by the daemon."""

    def __init__(self):
        self.misc = DeviceMiscInterface()
        self.power = DevicePowerInterface()


async def setup_dbus(interfaces: DBusInterfaces) -> MessageBus:
    """Register all DBus interfaces and return the bus connection."""
    bus = await MessageBus().connect()
    bus.export(OBJECT_PATH, interfaces.misc)
    bus.export(OBJECT_PATH, interfaces.power)
    await bus.request_name(SERVICE_NAME)
    return bus
