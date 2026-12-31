import asyncio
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
    """Shows permission dialogs, one at a time, and keeps track of whether any are open.

    While one is open, Remote Desktop must not type, or an application the user
    already allowed could approve the dialog itself.
    """

    def __init__(self, bus):
        self.bus = bus
        self.on_open: Callable[[], None] | None = None
        # Requests whose dialog is open or waiting to be shown, by handle
        self._requests: dict[str, XdpRequest] = {}
        # Whether a request has the turn to show its dialog
        self._showing = False
        # Requests waiting for their turn, in order. The result is False if cancelled.
        self._waiting: dict[str, asyncio.Future[bool]] = {}

    @property
    def is_open(self) -> bool:
        """Whether a dialog is open. Stays true while one closes and the next opens."""
        return bool(self._requests)

    async def show(self, body: list) -> tuple[Message | None, bool]:
        """Show a dialog and wait for the answer. body is the arguments of AccessDialog.

        If another dialog is open, waits for that to close first.

        Returns the backend's reply, which may be an error, and whether the request was cancelled.
        The reply is None if it was cancelled before the dialog was shown.
        """
        handle = body[0]
        # Lets xdg-desktop-portal cancel while the dialog is open, e.g. if the application quits
        request = XdpRequest(handle, lambda: self._cancel(handle))
        self.bus.export(handle, request)
        self._requests[handle] = request
        try:
            if len(self._requests) == 1:
                logger.info("Permission dialog open, typing is paused")
            if not await self._wait_for_turn(handle):
                return None, True
            try:
                # It may have been cancelled just after it was given the turn
                if request.closed:
                    return None, True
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
                self._end_turn()
        finally:
            del self._requests[handle]
            if not self._requests:
                logger.info("Permission dialog closed, typing can resume")
            self.bus.unexport(handle, request.interface)
        return reply, request.closed

    async def _wait_for_turn(self, handle: str) -> bool:
        """Wait until no other dialog is open. Returns False if the request was cancelled first."""
        if not self._showing:
            self._showing = True
            return True
        logger.debug("Another permission dialog is open, %s has to wait", handle)
        turn = asyncio.get_running_loop().create_future()
        self._waiting[handle] = turn
        return await turn

    def _end_turn(self):
        """Give the turn to the request that has waited longest, if any."""
        if self._waiting:
            # _showing stays set, so that a new request can't get in first
            self._waiting.pop(next(iter(self._waiting))).set_result(True)
        else:
            self._showing = False

    def _cancel(self, handle: str):
        turn = self._waiting.pop(handle, None)
        if turn is not None:
            turn.set_result(False)
        else:
            self._close_backend_dialog(handle)

    def close(self, handle: str):
        """Cancel a request and close its dialog, if it's still open or waiting."""
        request = self._requests.get(handle)
        if request is not None:
            request.Close()

    def close_all(self):
        """Close the dialogs of an xdg-desktop-portal that is gone and can't close them itself."""
        for handle in list(self._requests):
            self.close(handle)

    def _close_backend_dialog(self, handle: str):
        """Tell the backend to close a dialog. The backend exports its request at the handle we gave it."""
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
        if reply is None:
            raise DBusError(ErrorType.FAILED, "Cancelled before the permission dialog was shown")
        if reply.message_type != MessageType.METHOD_RETURN:
            logger.error("Permission dialog unavailable (is xdg-desktop-portal-gtk installed?): %s", reply.error_name)
            raise DBusError(reply.error_name or ErrorType.FAILED, str(reply.body[0]) if reply.body else "Permission dialog unavailable")

        return reply.body
