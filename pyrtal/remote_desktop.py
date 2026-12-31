import logging
import re
import time
from dbus_fast import DBusError, ErrorType, Message, Variant
from dbus_fast.service import ServiceInterface, method, dbus_property
from dbus_fast.constants import MessageType, PropertyAccess

from .access import AccessDialogs
from .frontend import Frontend
from .session import XdpSession
from .virtual_keyboard import VirtualKeyboard, WL_KEYBOARD_KEY_STATE_PRESSED

logger = logging.getLogger(__name__)

DEVICE_KEYBOARD = 1

# After a permission dialog interrupts a session's typing, how long the session
# has to stop sending key presses before it can type again, in seconds
INTERRUPTED_QUIET_TIME = 1.0

# After the user denies an application, how long to deny it without asking, in seconds
DENIED_QUIET_TIME = 30.0

# Looser than the Flatpak rules, because applications outside a sandbox can have
# an ID without a dot, such as "firefox"
APP_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+)*")
APP_ID_MAX_LENGTH = 255


def _is_valid_app_id(app_id: str) -> bool:
    return len(app_id) <= APP_ID_MAX_LENGTH and APP_ID_PATTERN.fullmatch(app_id) is not None


def _requester(app_id: str, session_handle: str) -> tuple[str, str]:
    """Identify an application, to limit how often it can ask the user.

    Many applications outside a sandbox have no ID. They're told apart by their bus
    connection, so that denying one doesn't deny them all. An application can get
    around that by reconnecting, but a sandboxed one always has an ID.
    """
    if app_id:
        return "app", app_id
    # xdg-desktop-portal's handles end in session/SENDER/TOKEN
    _, found, rest = session_handle.partition("/session/")
    return "connection", rest.split("/")[0] if found else session_handle


class RemoteDesktopSession(XdpSession):
    def __init__(self, bus, path: str, app_id: str, on_close):
        super().__init__(bus, path, app_id, on_close)
        self.devices = DEVICE_KEYBOARD
        # Whether the user allowed this session to type
        self.allowed = False
        # Handle of the Start request that is waiting for the user
        self.request: str | None = None


