import logging
import time
from dbus_fast import Variant
from dbus_fast.service import ServiceInterface, method, dbus_property
from dbus_fast.constants import MessageType, PropertyAccess

from .access import AccessDialogs
from .session import XdpSession
from .virtual_keyboard import VirtualKeyboard, WL_KEYBOARD_KEY_STATE_PRESSED

logger = logging.getLogger(__name__)

DEVICE_KEYBOARD = 1

# After a permission dialog interrupts a session's typing, how long the session
# has to stop sending key presses before it can type again, in seconds
INTERRUPTED_QUIET_TIME = 1.0

class RemoteDesktop(ServiceInterface):
    interface = "org.freedesktop.impl.portal.RemoteDesktop"

    def __init__(self, bus, dialogs: AccessDialogs, layout: str = "us"):
        super().__init__(self.interface)
        self.bus = bus
        self._layout = layout
        self._vkbd = VirtualKeyboard()
        self._devices = DEVICE_KEYBOARD
        self._dialogs = dialogs
        self._dialogs.on_open = self._vkbd.release_all
        # Sessions interrupted by a dialog, and when each last tried to press a key
        self._interrupted: dict[str, float] = {}
        logger.info("Portal created with layout '%s'", layout)

    @dbus_property(access=PropertyAccess.READ)
    def version(self) -> 'u':
        return 1

    @dbus_property(access=PropertyAccess.READ)
    def AvailableDeviceTypes(self) -> 'u':
        return DEVICE_KEYBOARD

    @method()
    def CreateSession(self, handle: 'o', session_handle: 'o', app_id: 's', options: 'a{sv}') -> 'ua{sv}':
        logger.debug("CreateSession(handle=%s, session_handle=%s, app_id=%s, options=%s", handle, session_handle, app_id, options)
        session = XdpSession(self.bus, session_handle, app_id)
        self.bus.export(session_handle, session)
        return [0, {}]

    @method()
    def SelectDevices(self, handle: 'o', session_handle: 'o', app_id: 's', options: 'a{sv}') -> 'ua{sv}':
        logger.debug("SelectDevices(handle=%s, session_handle=%s, app_id=%s, options=%s)", handle, session_handle, app_id, options)
        types_variant = options.get('types')
        requested = types_variant.value if types_variant else DEVICE_KEYBOARD
        self._devices = requested & DEVICE_KEYBOARD
        return [0, {'devices': Variant('u', self._devices)}]

    async def _ask_user(self, handle: str, app_id: str, parent_window: str) -> int:
        """Ask the user to allow keyboard input. Returns a portal response code.

        Anything but an explicit allow is a denial.
        """
        name = app_id or "An unidentified application"
        try:
            reply, cancelled = await self._dialogs.show([
                handle,
                app_id,
                parent_window,
                "Allow keyboard control?",
                f"{name} wants to type into other windows.",
                "It will be able to type into whichever window has focus.",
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
            return 2

        if reply.message_type != MessageType.METHOD_RETURN:
            logger.error("Permission dialog unavailable (is xdg-desktop-portal-gtk installed?), denying keyboard input: %s",
                         reply.error_name)
            return 1

        if reply.body[0] != 0:
            logger.info("Keyboard input not allowed for app_id '%s'", app_id)
            return 1

        return 0

    @method()
    async def Start(self, handle: 'o', session_handle: 'o', app_id: 's', parent_window: 's', options: 'a{sv}') -> 'ua{sv}':
        logger.debug("Start(handle=%s, session_handle=%s, app_id=%s, parent_window=%s, options=%s)", handle, session_handle, app_id, parent_window, options)

        response = await self._ask_user(handle, app_id, parent_window)
        if response != 0:
            return [response, {}]

        if not self._vkbd.connect(self._layout):
            logger.error("Virtual keyboard unavailable, can't start remote desktop session")
            return [2, {}]

        return [0, {'devices': Variant('u', self._devices)}]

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
