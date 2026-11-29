"""The loop: grab a frame, let the policy act, keep the rate, log, stop cleanly."""
import logging
import os
import signal
import time
import urllib.error

from .control import Desk
from .vision import Frames

log = logging.getLogger("reflex")


class View:
    """What a policy gets each tick: the frame, the frame grabber (for coordinate conversion), the input, the clock."""

    def __init__(self, frames: Frames, desk: Desk):
        self.frames = frames
        self.desk = desk
        self.frame = None
        self.t = 0.0
        self.tick = 0
        self.notes: dict = {}

    def to_view(self, x, y):
        return self.frames.to_view(x, y)


class Policy:
    """Subclass this. `step(view)` runs every tick; set `self.done = True` to stop the loop."""
    name = "policy"
    hz = 20.0
    scale = 0.5

    def __init__(self):
        self.done = False

    def start(self, view: View):
        pass

    def step(self, view: View):
        raise NotImplementedError

    def stop(self, view: View):
        pass

    def status(self) -> str:
        return ""


def run(policy: Policy, seconds: float = 60, base: str = "http://127.0.0.1:7777", agent: str = "reflex",
        stop_file: str | None = None, log_every: float = 2.0) -> dict:
    frames = Frames(base, policy.scale)
    desk = Desk(base, agent)
    view = View(frames, desk)
    desk.lease(ttl=max(30, seconds + 30), note=f"reflex: {policy.name}")
    stopping = {"now": False}
    signal.signal(signal.SIGINT, lambda *a: stopping.__setitem__("now", True))
    signal.signal(signal.SIGTERM, lambda *a: stopping.__setitem__("now", True))
    period = 1.0 / policy.hz
    t0 = time.time()
    ticks = 0
    late = 0
    last_log = t0
    last_lease = time.time()
    try:
        while True:                               # the screen may be down (a locked desktop): wait for it
            try:
                view.frame = frames.grab()
                break
            except (urllib.error.URLError, OSError, ValueError) as e:
                if stopping["now"] or time.time() - t0 > seconds:
                    raise
                log.warning("no frames yet (%s): waiting", e)
                time.sleep(5.0)
        view.t = 0.0
        policy.start(view)
        while not policy.done and not stopping["now"] and time.time() - t0 < seconds:
            if stop_file and os.path.exists(stop_file):
                break
            tick_start = time.time()
            try:
                view.frame = frames.grab()
            except (urllib.error.URLError, OSError, ValueError) as e:
                # the screen share dropped (a locked screen ends it; deskd 503s until it is back): wait, do not die
                if not getattr(view, "blind_since", None):
                    view.blind_since = time.time()
                    log.warning("no frames (%s): waiting for the screen to come back", e)
                    try:
                        desk.release_all()
                    except Exception:  # noqa: BLE001
                        pass
                time.sleep(2.0)
                continue
            if getattr(view, "blind_since", None):
                log.info("frames back after %.0fs", time.time() - view.blind_since)
                view.blind_since = None
                last_lease = 0.0                  # deskd may have restarted and forgotten our lease
            if time.time() - last_lease > 60.0 and not getattr(policy, "paused", False):
                # renew the lease: deskd keeps the desktop awake while one is held, and a restarted deskd has none
                last_lease = time.time()
                try:
                    desk.lease(ttl=max(120, seconds - (time.time() - t0) + 30), note=f"reflex: {policy.name}")
                except Exception as e:  # noqa: BLE001
                    log.warning("lease renewal failed: %s", e)
            view.t = tick_start - t0
            view.tick = ticks
            policy.step(view)
            ticks += 1
            spent = time.time() - tick_start
            if spent > period:
                late += 1
            else:
                time.sleep(period - spent)
            if time.time() - last_log >= log_every:
                last_log = time.time()
                log.info("t=%5.1fs tick=%d late=%d %s", view.t, ticks, late, policy.status())
    finally:
        try:
            policy.stop(view)
        finally:
            desk.release_all()
            desk.release()
    return {"seconds": round(time.time() - t0, 1), "ticks": ticks, "late": late, "hz": round(ticks / max(0.1, time.time() - t0), 1)}
