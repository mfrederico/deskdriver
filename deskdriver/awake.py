"""Keep the desktop from going idle while an agent holds the input lease.

GNOME ends every screen share when the screen locks, and the portal will not start a new one until it is unlocked,
so an unattended bot goes blind (and its character dies standing there). While a lease is held, deskd asks the
session manager not to go idle, the way a video player does; when the lease ends it lets go and the desktop locks
on its usual schedule again. A manual lock (Super+L) still ends the share. Off with DESK_KEEP_AWAKE=0.
"""
import logging
import threading

log = logging.getLogger("desk.awake")

INHIBIT_IDLE = 8          # org.gnome.SessionManager flag: "inhibit the session being marked as idle"


class KeepAwake:
    def __init__(self, app_id: str = "deskdriver"):
        self.app_id = app_id
        self.cookie: int | None = None
        self.bus = None
        self.lock = threading.Lock()
        self.reason = ""
        self.error: str | None = None

    def _sm(self):
        import dbus
        if self.bus is None:
            # a private connection: the inhibitor lives as long as the connection that asked for it
            self.bus = dbus.SessionBus(private=True)
        return dbus.Interface(self.bus.get_object("org.gnome.SessionManager", "/org/gnome/SessionManager"),
                              "org.gnome.SessionManager")

    def hold(self, reason: str):
        with self.lock:
            if self.cookie is not None:
                return
            try:
                self.cookie = int(self._sm().Inhibit(self.app_id, 0, reason, INHIBIT_IDLE))
                self.reason, self.error = reason, None
                log.info("keeping the desktop awake: %s", reason)
            except Exception as e:  # noqa: BLE001 -- not GNOME, or no session manager: carry on without
                self.error = str(e)
                log.warning("cannot keep the desktop awake: %s", e)

    def let_go(self):
        with self.lock:
            if self.cookie is None:
                return
            try:
                self._sm().Uninhibit(self.cookie)
            except Exception as e:  # noqa: BLE001
                log.warning("uninhibit failed: %s", e)
            self.cookie = None
            log.info("desktop may idle again")

    @property
    def held(self) -> bool:
        return self.cookie is not None
