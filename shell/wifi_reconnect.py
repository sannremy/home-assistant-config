#!/usr/bin/env python3
"""Reconnect the Wi-Fi of the Raspberry Pi without restarting anything.

After a few refused attempts, NetworkManager stops retrying and the Pi stays
offline. This asks it to connect again with the saved Wi-Fi settings, which are
neither read out nor changed. The radio is never switched off, so a failure
cannot leave the Wi-Fi disabled.

Run by the "Network - Reconnect Wi-Fi" automation. Exit code 0 means connected.
"""

from __future__ import annotations

import asyncio
import sys

from dbus_fast import BusType, Message, MessageType
from dbus_fast.aio import MessageBus

INTERFACE = "wlan0"
# Home Assistant stops shell commands after 60 seconds
TIMEOUT = 50

NM = "org.freedesktop.NetworkManager"
NM_PATH = "/org/freedesktop/NetworkManager"
ACTIVATED = 2
DEACTIVATED = 4


class DBusError(Exception):
    """NetworkManager refused or did not understand a request."""


async def call(bus, path, interface, member, signature="", body=()):
    reply = await bus.call(
        Message(
            destination=NM,
            path=path,
            interface=interface,
            member=member,
            signature=signature,
            body=list(body),
        )
    )
    if reply.message_type is MessageType.ERROR:
        raise DBusError(f"{member}: {reply.error_name} {reply.body}")
    return reply.body[0] if reply.body else None


async def find_wifi_profile(bus) -> str:
    """Return the saved Wi-Fi connection, the most recently used if several."""
    settings = f"{NM}.Settings"
    found = []
    for path in await call(bus, f"{NM_PATH}/Settings", settings, "ListConnections"):
        profile = await call(bus, path, f"{settings}.Connection", "GetSettings")
        connection = {key: value.value for key, value in profile["connection"].items()}
        if connection.get("type") != "802-11-wireless":
            continue
        if connection.get("interface-name", INTERFACE) != INTERFACE:
            continue
        found.append((connection.get("timestamp", 0), path))
    if not found:
        raise DBusError(f"no saved Wi-Fi connection for {INTERFACE}")
    return max(found)[1]


async def reconnect() -> None:
    bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
    try:
        device = await call(bus, NM_PATH, NM, "GetDeviceByIpIface", "s", [INTERFACE])
        profile = await find_wifi_profile(bus)
        active = await call(
            bus, NM_PATH, NM, "ActivateConnection", "ooo", [profile, device, "/"]
        )
        while True:
            await asyncio.sleep(1)
            state = await call(
                bus,
                active,
                "org.freedesktop.DBus.Properties",
                "Get",
                "ss",
                [f"{NM}.Connection.Active", "State"],
            )
            if state.value == ACTIVATED:
                return
            if state.value == DEACTIVATED:
                raise DBusError("the router refused the connection")
    finally:
        bus.disconnect()


def main() -> int:
    try:
        asyncio.run(asyncio.wait_for(reconnect(), TIMEOUT))
    except TimeoutError:
        print(f"Wi-Fi not reconnected after {TIMEOUT} seconds", file=sys.stderr)
        return 1
    except Exception as error:  # noqa: BLE001 - report any failure in the log
        print(f"Wi-Fi not reconnected: {error}", file=sys.stderr)
        return 1
    print("Wi-Fi reconnected")
    return 0


if __name__ == "__main__":
    sys.exit(main())
