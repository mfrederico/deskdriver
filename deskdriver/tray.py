"""Tray icon in GNOME's top bar: is the desk off, ready, or being driven right now.

Implements org.kde.StatusNotifierItem over D-Bus (what Ubuntu's AppIndicator extension shows), with the icon
drawn as a pixmap so no icon theme is involved: the VoidLux mark (deskdriver/icons/voidlux.png). Three looks:
  off      the mark, grey and dimmed       no portal session
  ready    the mark with a blue dot        session up, nobody driving
  driving  the mark with an orange dot that pulses   an agent holds the lease or just sent input
VoidLux Link (deskdriver/link.py), when this computer has one, is a second dot at the upper left: green connected and
waiting for a build, purple pulsing while it builds (the label beside the icon then names the game), red when VoidLux cannot
be reached, amber while it starts, none when it is stopped. Its own lines in the menu start and stop it, open the game it builds
in the Studio, and show its log.
The tooltip names the agent and its note; a click opens the status page.
"""
import logging
import os
import subprocess
import threading
import time

import dbus
import dbus.service
from PIL import Image, ImageDraw

log = logging.getLogger("desk.tray")

SNI = "org.kde.StatusNotifierItem"
WATCHER = "org.kde.StatusNotifierWatcher"
PATH = "/StatusNotifierItem"
SIZE = 24
GUIDE = "DRIVING · xxxxxxxxxxxxxxxx"   # the widest label, so the panel reserves the room once

COLORS = {"off": (110, 110, 118), "ready": (79, 140, 255), "driving": (255, 159, 67)}
LINK_COLORS = {"waiting": (64, 200, 120), "running": (64, 200, 120), "building": (197, 138, 255), "offline": (255, 72, 88),
               "starting": (255, 200, 60)}


MARK = os.path.join(os.path.dirname(__file__), "icons", "voidlux.png")
_mark = None


