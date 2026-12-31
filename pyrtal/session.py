import logging
from typing import Callable

from dbus_fast.service import ServiceInterface, method

logger = logging.getLogger(__name__)


class XdpSession(ServiceInterface):
    interface = "org.freedesktop.impl.portal.Session"
    sessions: dict = {}

    def __init__(self, bus, path: str, app_id: str, on_close: Callable[[], None] | None = None):
        super().__init__(self.interface)
        self.bus = bus
        self.path = path
        self.app_id = app_id
        self._on_close = on_close
        self.shortcuts: dict[str, str] = {}
        logger.debug("__init__(path=%s app_id=%s)", self.path, self.app_id)

    @method()
    def Close(self):
        logger.debug("Close(): path=%s, app_id=%s", self.path, self.app_id)
        if XdpSession.sessions.get(self.app_id) is self:
            del XdpSession.sessions[self.app_id]
        try:
            self.bus.unexport(self.path, self.interface)
        except Exception:
            pass
        if self._on_close is not None:
            self._on_close()
