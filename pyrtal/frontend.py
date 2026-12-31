import logging
from typing import Callable

from dbus_fast import Message
from dbus_fast.constants import MessageType

logger = logging.getLogger(__name__)

FRONTEND_BUS_NAME = "org.freedesktop.portal.Desktop"
DBUS_NAME = "org.freedesktop.DBus"
DBUS_PATH = "/org/freedesktop/DBus"


class Frontend:
    """Keeps track of which bus connection is xdg-desktop-portal."""

    def __init__(self, bus):
        self.bus = bus
        # Unique bus name, or None if xdg-desktop-portal isn't running
        self.owner: str | None = None
        self.on_change: Callable[[], None] | None = None
        self._changed = False

    async def watch(self):
        """Start tracking. Call before requesting our bus name, so that the owner is known when calls arrive."""
        self.bus.add_message_handler(self._on_message)
        reply = await self._call_daemon(
            "AddMatch",
            f"type='signal',sender='{DBUS_NAME}',path='{DBUS_PATH}',interface='{DBUS_NAME}',"
            f"member='NameOwnerChanged',arg0='{FRONTEND_BUS_NAME}'",
        )
        if reply.message_type != MessageType.METHOD_RETURN:
            logger.error("Can't watch %s: %s", FRONTEND_BUS_NAME, reply.error_name)

        reply = await self._call_daemon("GetNameOwner", FRONTEND_BUS_NAME)
        # An error means that it isn't running. If the owner changed while we
        # waited, the signal is newer than this reply.
        if reply.message_type == MessageType.METHOD_RETURN and not self._changed:
            self.owner = reply.body[0]
        logger.debug("%s is owned by %s", FRONTEND_BUS_NAME, self.owner)

    async def _call_daemon(self, member: str, arg: str) -> Message:
        return await self.bus.call(Message(
            destination=DBUS_NAME,
            path=DBUS_PATH,
            interface=DBUS_NAME,
            member=member,
            signature="s",
            body=[arg],
        ))

    def _on_message(self, msg: Message):
        # The bus sets the sender, so other clients can't fake this signal
        if (msg.message_type != MessageType.SIGNAL or msg.sender != DBUS_NAME
                or msg.member != "NameOwnerChanged" or msg.body[0] != FRONTEND_BUS_NAME):
            return
        self._changed = True
        self.owner = msg.body[2] or None
        logger.debug("%s is now owned by %s", FRONTEND_BUS_NAME, self.owner)
        if self.on_change is not None:
            self.on_change()