def _pixmap(state: str, pulse: bool, link: str | None = None, blink: bool | None = None) -> list:
    """An ARGB32 (network byte order) pixmap of the VoidLux mark and the state's dot, as the SNI spec wants: [(w, h, bytes)]."""
    global _mark
    s = SIZE * 4  # draw big, shrink for smooth edges
    if _mark is None:
        _mark = Image.open(MARK).convert("RGBA").resize((s, s), Image.LANCZOS)
    im = _mark.copy()
    if state == "off":  # grey and dimmed: no session
        grey = im.convert("LA").convert("RGBA")
        grey.putalpha(im.getchannel("A").point(lambda a: a * 45 // 100))
        im = grey
    else:  # a dot at the lower right: blue ready, orange driving (bigger and lighter on the pulse)
        d = ImageDraw.Draw(im)
        k = s / 64
        r = (13 if state == "driving" and pulse else 10) * k
        cx, cy = 50 * k, 50 * k
        fill = (255, 220, 120, 255) if state == "driving" and pulse else COLORS[state] + (255,)
        d.ellipse((cx - r - 2 * k, cy - r - 2 * k, cx + r + 2 * k, cy + r + 2 * k), fill=(8, 10, 16, 255))
        d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=fill)
    if link in LINK_COLORS:  # VoidLux Link: a dot at the upper left; it blinks (bright and big, then dim) while the builder works
        d = ImageDraw.Draw(im)
        k = s / 64
        r = (12 if blink else 9) * k
        cx, cy = 13 * k, 13 * k
        c = LINK_COLORS[link]
        fill = (tuple(min(255, v + 70) for v in c) + (255,)) if blink else (tuple(v * 2 // 5 for v in c) + (255,)) if blink is False else c + (255,)
        d.ellipse((cx - r - 2 * k, cy - r - 2 * k, cx + r + 2 * k, cy + r + 2 * k), fill=(8, 10, 16, 255))
        d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=fill)
    im = im.resize((SIZE, SIZE), Image.LANCZOS)
    rgba = im.tobytes()
    argb = bytearray()
    for i in range(0, len(rgba), 4):
        r, g, b, a = rgba[i], rgba[i + 1], rgba[i + 2], rgba[i + 3]
        argb += bytes((a, r, g, b))
    return [(dbus.Int32(SIZE), dbus.Int32(SIZE), dbus.ByteArray(bytes(argb)))]


MENU = "com.canonical.dbusmenu"
MENU_PATH = "/MenuBar"
ID_STATUS, ID_OPEN, ID_PAUSE, ID_SEP, ID_QUIT, ID_RECONNECT = 1, 2, 3, 4, 5, 6
ID_LINK_STATUS, ID_LINK_TOGGLE, ID_LINK_OPEN, ID_LINK_LOG, ID_SEP2 = 7, 8, 9, 10, 11


class Menu(dbus.service.Object):
    """The tray icon's right-click menu: status line, open the status page, pause agents, reconnect the screen, quit."""

    def __init__(self, bus, tray):
        super().__init__(bus, MENU_PATH)
        self.tray = tray
        self.revision = 1

    def _props(self, i):
        if i == ID_STATUS:
            return {"label": self.tray.status_label, "enabled": False}
        if i == ID_OPEN:
            return {"label": "Open status page"}
        if i == ID_PAUSE:
            return {"label": "Pause agents", "toggle-type": "checkmark",
                    "toggle-state": 1 if self.tray.desk.paused else 0}
        if i == ID_RECONNECT:
            return {"label": "Reconnect screen" if self.tray.desk.state() == "ready" else "Reconnect screen (desk off)"}
        if i in (ID_SEP, ID_SEP2):
            return {"type": "separator"}
        if i == ID_LINK_STATUS:
            return {"label": self.tray.link_label, "enabled": False}
        if i == ID_LINK_TOGGLE:
            return {"label": "Stop VoidLux Link" if self.tray.link_running() else "Start VoidLux Link"}
        if i == ID_LINK_OPEN:
            ln = self.tray.link_summary()
            return {"label": f"Open {ln['game']} in the Studio" if ln and ln.get("game") else "Open VoidLux Link page"}
        if i == ID_LINK_LOG:
            return {"label": "Show VoidLux Link log"}
        if i == ID_QUIT:
            return {"label": "Quit deskdriver"}
        return {"children-display": "submenu"}

    @staticmethod
    def _dict(d):
        out = dbus.Dictionary(signature="sv")
        for k, v in d.items():
            out[k] = dbus.Int32(v) if isinstance(v, int) and not isinstance(v, bool) else (
                dbus.Boolean(v) if isinstance(v, bool) else dbus.String(v))
        return out

    def _node(self, i, depth):
        link = [ID_LINK_STATUS, ID_LINK_TOGGLE, ID_LINK_OPEN, ID_LINK_LOG, ID_SEP2] if self.tray.has_link() else []
        kids = link + [ID_STATUS, ID_OPEN, ID_PAUSE, ID_RECONNECT, ID_SEP, ID_QUIT] if i == 0 and depth != 0 else []
        children = dbus.Array([self._node(k, depth - 1) for k in kids], signature="v")
        return dbus.Struct((dbus.Int32(i), self._dict(self._props(i)), children), signature="ia{sv}av", variant_level=1)

    @dbus.service.method(MENU, in_signature="iias", out_signature="u(ia{sv}av)")
    def GetLayout(self, parent, depth, names):
        return dbus.UInt32(self.revision), self._node(int(parent), int(depth))

    @dbus.service.method(MENU, in_signature="aias", out_signature="a(ia{sv})")
    def GetGroupProperties(self, ids, names):
        return dbus.Array([dbus.Struct((dbus.Int32(i), self._dict(self._props(int(i)))), signature="ia{sv}")
                           for i in ids], signature="(ia{sv})")

    @dbus.service.method(MENU, in_signature="is", out_signature="v")
    def GetProperty(self, i, name):
        return self._dict(self._props(int(i))).get(name, dbus.String(""))

    @dbus.service.method(MENU, in_signature="isvu")
    def Event(self, i, event, data, ts):
        if str(event) == "clicked":
            self.tray.menu_clicked(int(i))

    @dbus.service.method(MENU, in_signature="a(isvu)", out_signature="ai")
    def EventGroup(self, events):
        for i, event, data, ts in events:
            if str(event) == "clicked":
                self.tray.menu_clicked(int(i))
        return dbus.Array([], signature="i")

    @dbus.service.method(MENU, in_signature="i", out_signature="b")
    def AboutToShow(self, i):
        return False

    @dbus.service.method(MENU, in_signature="ai", out_signature="aiai")
    def AboutToShowGroup(self, ids):
        return dbus.Array([], signature="i"), dbus.Array([], signature="i")

    @dbus.service.method(dbus.PROPERTIES_IFACE, in_signature="ss", out_signature="v")
    def Get(self, iface, prop):
        return self.GetAll(iface).get(prop, dbus.String(""))   # an optional property we do not set (IconAccessibleDesc...)

    @dbus.service.method(dbus.PROPERTIES_IFACE, in_signature="s", out_signature="a{sv}")
    def GetAll(self, iface):
        return dbus.Dictionary({"Version": dbus.UInt32(3), "TextDirection": dbus.String("ltr"),
                                "Status": dbus.String("normal"), "IconThemePath": dbus.Array([], signature="s")},
                               signature="sv")

    @dbus.service.signal(MENU, signature="ui")
    def LayoutUpdated(self, revision, parent):
        pass

    @dbus.service.signal(MENU, signature="a(ia{sv})a(ias)")
    def ItemsPropertiesUpdated(self, updated, removed):
        pass

    def refresh(self):
        self.revision += 1
        self.LayoutUpdated(dbus.UInt32(self.revision), dbus.Int32(0))


class Item(dbus.service.Object):
    def __init__(self, bus, on_activate):
        super().__init__(bus, PATH)
        self.state = "off"
        self.pulse = False
        self.tip = "deskdriver: off"
        self.label = "DESK OFF"
        self.link = None
        self.blink = None
        self.on_activate = on_activate

    # -- properties ------------------------------------------------------------------------------
    @dbus.service.method(dbus.PROPERTIES_IFACE, in_signature="ss", out_signature="v")
    def Get(self, iface, prop):
        return self.GetAll(iface).get(prop, dbus.String(""))   # an optional property we do not set (IconAccessibleDesc...)

    @dbus.service.method(dbus.PROPERTIES_IFACE, in_signature="s", out_signature="a{sv}")
    def GetAll(self, iface):
        pix = dbus.Array(_pixmap(self.state, self.pulse, self.link, self.blink), signature="(iiay)")
        return dbus.Dictionary({
            "Category": dbus.String("ApplicationStatus"),
            "Id": dbus.String("deskdriver"),
            "Title": dbus.String("deskdriver"),
            "Status": dbus.String("NeedsAttention" if self.state == "driving" or self.link == "building" else "Active"),
            "WindowId": dbus.Int32(0),
            "IconName": dbus.String(""),
            "IconPixmap": pix,
            "OverlayIconName": dbus.String(""),
            "OverlayIconPixmap": dbus.Array([], signature="(iiay)"),
            "AttentionIconName": dbus.String(""),
            "AttentionIconPixmap": pix,
            "AttentionMovieName": dbus.String(""),
            "ToolTip": dbus.Struct((dbus.String(""), dbus.Array([], signature="(iiay)"),
                                    dbus.String("deskdriver"), dbus.String(self.tip)), signature="sa(iiay)ss"),
            "ItemIsMenu": dbus.Boolean(False),
            "Menu": dbus.ObjectPath(MENU_PATH),
            "XAyatanaLabel": dbus.String(self.label),
            "XAyatanaLabelGuide": dbus.String(GUIDE),
        }, signature="sv")

    # -- methods the host calls --------------------------------------------------------------------
    @dbus.service.method(SNI, in_signature="ii")
    def Activate(self, x, y):
        self.on_activate()

    @dbus.service.method(SNI, in_signature="ii")
    def SecondaryActivate(self, x, y):
        self.on_activate()

    @dbus.service.method(SNI, in_signature="ii")
    def ContextMenu(self, x, y):
        self.on_activate()

    @dbus.service.method(SNI, in_signature="is")
    def Scroll(self, delta, orientation):
        pass

    # -- signals ---------------------------------------------------------------------------------
    @dbus.service.signal(SNI)
    def NewIcon(self):
        pass

    @dbus.service.signal(SNI)
    def NewAttentionIcon(self):
        pass

    @dbus.service.signal(SNI, signature="s")
    def NewStatus(self, status):
        pass

    @dbus.service.signal(SNI)
    def NewToolTip(self):
        pass

    @dbus.service.signal(SNI, signature="ss")
    def XAyatanaNewLabel(self, label, guide):
        pass


class Tray:
    """Watches the desk twice a second and keeps the tray icon honest."""

    def __init__(self, desk, idle_after: float = 2.0):
        self.desk = desk
        self.idle_after = idle_after
        self.item = None
        self.menu = None
        self.last = None
        self.status_label = "deskdriver: starting"
        self.link_label = "VoidLux Link"
        threading.Thread(target=self._loop, name="tray", daemon=True).start()

    def _register(self):
        bus = self.desk.portal.ui_bus()   # not the portal's: a reconnect drops that one
        self.menu = Menu(bus, self)
        self.item = Item(bus, self._open)
        bus.get_object(WATCHER, "/StatusNotifierWatcher").RegisterStatusNotifierItem(
            bus.get_unique_name(), dbus_interface=WATCHER)
        log.info("tray icon registered")

    @staticmethod
    def _open():
        from .auth import owner_key  # the page sets its key cookie from ?k= and drops it from the address (deskdriver/auth.py)
        subprocess.Popen(["xdg-open", "http://127.0.0.1:7777/?k=" + owner_key()], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # -- VoidLux Link -------------------------------------------------------------------------------
    def has_link(self) -> bool:
        return getattr(self.desk, "links", None) is not None and bool(self.desk.links.links)

    def link_summary(self):
        return self.desk.links.summary() if self.has_link() else None

    def link_running(self) -> bool:
        return self.has_link() and self.desk.links.running()

    @staticmethod
    def _link_text(ln) -> str:
        if not ln:
            return ""
        host = (ln.get("server") or "").split("://")[-1].rstrip("/") or ln["name"]
        st = ln["state"]
        if st == "building":
            act = (ln.get("act") or {}).get("what") if ln.get("working") else ""
            return f"VoidLux Link: building {ln.get('game')}" + (f" ({ln['label']})" if ln.get("label") else "") + (f" · {act}" if act else "")
        if st in ("waiting", "running"):
            return f"VoidLux Link: connected to {host}, waiting for a build"
        if st == "offline":
            return f"VoidLux Link: cannot reach {host}" + (f" ({ln['error'][:60]})" if ln.get("error") else "")
        if st == "starting":
            return f"VoidLux Link: starting ({host})"
        return "VoidLux Link: stopped" + (f": {ln['error'][:70]}" if ln.get("error") else "")

    def _xdg(self, target: str):
        subprocess.Popen(["xdg-open", target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def menu_clicked(self, i):
        if i == ID_LINK_TOGGLE and self.has_link():
            if self.link_running():
                log.info("VoidLux Link stopped from the tray")
                threading.Thread(target=self.desk.links.stop_all, daemon=True).start()
            else:
                log.info("VoidLux Link started from the tray")
                self.desk.links.start_all()
            return
        if i == ID_LINK_OPEN:
            ln = self.link_summary()
            if ln and ln.get("server"):
                self._xdg(ln["server"].rstrip("/") + (f"/studio/open/{ln['game']}" if ln.get("game") else "/link"))
            return
        if i == ID_LINK_LOG:  # deskd's page: the log when deskd runs it, or where the output is when it does not
            from .auth import owner_key
            self._xdg("http://127.0.0.1:7777/linklog?k=" + owner_key())
            return
        if i == ID_OPEN:
            self._open()
        elif i == ID_PAUSE:
            self.desk.paused = not self.desk.paused
            log.info("agents %s from the tray", "paused" if self.desk.paused else "resumed")
            self.menu.refresh()
        elif i == ID_RECONNECT:
            log.info("reconnect from the tray")
            threading.Thread(target=self.desk._reconnect, daemon=True).start()
        elif i == ID_QUIT:
            log.info("quit from the tray")
            threading.Thread(target=self.desk.quit, daemon=True).start()

    def _state(self) -> tuple[str, str, str]:
        """(state, tooltip, label beside the icon)"""
        if self.desk.state() != "ready":
            return "off", f"deskdriver: {self.desk.state()}", "DESK OFF"
        lease = self.desk._lease_info()
        recent = (time.time() - self.desk.last_step_ts) < self.idle_after
        if lease:
            who = str(lease["agent"])[:16]
            return "driving", f"driving: {lease['agent']}" + (f" · {lease['note']}" if lease.get("note") else ""), f"DRIVING · {who}"
        if recent:
            return "driving", "driving", "DRIVING"
        return "ready", f"deskdriver: ready · {self.desk.steps_done} steps", "desk ready"

    def _loop(self):
        while True:
            try:
                if self.item is None:
                    self.desk.portal.ui_bus()
                    self.desk.portal.call(self._register)
                else:
                    state, tip, label = self._state()
                    if self.desk.paused:
                        state, label = "off", "PAUSED"
                        tip = "deskdriver: agents paused from the tray"
                    ln = self.link_summary()
                    link = ln["state"] if ln else None
                    link_text = self._link_text(ln)
                    working = bool(ln and ln.get("working"))
                    if link == "building" and state != "driving" and not self.desk.paused:
                        what = str((ln.get("act") or {}).get("what") or "") if working else ""
                        label = f"BUILDING · {what[:16]}" if what else f"BUILDING · {str(ln.get('game') or '')[:16]}"
                    desk_tip = tip
                    if link_text:
                        tip = link_text + "\n" + tip
                    pulse = (not self.item.pulse) if state == "driving" or working else False
                    blink = pulse if working else None   # the link's dot blinks only while the builder works
                    key = (state, tip, pulse, label, link, blink)
                    if key != self.last:
                        if self.status_label != desk_tip or self.link_label != (link_text or "VoidLux Link"):
                            self.status_label = desk_tip
                            self.link_label = link_text or "VoidLux Link"
                            self.desk.portal.call(self.menu.refresh, timeout=5)
                        def push():
                            changed_state = self.item.state != state
                            changed_label = self.item.label != label
                            changed_state = changed_state or self.item.link != link
                            self.item.state, self.item.pulse, self.item.tip, self.item.label, self.item.link = state, pulse, tip, label, link
                            self.item.blink = blink
                            self.item.NewIcon()
                            self.item.NewAttentionIcon()
                            self.item.NewToolTip()
                            if changed_label:
                                self.item.XAyatanaNewLabel(label, GUIDE)
                            if changed_state:
                                self.item.NewStatus("NeedsAttention" if state == "driving" or link == "building" else "Active")
                        self.desk.portal.call(push, timeout=5)
                        self.last = key
            except Exception as e:  # noqa: BLE001
                log.debug("tray: %s", e)
            time.sleep(0.5)
