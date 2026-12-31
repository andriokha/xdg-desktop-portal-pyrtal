import logging
from typing import Callable

from dbus_fast import DBusError, ErrorType, Message
from dbus_fast.constants import MessageFlag, MessageType
from dbus_fast.service import ServiceInterface, method

from .request import XdpRequest

logger = logging.getLogger(__name__)

# Backend that shows the dialogs
ACCESS_BUS_NAME = "org.freedesktop.impl.portal.desktop.gtk"
ACCESS_OBJECT_PATH = "/org/freedesktop/portal/desktop"
ACCESS_INTERFACE = "org.freedesktop.impl.portal.Access"


class AccessDialogs:
    """Shows permission dialogs and keeps track of whether any are open.

    While one is open, Remote Desktop must not type, or an application the user
    already allowed could approve the dialog itself.
    """

    def __init__(self, bus):
        self.bus = bus
        self.on_open: Callable[[], None] | None = None
        self._open = 0

    @property
    def is_open(self) -> bool:
        return self._open > 0

    async def show(self, body: list) -> tuple[Message, bool]:
        """Show a dialog and wait for the answer. body is the arguments of AccessDialog.

        Returns the backend's reply, which may be an error, and whether the request was cancelled.
        """
        handle = body[0]
        # Lets xdg-desktop-portal cancel while the dialog is open, e.g. if the application quits
        request = XdpRequest(handle, lambda: self._close(handle))
        self.bus.export(handle, request)
        self._open += 1
        try:
            if self._open == 1:
                logger.info("Permission dialog open, typing is paused")
            if self.on_open is not None:
                self.on_open()
            # Cancelling doesn't end the wait: the dialog is open until the backend replies
            reply = await self.bus.call(Message(
                destination=ACCESS_BUS_NAME,
                path=ACCESS_OBJECT_PATH,
                interface=ACCESS_INTERFACE,
                member="AccessDialog",
                signature="osssssa{sv}",
                body=body,
            ))
        finally:
            self._open -= 1
            if self._open == 0:
                logger.info("Permission dialog closed, typing can resume")
            self.bus.unexport(handle, request.interface)
        return reply, request.closed

    def _close(self, handle: str):
        """Close a dialog. The backend exports its request at the handle we gave it."""
        self.bus.send(Message(
            destination=ACCESS_BUS_NAME,
            path=handle,
            interface=XdpRequest.interface,
            member="Close",
            flags=MessageFlag.NO_REPLY_EXPECTED,
        ))


class Access(ServiceInterface):
    """Passes other portals' permission dialogs on to the backend, so that we know when one is open."""
    interface = ACCESS_INTERFACE

    def __init__(self, dialogs: AccessDialogs):
        super().__init__(self.interface)
        self._dialogs = dialogs

    @method()
    async def AccessDialog(self, handle: 'o', app_id: 's', parent_window: 's', title: 's', subtitle: 's', body: 's', options: 'a{sv}') -> 'ua{sv}':
        logger.debug("AccessDialog(handle=%s, app_id=%s, parent_window=%s, title=%s)", handle, app_id, parent_window, title)
        reply, _ = await self._dialogs.show([handle, app_id, parent_window, title, subtitle, body, options])

        # A failure has to be an error and not a response code: xdg-desktop-portal
        # saves any response other than 0 as the user's permanent denial.
        if reply.message_type != MessageType.METHOD_RETURN:
            logger.error("Permission dialog unavailable (is xdg-desktop-portal-gtk installed?): %s", reply.error_name)
            raise DBusError(reply.error_name or ErrorType.FAILED, str(reply.body[0]) if reply.body else "Permission dialog unavailable")

        return reply.body