class RemoteDesktop(ServiceInterface):
    interface = "org.freedesktop.impl.portal.RemoteDesktop"

    def __init__(self, bus, dialogs: AccessDialogs, frontend: Frontend, path: str, layout: str = "us"):
        super().__init__(self.interface)
        self.bus = bus
        self._layout = layout
        self._vkbd = VirtualKeyboard()
        # Open sessions by handle
        self._sessions: dict[str, RemoteDesktopSession] = {}
        self._dialogs = dialogs
        self._dialogs.on_open = self._vkbd.release_all
        # Sessions interrupted by a dialog, and when each last tried to press a key
        self._interrupted: dict[str, float] = {}
        # Applications with a request that is waiting for the user, see _requester()
        self._pending: set[tuple[str, str]] = set()
        # When the user last denied each application
        self._denied: dict[tuple[str, str], float] = {}
        self._path = path
        self._frontend = frontend
        self._frontend.on_change.append(self._close_all_sessions)
        self.bus.add_message_handler(self._check_caller)
        logger.info("Portal created with layout '%s'", layout)

    def _check_caller(self, msg: Message):
        """Refuse calls that don't come from xdg-desktop-portal.

        It checks that applications only use their own sessions. A direct call
        would skip that.
        """
        if msg.message_type != MessageType.METHOD_CALL or msg.path != self._path:
            return
        # The interface is optional in a call. Without one, dbus-fast looks for
        # the method in every interface, including this one.
        if msg.interface is not None and msg.interface != self.interface:
            return
        if self._frontend.owner is None or msg.sender != self._frontend.owner:
            logger.warning("Refusing %s call from %s, which isn't xdg-desktop-portal", msg.member, msg.sender)
            raise DBusError(ErrorType.ACCESS_DENIED, "Only xdg-desktop-portal may call this")

    def _session_closed(self, session: RemoteDesktopSession):
        if self._sessions.get(session.path) is not session:
            return
        del self._sessions[session.path]
        self._interrupted.pop(session.path, None)
        if session.request is not None:
            self._dialogs.close(session.request)
        if session.allowed:
            # The session can't release its keys any more
            self._vkbd.release_all()
            if not any(s.allowed for s in self._sessions.values()):
                logger.info("Last allowed session closed, disconnecting the virtual keyboard")
                self._vkbd.disconnect()

    def _close_all_sessions(self):
        """Close the sessions of an xdg-desktop-portal that is gone and can't close them itself."""
        for session in list(self._sessions.values()):
            session.Close()

    @dbus_property(access=PropertyAccess.READ)
    def version(self) -> 'u':
        return 1

    @dbus_property(access=PropertyAccess.READ)
    def AvailableDeviceTypes(self) -> 'u':
        return DEVICE_KEYBOARD

    @method()
    def CreateSession(self, handle: 'o', session_handle: 'o', app_id: 's', options: 'a{sv}') -> 'ua{sv}':
        logger.debug("CreateSession(handle=%s, session_handle=%s, app_id=%s, options=%s", handle, session_handle, app_id, options)
        session = RemoteDesktopSession(self.bus, session_handle, app_id, lambda: self._session_closed(session))
        self.bus.export(session_handle, session)
        self._sessions[session_handle] = session
        return [0, {}]

    @method()
    def SelectDevices(self, handle: 'o', session_handle: 'o', app_id: 's', options: 'a{sv}') -> 'ua{sv}':
        logger.debug("SelectDevices(handle=%s, session_handle=%s, app_id=%s, options=%s)", handle, session_handle, app_id, options)
        session = self._sessions.get(session_handle)
        if session is None:
            logger.warning("SelectDevices for unknown session %s", session_handle)
            return [2, {}]

        types_variant = options.get('types')
        requested = types_variant.value if types_variant else DEVICE_KEYBOARD
        session.devices = requested & DEVICE_KEYBOARD
        return [0, {'devices': Variant('u', session.devices)}]

    def _recently_denied(self, requester: tuple[str, str]) -> bool:
        denied = self._denied.get(requester)
        return denied is not None and time.monotonic() - denied < DENIED_QUIET_TIME

    def _record_denial(self, requester: tuple[str, str]):
        # Drop the expired ones, so that they don't pile up
        self._denied = {r: t for r, t in self._denied.items() if self._recently_denied(r)}
        self._denied[requester] = time.monotonic()

    async def _ask_user(self, handle: str, app_id: str, parent_window: str, requester: tuple[str, str]) -> int:
        """Ask the user to allow keyboard input. Returns a portal response code.

        Anything but an explicit allow is a denial.
        """
        name = app_id or "An unidentified application"
        body = "It will be able to type into whichever window has focus."
        if app_id:
            # xdg-desktop-portal doesn't tell us whether it verified the ID
            body += ("\n\nThe name is only verified for sandboxed applications, such as Flatpaks. "
                     "Any other application can use a false one.")

        try:
            reply, cancelled = await self._dialogs.show([
                handle,
                app_id,
                parent_window,
                "Allow keyboard control?",
                f"{name} wants to type into other windows.",
                body,
                {
                    "grant_label": Variant("s", "Allow"),
                    "deny_label": Variant("s", "Deny"),
                },
            ])
        except Exception:
            logger.exception("Permission dialog failed, denying keyboard input")
            return 1

        if cancelled:
            logger.info("Request cancelled for app_id '%s'", app_id)
            if reply is not None:
                # Otherwise an application could keep opening dialogs by cancelling each one
                self._record_denial(requester)
            return 2

        if reply.message_type != MessageType.METHOD_RETURN:
            logger.error("Permission dialog unavailable (is xdg-desktop-portal-gtk installed?), denying keyboard input: %s",
                         reply.error_name)
            return 1

        if reply.body[0] != 0:
            logger.info("Keyboard input not allowed for app_id '%s'", app_id)
            self._record_denial(requester)
            return 1

        return 0

    @method()
    async def Start(self, handle: 'o', session_handle: 'o', app_id: 's', parent_window: 's', options: 'a{sv}') -> 'ua{sv}':
        logger.debug("Start(handle=%s, session_handle=%s, app_id=%s, parent_window=%s, options=%s)", handle, session_handle, app_id, parent_window, options)

        session = self._sessions.get(session_handle)
        if session is None:
            logger.warning("Start for unknown session %s", session_handle)
            return [2, {}]

        if app_id and not _is_valid_app_id(app_id):
            # It could contain sentences of its own, made to look like part of the dialog
            logger.warning("Treating application with invalid app_id %r as unidentified", app_id)
            app_id = ""

        requester = _requester(app_id, session_handle)
        if requester in self._pending:
            # xdg-desktop-portal closes the session. If the pending request is for
            # the same session, that ends too.
            logger.warning("Refusing request from %s '%s', which already has one pending", *requester)
            return [2, {}]
        if self._recently_denied(requester):
            logger.warning("Denying %s '%s' without asking, because it was denied less than %d seconds ago",
                           *requester, DENIED_QUIET_TIME)
            return [1, {}]

        self._pending.add(requester)
        session.request = handle
        try:
            response = await self._ask_user(handle, app_id, parent_window, requester)
        finally:
            session.request = None
            self._pending.discard(requester)
        if response != 0:
            return [response, {}]

        # The user may have chosen "Allow" just before the dialog was closed with its
        # session. Nothing would disconnect the keyboard again then.
        if self._sessions.get(session_handle) is not session:
            logger.info("Session closed while the permission dialog was open")
            return [2, {}]

        if not self._vkbd.connect(self._layout):
            logger.error("Virtual keyboard unavailable, can't start remote desktop session")
            return [2, {}]

        session.allowed = True
        return [0, {'devices': Variant('u', session.devices)}]

    @method()
    def NotifyPointerMotion(self, session_handle: 'o', options: 'a{sv}', dx: 'd', dy: 'd'):
        logger.debug("NotifyPointerMotion")

    @method()
    def NotifyPointerMotionAbsolute(self, session_handle: 'o', options: 'a{sv}', stream: 'u', x: 'd', y: 'd'):
        logger.debug("NotifyPointerMotionAbsolute")

    @method()
    def NotifyPointerButton(self, session_handle: 'o', options: 'a{sv}', button: 'i', state: 'u'):
        logger.debug("NotifyPointerButton")

    @method()
    def NotifyPointerAxis(self, session_handle: 'o', options: 'a{sv}', dx: 'd', dy: 'd'):
        logger.debug("NotifyPointerAxis")

    @method()
    def NotifyPointerAxisDiscrete(self, session_handle: 'o', options: 'a{sv}', axis: 'u', steps: 'i'):
        logger.debug("NotifyPointerAxisDiscrete")

    @method()
    def NotifyKeyboardKeycode(self, session_handle: 'o', options: 'a{sv}', keycode: 'i', state: 'u'):
        logger.debug("NotifyKeyboardKeycode")

    def _typing_paused(self, session_handle: str) -> bool:
        """Whether to drop a key press because of a permission dialog.

        A session that was typing when the dialog opened stays paused until it has
        been quiet for a while. Otherwise the rest of what it was typing, perhaps
        a password, would go into whichever window has focus after the dialog.
        """
        now = time.monotonic()
        last_press = self._interrupted.get(session_handle)
        if not self._dialogs.is_open:
            if last_press is None:
                return False
            if now - last_press >= INTERRUPTED_QUIET_TIME:
                del self._interrupted[session_handle]
                return False
        if last_press is None:
            logger.warning("Ignoring key presses from %s because of a permission dialog", session_handle)
        self._interrupted[session_handle] = now
        return True

    @method()
    def NotifyKeyboardKeysym(self, session_handle: 'o', options: 'a{sv}', keysym: 'i', state: 'u'):
        logger.debug("NotifyKeyboardKeysym(session_handle=%s, options=%s, keysym=%s, state=%s)", session_handle, options, keysym, state)
        session = self._sessions.get(session_handle)
        if session is None or not session.allowed:
            logger.warning("Ignoring key from %s, which the user hasn't allowed", session_handle)
            return
        if state == WL_KEYBOARD_KEY_STATE_PRESSED and self._typing_paused(session_handle):
            return
        self._vkbd.send_keysym(keysym & 0xFFFFFFFF, state)

    @method()
    def NotifyTouchDown(self, session_handle: 'o', options: 'a{sv}', stream: 'u', slot: 'u', x: 'd', y: 'd'):
        logger.debug("NotifyTouchDown")

    @method()
    def NotifyTouchMotion(self, session_handle: 'o', options: 'a{sv}', stream: 'u', slot: 'u', x: 'd', y: 'd'):
        logger.debug("NotifyTouchMotion")

    @method()
    def NotifyTouchUp(self, session_handle: 'o', options: 'a{sv}', slot: 'u'):
        logger.debug("NotifyTouchUp")
