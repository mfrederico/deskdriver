"""Input into a gamescope session's own X display (XTest), so a game can be driven while the user keeps the
real keyboard and mouse. Same method names as the portal's virtual devices, so the daemon can swap one for the
other. Pointer coordinates are in the nested display's root pixels (the game's resolution)."""
import logging
import os
import pathlib
import threading

from Xlib import X, display
from Xlib.ext import xtest

log = logging.getLogger("desk.xinput")

# Linux evdev button codes (as the portal takes them) -> X button numbers
BUTTONS = {"left": 1, "middle": 2, "right": 3, "back": 8, "forward": 9}


def find_gamescope_display() -> str | None:
    """The X display whose root holds a Steam game window (WM_CLASS steam_app_*), skipping the desktop's own."""
    own = os.environ.get("DISPLAY", ":0")
    for sock in sorted(pathlib.Path("/tmp/.X11-unix").glob("X*")):
        name = ":" + sock.name[1:]
        if name == own:
            continue
        try:
            d = display.Display(name)
        except Exception:  # noqa: BLE001
            continue
        try:
            for w in d.screen().root.query_tree().children:
                try:
                    cls = w.get_wm_class() or ()
                except Exception:  # noqa: BLE001
                    continue
                if any(str(c).startswith("steam_app") for c in cls):
                    return name
        finally:
            d.close()
    return None


class XInput:
    def __init__(self, name: str = "auto"):
        self.name = find_gamescope_display() if name == "auto" else name
        if not self.name:
            raise RuntimeError("no gamescope display with a Steam game found (is the game running in gamescope?)")
        self.d = display.Display(self.name)
        s = self.d.screen()
        self.size = (s.width_in_pixels, s.height_in_pixels)
        self.lock = threading.Lock()
        log.info("gamescope input on %s (%dx%d)", self.name, *self.size)

    def _fake(self, kind, detail=0, x=None, y=None):
        with self.lock:
            if x is None:
                xtest.fake_input(self.d, kind, detail)
            else:
                xtest.fake_input(self.d, kind, x=int(round(x)), y=int(round(y)))
            self.d.sync()

    def move_abs(self, x: float, y: float):
        self._fake(X.MotionNotify, x=min(max(x, 0), self.size[0] - 1), y=min(max(y, 0), self.size[1] - 1))

    def move_rel(self, dx: float, dy: float):
        with self.lock:
            p = self.d.screen().root.query_pointer()
        self.move_abs(p.root_x + dx, p.root_y + dy)

    def button(self, name: str, pressed: bool):
        b = BUTTONS.get(name)
        if b is None:
            raise ValueError(f"unknown button '{name}' (left, right, middle, back, forward)")
        self._fake(X.ButtonPress if pressed else X.ButtonRelease, b)

    def wheel_steps(self, dx: int = 0, dy: int = 0):
        """Discrete scroll: positive dy scrolls down (X buttons 4 up, 5 down, 6 left, 7 right)."""
        for n, (neg, pos) in ((dy, (4, 5)), (dx, (6, 7))):
            b = pos if n > 0 else neg
            for _ in range(abs(int(n))):
                self._fake(X.ButtonPress, b)
                self._fake(X.ButtonRelease, b)

    def wheel_smooth(self, dx: float, dy: float):
        self.wheel_steps(round(dx / 40), round(dy / 40))     # X has no smooth axis: 40 px per notch

    def keycode(self, code: int, pressed: bool):
        """An evdev keycode: Xwayland's keycodes are evdev + 8."""
        self._fake(X.KeyPress if pressed else X.KeyRelease, code + 8)

    def keysym(self, sym: int, pressed: bool):
        with self.lock:
            code = self.d.keysym_to_keycode(sym)
        if not code:
            raise ValueError(f"keysym {sym:#x} has no key on {self.name}")
        self._fake(X.KeyPress if pressed else X.KeyRelease, code)
