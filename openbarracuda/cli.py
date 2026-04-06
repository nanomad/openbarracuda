"""CLI interface for openbarracuda."""

from __future__ import annotations

import argparse
import asyncio
import sys


async def _get_status() -> dict:
    """Query the daemon via DBus for current headset status."""
    from dbus_next.aio import MessageBus

    try:
        bus = await MessageBus().connect()
        introspection = await bus.introspect(
            "org.openbarracuda", "/org/openbarracuda/device"
        )
        proxy = bus.get_proxy_object(
            "org.openbarracuda", "/org/openbarracuda/device", introspection
        )
        misc = proxy.get_interface("org.openbarracuda.device.misc")
        power = proxy.get_interface("org.openbarracuda.device.power")

        connected = await power.get_connected()
        battery = await power.call_get_battery()
        charging = await power.call_is_charging()
        name = await misc.call_get_device_name()
        serial = await misc.call_get_serial()
        firmware = await misc.call_get_dongle_firmware()

        bus.disconnect()
        return {
            "connected": connected,
            "battery": battery,
            "charging": charging,
            "name": name,
            "serial": serial,
            "firmware": firmware,
        }
    except Exception as e:
        return {"error": str(e)}


def cmd_status(args: argparse.Namespace) -> None:
    """Print current headset status."""
    status = asyncio.run(_get_status())

    if "error" in status:
        print(f"Error: {status['error']}")
        print("Is the openbarracuda daemon running?")
        sys.exit(1)

    if not status["connected"]:
        print("Headphones: disconnected")
        return

    battery = int(status["battery"])
    charging = " (charging)" if status["charging"] else ""
    print(f"Device:      {status['name']}")
    print(f"Serial:      {status['serial']}")
    print(f"Dongle FW:   {status['firmware']}")
    print(f"Battery:     {battery}%{charging}")


def cmd_daemon(args: argparse.Namespace) -> None:
    """Start the daemon."""
    from .daemon import main as daemon_main
    daemon_main()


def cmd_monitor(args: argparse.Namespace) -> None:
    """Start the TUI monitor."""
    try:
        from .monitor import main as monitor_main
    except ImportError:
        print("TUI monitor requires 'textual'. Install with:")
        print("  pip install textual")
        sys.exit(1)
    monitor_main()


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="openbarracuda",
        description="Razer Barracuda headset manager for Linux",
    )
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("status", help="Show headset status")
    sub.add_parser("daemon", help="Start the daemon")
    sub.add_parser("monitor", help="Start the TUI monitor")

    args = parser.parse_args()

    if args.command is None:
        parser.print_help()
        sys.exit(1)

    commands = {
        "status": cmd_status,
        "daemon": cmd_daemon,
        "monitor": cmd_monitor,
    }
    commands[args.command](args)


if __name__ == "__main__":
    main()
