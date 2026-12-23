"""Devices without a vendor adapter: shows whether the address answers and links to its web page."""

from __future__ import annotations

import asyncio

from .base import Adapter, DeviceError, Status, offline_hint


class GenericAdapter(Adapter):
    key = "generic"
    label = "Other device"
    password_help = "Change this password on the device's own page or in its vendor portal."
    portal_note = "Automatic sign-in is not available for this device type. The device will ask for its login."

    async def status(self, full: bool = False) -> Status:
        try:
            async with asyncio.timeout(5):
                _, writer = await asyncio.open_connection(self.target.host, self.target.port)
            writer.transport.abort()
        except ConnectionRefusedError:
            return Status(
                state="reachable", warnings=[f"The device answers, but not on port {self.target.port}."]
            )
        except (OSError, TimeoutError) as error:
            raise DeviceError(
                "offline", f"No answer from the device on port {self.target.port}." + offline_hint(error)
            ) from None
        return Status(state="reachable")


class LogitechAdapter(GenericAdapter):
    key = "logitech"
    label = "Logitech"
    portal_note = (
        "The device will ask for its login. Its local API uses a sign-in token that this app cannot hand"
        " to the device's web page. Local Network Access must be turned on in the device settings or in Sync."
    )
    password_help = "Change this password on the device's Local Network Access page."
    cloud_link = ("Logitech Sync", "https://sync.logitech.com")


class LenovoAdapter(GenericAdapter):
    key = "lenovo"
    label = "Lenovo ThinkSmart"
    default_scheme = "none"
    portal_note = (
        "Lenovo does not document a web page on ThinkSmart room devices. They are managed in"
        " ThinkSmart Manager, whose Basic plan is included with the device."
    )
    password_help = "ThinkSmart Manager can change the Windows administrator password."
    cloud_link = ("ThinkSmart Manager", "https://portal.thinksmart.lenovo.com")


class LgAdapter(GenericAdapter):
    key = "lg"
    label = "LG"
    default_port = 3777
    portal_note = (
        "The device will ask for its login. LG commercial displays document a web page on port 3777;"
        " Windows-based LG meeting displays may not have one."
    )
    password_help = "Change this password from the Change Password menu on the display's web page."


class TouchControllerAdapter(GenericAdapter):
    key = "poly-touch"
    label = "Poly TC8 / TC10 used on its own"
    portal_note = (
        "The device will ask for its login. A TC8 or TC10 paired with a Studio X takes its settings from"
        " the Studio X, so add the Studio X instead."
    )
    password_help = "Change this password on the controller's page under Security > Local Accounts."
