"""openbarracuda daemon — wires Headset state machine to DBus and PipeWire."""

from __future__ import annotations

import asyncio
import logging
import signal
import subprocess

from .audio import AudioManager
from .dbus_service import DBusInterfaces, setup_dbus
from .headset import Headset, HeadsetCallbacks

NOTIFY_ICON_CONNECTED = "audio-headset"
NOTIFY_ICON_DISCONNECTED = "audio-headset"
DEVICE_NAME = "Razer Barracuda"

log = logging.getLogger(__name__)

POLL_INTERVAL = 5  # seconds between connection checks
BATTERY_INTERVAL = 15  # seconds between battery/charging reads
RECONNECT_INTERVAL = 5  # seconds between reconnect attempts


def _notify(summary: str, body: str, icon: str) -> None:
    """Send a desktop notification via notify-send."""
    try:
        subprocess.run(
            ["notify-send", "-a", "OpenBarracuda", "-i", icon, "-t", "3000", summary, body],
            capture_output=True, timeout=5,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass


class Daemon:
    def __init__(self):
        self.audio = AudioManager()
        self.dbus = DBusInterfaces()
        self._was_hidden = False
        self._running = True
        self._last_battery_read = 0.0

        self._notified_connect = False

        self.headset = Headset(callbacks=HeadsetCallbacks(
            on_connect=self._on_connect,
            on_disconnect=self._on_disconnect,
            on_battery=self._on_battery,
            on_charging=self._on_charging,
        ))

    async def run(self) -> None:
        log.info("openbarracuda daemon starting")

        bus = await setup_dbus(self.dbus)
        log.info("DBus service registered")

        # Try to find the card now; if not yet available, the event
        # watcher will pick it up once PipeWire enumerates it.
        if self.audio.find_card():
            self._was_hidden = self.audio.is_profile_off()
            if self._was_hidden:
                log.info("Audio sink is currently hidden (profile off)")

        self.audio.start_watching(
            on_card_added=self._on_audio_card_added,
            on_card_removed=self._on_audio_card_removed,
        )

        try:
            await self._poll_loop()
        finally:
            self.headset.close()
            self.audio.close()
            bus.disconnect()
            log.info("Daemon stopped")

    async def _poll_loop(self) -> None:
        first_poll = True

        while self._running:
            if not self.headset.is_open:
                if not await asyncio.to_thread(self.headset.open):
                    self._on_disconnect()
                    await asyncio.sleep(RECONNECT_INTERVAL)
                    continue
                first_poll = True

            responded = await asyncio.to_thread(self.headset.poll_connection)

            if not responded:
                if not self.headset.is_open:
                    await asyncio.sleep(RECONNECT_INTERVAL)
                    continue
                await asyncio.sleep(POLL_INTERVAL)
                continue

            if self.headset.state.connected:
                now = asyncio.get_event_loop().time()
                if first_poll or now - self._last_battery_read >= BATTERY_INTERVAL:
                    self._last_battery_read = now
                    await asyncio.to_thread(self.headset.poll_battery)

                    if first_poll:
                        first_poll = False
                        await asyncio.to_thread(self.headset.read_device_info)
                        self.dbus.misc.update_device_info(
                            self.headset.state.serial,
                            self.headset.state.dongle_firmware,
                        )

                # Notify after first battery read so we can show the level
                if not self._notified_connect:
                    self._notified_connect = True
                    battery = self.headset.state.battery
                    msg = f"Battery: {battery}%" if battery >= 0 else "Connected"
                    _notify(DEVICE_NAME, msg, NOTIFY_ICON_CONNECTED)

            await asyncio.sleep(POLL_INTERVAL)

    # -- Callbacks from AudioManager event watcher --

    def _on_audio_card_added(self) -> None:
        self._was_hidden = self.audio.is_profile_off()
        if self._was_hidden:
            log.info("Audio card appeared with profile off")
        # If headset is already connected, show the sink immediately.
        if self.headset.state.connected and self._was_hidden:
            self.audio.show_sink()
            self._was_hidden = False

    def _on_audio_card_removed(self) -> None:
        self._was_hidden = True

    # -- Callbacks from Headset state machine --

    def _on_connect(self) -> None:
        self.dbus.power.update_connected(True)
        if self.audio.card_index is not None and self._was_hidden:
            self.audio.show_sink()
            self._was_hidden = False

    def _on_disconnect(self) -> None:
        was_connected = self.dbus.power._connected
        self.dbus.power.update_connected(False)
        self.dbus.power.update_battery(-1.0)
        self._notified_connect = False
        if self.audio.card_index is not None:
            self.audio.hide_sink()
            self._was_hidden = True
        if was_connected:
            _notify(DEVICE_NAME, "Disconnected", NOTIFY_ICON_DISCONNECTED)

    def _on_battery(self, level: int) -> None:
        self.dbus.power.update_battery(float(level))

    def _on_charging(self, charging: bool) -> None:
        self.dbus.power.update_charging(charging)

    def stop(self) -> None:
        self._running = False


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    daemon = Daemon()

    loop = asyncio.new_event_loop()

    def _signal_handler():
        log.info("Received stop signal")
        daemon.stop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, _signal_handler)

    try:
        loop.run_until_complete(daemon.run())
    finally:
        loop.close()


if __name__ == "__main__":
    main()
