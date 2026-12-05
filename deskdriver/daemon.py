"""deskd: owns the virtual mouse, keyboard and screen buffer; agents drive it over local HTTP.

Coordinates: every x/y an agent sends or reads is in *view* pixels, the pixel
space of the screenshot the daemon hands out (the frame, downscaled to fit
--max-width). One space for seeing and for acting.
"""
import argparse
import base64
import hmac
from http.cookies import SimpleCookie
import json
import logging
import os
import signal
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .auth import KEY_FILE, owner_key
from .awake import KeepAwake
from .keys import MODIFIERS, char_keysym, parse_combo, KEYCODES
from .portal import Portal, PortalError
from .screen import Screen
from .indicator import Indicator
from .tray import Tray
from .link import Links

log = logging.getLogger("desk")

STATE_DIR = os.path.join(os.environ.get("XDG_STATE_HOME", os.path.expanduser("~/.local/state")), "deskdriver")


class StepError(Exception):
    def __init__(self, msg, status=400):
        super().__init__(msg)
        self.status = status


class Desk:
    def __init__(self, max_width: int, cursor: str, source: str, input_mode: str = "portal", xdisplay: str = "auto"):
        self.max_width = max_width
        self.portal_args = dict(cursor_mode=cursor, source_type=source)
        self.portal = Portal(**self.portal_args)
        self._reconnecting = threading.Lock()
        self.input_mode = input_mode
        self.xdisplay = xdisplay
        self.xinput = None                 # gamescope mode: XTest into the game's own display
        self.portal.on_closed = self._reconnect
        self.screen: Screen | None = None
        self.input_lock = threading.Lock()
        self.lease_lock = threading.RLock()
        self.lease: dict | None = None     # {agent, expires, note}
        self.pointer = (0, 0)
        self.error: str | None = None
        self.steps_done = 0
        self.last_step_ts = 0.0
        self.paused = False
        self.links = None                  # VoidLux Link (deskdriver/link.py), set by main()
        self.detections = {"t": 0, "frame": 0, "items": [], "source": None}
        # while an agent holds the lease, keep the desktop from idling into a lock (a lock ends the screen share)
        self.awake = KeepAwake() if os.environ.get("DESK_KEEP_AWAKE", "1") != "0" else None
        if self.awake:
            threading.Thread(target=self._awake_loop, name="keep-awake", daemon=True).start()

    def _awake_loop(self):
        while True:
            try:
                with self.lease_lock:
                    held = self.lease if self.lease and self.lease["expires"] > time.time() else None
                if held:
                    self.awake.hold(f"{held['agent']} is driving ({held.get('note') or 'agent'})")
                else:
                    self.awake.let_go()
            except Exception as e:  # noqa: BLE001
                log.warning("keep-awake: %s", e)
            time.sleep(5.0)

    # -- lifecycle ---------------------------------------------------------------------------
    def connect(self):
        self.error = None
        if self.screen:
            self.screen.stop()
            self.screen = None
        try:
            self.portal.open()
            fit = None
            if self.input_mode == "gamescope":
                from .xinput import XInput
                self.xinput = XInput(self.xdisplay)
                fit = self.xinput.size        # the shared window shows the game scaled: give agents game pixels
            self.screen = Screen(self.portal.pw_fd, self.portal.stream_id, fit=fit)
            if not self.screen.wait_first_frame(20):
                raise PortalError("the screen stream sent no frame" + (f": {self.screen.error}" if self.screen.error else ""))
        except Exception as e:  # noqa: BLE001
            self.error = str(e)
            log.error("connect failed: %s", e)
            raise

    def _reconnect(self):
        """The share ended (a locked screen ends it, and the portal refuses a new one until unlock): keep trying,
        every 10 s and then every 30 s. After two failures start over with a fresh portal connection, which is what
        a restarted deskd does and what worked by hand."""
        if not self._reconnecting.acquire(blocking=False):
            return                                 # already at it
        try:
            tries = 0
            while True:
                time.sleep(1 if tries == 0 else (10 if tries < 6 else 30))
                tries += 1
                try:
                    if tries > 2:
                        try:
                            self.portal.close()
                        except Exception:  # noqa: BLE001
                            pass
                        self.portal = Portal(**self.portal_args)
                        self.portal.on_closed = self._reconnect     # the portal calls it on a thread of its own
                    log.info("reconnecting (try %d)", tries)
                    self.connect()
                    log.info("reconnected after %d tries", tries)
                    return
                except Exception as e:  # noqa: BLE001
                    log.warning("reconnect try %d failed: %s", tries, e)
        finally:
            self._reconnecting.release()

    def quit(self):
        """Stop the VoidLux Links deskd started (a build sends its work back first), close the portal session and end the
        daemon (the tray's Quit, or SIGTERM)."""
        try:
            if self.links:
                self.links.stop_all(outside=False)
        except Exception as e:  # noqa: BLE001
            log.warning("stopping VoidLux Link: %s", e)
        try:
            self.portal.close()
        finally:
            time.sleep(0.3)
            os._exit(0)

    def state(self) -> str:
        if self.portal.state == "ready" and self.screen and self.screen.frame is not None:
            return "ready"
        return self.portal.state

    # -- geometry ----------------------------------------------------------------------------
    def view(self) -> tuple[int, int, float]:
        """(view_w, view_h, view/frame scale)"""
        fw, fh = self.screen.size if self.screen else (0, 0)
        if not fw:
            return 0, 0, 1.0
        k = min(1.0, self.max_width / fw)
        return round(fw * k), round(fh * k), k

    @property
    def input(self):
        """Where clicks and keys go: the portal's virtual devices, or the gamescope display."""
        return self.xinput if self.input_mode == "gamescope" and self.xinput else self.portal

    def to_logical(self, x: float, y: float) -> tuple[float, float]:
        vw, vh, _ = self.view()
        lw, lh = self.xinput.size if self.input_mode == "gamescope" and self.xinput else self.portal.logical
        if not lw or not lh:
            lw, lh = self.screen.size
        if not vw:
            raise StepError("no screen yet", 503)
        return x / vw * lw, y / vh * lh

    def status(self) -> dict:
        vw, vh, k = self.view()
        return {
            "state": self.state(), "error": self.error,
            "awake": ({"held": self.awake.held, "reason": self.awake.reason if self.awake.held else None,
                       "error": self.awake.error} if self.awake else "off"), "input": ({"mode": "gamescope", "display": self.xinput.name, "keyboard": True, "pointer": True} if self.input_mode == "gamescope" and self.xinput else {"mode": "portal", "keyboard": bool(self.portal.devices & 1), "pointer": bool(self.portal.devices & 2)}),
            "screen": {"view": [vw, vh], "frame": list(self.screen.size) if self.screen else [0, 0],
                        "logical": list(self.portal.logical), "scale": k},
            "frames": self.screen.count if self.screen else 0,
            "frame_age_ms": round((time.time() - self.screen.ts) * 1000) if self.screen and self.screen.ts else None,
            "pointer": list(self.pointer), "lease": self._lease_info(), "steps": self.steps_done,
            "clipboard": self.portal.clipboard, "paused": self.paused,
            "link": self.links.status() if self.links else [], "pairing": self.links.pairing if self.links else None,
        }

    # -- leases: who may drive the input right now --------------------------------------------
    def _lease_info(self):
        with self.lease_lock:
            if self.lease and self.lease["expires"] > time.time():
                return {"agent": self.lease["agent"], "note": self.lease.get("note"),
                        "expires_in": round(self.lease["expires"] - time.time(), 1), "ttl": self.lease.get("ttl")}
            return None

    def acquire(self, agent: str, ttl: float, note: str | None = None, wait: float = 0) -> dict:
        deadline = time.time() + wait
        while True:
            with self.lease_lock:
                now = time.time()
                if not self.lease or self.lease["expires"] <= now or self.lease["agent"] == agent:
                    self.lease = {"agent": agent, "expires": now + ttl, "note": note, "ttl": ttl}
                    return {"ok": True, "lease": self._lease_info()}
                holder = dict(self.lease)
            if time.time() >= deadline:
                raise StepError(f"input is leased to '{holder['agent']}' for another "
                                f"{holder['expires'] - time.time():.0f}s", 423)
            time.sleep(0.2)

    def release(self, agent: str):
        with self.lease_lock:
            if self.lease and self.lease["agent"] == agent:
                self.lease = None
        return {"ok": True}

    def _check_lease(self, agent: str | None):
        with self.lease_lock:
            if self.lease and self.lease["expires"] > time.time() and self.lease["agent"] != agent:
                raise StepError(f"input is leased to '{self.lease['agent']}'", 423)

    # -- steps -------------------------------------------------------------------------------
    def run_steps(self, steps: list[dict], agent: str | None) -> list[dict]:
        if self.state() != "ready":
            raise StepError(f"desk is not ready ({self.state()}): {self.error or 'waiting for the screen share'}", 503)
        if self.paused:
            raise StepError("agents are paused from the tray menu; resume there to drive again", 423)
        self._check_lease(agent)
        results = []
        with self.input_lock:
            for s in steps:
                t0 = time.time()
                r = self._step(s) or {}
                r.setdefault("ok", True)
                r["do"] = s.get("do")
                r["ms"] = round((time.time() - t0) * 1000)
                results.append(r)
                self.steps_done += 1
                self.last_step_ts = time.time()
        return results

    def _num(self, s, key, default=None):
        v = s.get(key, default)
        if v is None:
            raise StepError(f"'{s.get('do')}' needs '{key}'")
        try:
            return float(v)
        except (TypeError, ValueError):
            raise StepError(f"'{key}' must be a number") from None

    def _move(self, x, y):
        lx, ly = self.to_logical(x, y)
        self.input.move_abs(lx, ly)
        self.pointer = (round(x), round(y))

    def _click(self, button: str, count: int = 1, hold_ms: float = 25):
        for i in range(count):
            self.input.button(button, True)
            time.sleep(hold_ms / 1000)
            self.input.button(button, False)
            if i + 1 < count:
                time.sleep(0.07)

    @staticmethod
    def _typeable(ch: str) -> bool:
        return ch in "\n\t" or 0x20 <= ord(ch) < 0x7F

    def _paste(self, chunk: str):
        self.portal.set_clipboard(chunk)
        time.sleep(0.05)
        for kind, code in parse_combo("ctrl+v"):
            self.input.keycode(code, True)
        for kind, code in reversed(parse_combo("ctrl+v")):
            self.input.keycode(code, False)
        time.sleep(0.08)

    def _type_text(self, text: str, delay: float, method: str = "auto") -> dict:
        """Type what the keyboard layout can produce; paste the rest through the clipboard."""
        p = self.input
        pasted = dropped = typed = 0
        if method == "paste":
            runs = [(False, text)] if text else []
        elif method == "keys":
            runs = [(True, text)] if text else []
        else:
            runs = []
            for ch in text:
                t = self._typeable(ch)
                if runs and runs[-1][0] == t:
                    runs[-1] = (t, runs[-1][1] + ch)
                else:
                    runs.append((t, ch))
        for typeable, chunk in runs:
            if not typeable and p.clipboard:
                self._paste(chunk)
                pasted += len(chunk)
                continue
            for ch in chunk:
                if ch == "\n":
                    p.keycode(KEYCODES["enter"], True); p.keycode(KEYCODES["enter"], False)
                elif ch == "\t":
                    p.keycode(KEYCODES["tab"], True); p.keycode(KEYCODES["tab"], False)
                elif not self._typeable(ch) and method != "keys":
                    dropped += 1
                    continue
                else:
                    sym = char_keysym(ch)
                    p.keysym(sym, True)
                    p.keysym(sym, False)
                typed += 1
                if delay:
                    time.sleep(delay)
        out = {"chars": len(text), "typed": typed, "pasted": pasted}
        if dropped:
            out["dropped"] = dropped
            out["note"] = "characters the keyboard layout cannot type were dropped (no clipboard access)"
        return out

    def _step(self, s: dict) -> dict | None:
        do = (s.get("do") or "").lower()
        p = self.input
        if do in ("move", "hover"):
            self._move(self._num(s, "x"), self._num(s, "y"))
            time.sleep(0.02)
        elif do in ("click", "dblclick", "rightclick", "middleclick"):
            if "x" in s and "y" in s:
                self._move(self._num(s, "x"), self._num(s, "y"))
                time.sleep(0.03)
            button = {"rightclick": "right", "middleclick": "middle"}.get(do, s.get("button", "left"))
            count = 2 if do == "dblclick" else int(s.get("count", 1))
            mods = [m for m in (s.get("modifiers") or [])]
            held = []
            for m in mods:
                kind, code = parse_combo(m)[0]
                p.keycode(code, True) if kind == "code" else p.keysym(code, True)
                held.append((kind, code))
            try:
                self._click(button, count)
            finally:
                for kind, code in reversed(held):
                    p.keycode(code, False) if kind == "code" else p.keysym(code, False)
        elif do in ("down", "mousedown"):
            if "x" in s and "y" in s:
                self._move(self._num(s, "x"), self._num(s, "y"))
                time.sleep(0.02)
            p.button(s.get("button", "left"), True)
        elif do in ("up", "mouseup"):
            if "x" in s and "y" in s:
                self._move(self._num(s, "x"), self._num(s, "y"))
                time.sleep(0.02)
            p.button(s.get("button", "left"), False)
        elif do == "drag":
            x1, y1 = self._num(s, "x"), self._num(s, "y")
            x2, y2 = self._num(s, "to_x", s.get("toX")), self._num(s, "to_y", s.get("toY"))
            button = s.get("button", "left")
            n = max(2, int(s.get("steps", 16)))
            pause = float(s.get("step_ms", 12)) / 1000
            self._move(x1, y1)
            time.sleep(0.05)
            p.button(button, True)
            time.sleep(0.08)
            for i in range(1, n + 1):
                self._move(x1 + (x2 - x1) * i / n, y1 + (y2 - y1) * i / n)
                time.sleep(pause)
            time.sleep(0.08)
            p.button(button, False)
        elif do in ("wheel", "scroll"):
            if "x" in s and "y" in s:
                self._move(self._num(s, "x"), self._num(s, "y"))
                time.sleep(0.02)
            dx, dy = int(s.get("dx", 0)), int(s.get("dy", 0))
            if "pixels" in s:
                p.wheel_smooth(float(s.get("px", 0)), float(s["pixels"]))
            else:
                # one "step" = one notch; spread them so apps see distinct events
                for _ in range(abs(dy)):
                    p.wheel_steps(dy=1 if dy > 0 else -1)
                    time.sleep(0.015)
                for _ in range(abs(dx)):
                    p.wheel_steps(dx=1 if dx > 0 else -1)
                    time.sleep(0.015)
        elif do in ("type", "fill"):
            text = s.get("text")
            if text is None:
                raise StepError("'type' needs 'text'")
            return self._type_text(str(text), float(s.get("delay_ms", 4)) / 1000, s.get("method", "auto"))
        elif do == "paste":
            text = s.get("text")
            if text is None:
                raise StepError("'paste' needs 'text'")
            return self._type_text(str(text), 0, "paste")
        elif do in ("press", "key", "keys"):
            combos = s.get("keys") or s.get("key") or s.get("combo")
            if combos is None:
                raise StepError("'press' needs 'keys' (e.g. 'ctrl+s' or ['ctrl+a', 'delete'])")
            if isinstance(combos, str):
                combos = [combos]
            for combo in combos:
                keys = parse_combo(combo)
                for kind, code in keys:
                    p.keycode(code, True) if kind == "code" else p.keysym(code, True)
                    time.sleep(0.01)
                for kind, code in reversed(keys):
                    p.keycode(code, False) if kind == "code" else p.keysym(code, False)
                time.sleep(float(s.get("delay_ms", 30)) / 1000)
        elif do in ("keydown", "keyup"):
            combo = s.get("keys") or s.get("key")
            for kind, code in parse_combo(combo):
                p.keycode(code, do == "keydown") if kind == "code" else p.keysym(code, do == "keydown")
        elif do in ("wait", "sleep"):
            time.sleep(min(float(s.get("ms", 500)), 30000) / 1000)
        elif do == "screenshot":
            png, size = self.screen.image(self.view()[2])
            return {"png_base64": base64.b64encode(png).decode(), "size": list(size)}
        else:
            raise StepError(f"unknown step '{do}'. Steps: move hover click dblclick rightclick middleclick "
                            "down up drag wheel type paste press keydown keyup wait screenshot")
        return None

    # -- screenshots ---------------------------------------------------------------------------
    def shot(self, scale: float | None, region: tuple | None, fmt: str, quality: int, native: bool):
        if not self.screen or self.screen.frame is None:
            raise StepError(f"no screen yet ({self.state()})", 503)
        vw, vh, k = self.view()
        if native:
            k_region, k_out = 1.0, 1.0
        else:
            k_region, k_out = k, k
        if region:
            x, y, w, h = region
            # region is given in view pixels; convert to frame pixels
            region = (round(x / k_region), round(y / k_region), round(w / k_region), round(h / k_region))
        out_scale = k_out * (scale if scale else 1.0)
        data, size = self.screen.image(out_scale if not native else (scale or 1.0), region, fmt, quality)
        return data, size


OVERLAY_PAGE = """<!doctype html><meta charset=utf-8><title>deskdriver overlay</title>
<style>body{margin:0;background:#000;color:#dfe5f1;font:14px system-ui;height:100vh;display:flex;flex-direction:column}
header{padding:6px 12px;background:#141a26;display:flex;gap:16px;flex-wrap:wrap}b{color:#fff}
#wrap{position:relative;flex:1;min-height:0}#wrap img,#wrap canvas{position:absolute;inset:0;width:100%;height:100%;object-fit:contain}
.k{display:inline-block;width:10px;height:10px;margin-right:4px;border-radius:2px}</style>
<header><b id=why>waiting for a bot to post /detections</b><small id=age></small>
<span><i class=k style=background:#ff4040></i>health bar</span><span><i class=k style=background:#38e26b></i>mover</span>
<span><i class=k style=background:#ffd23f></i>probing</span><span><i class=k style=background:#ff3df0></i>target</span>
<span><i class=k style=background:#8a8fa0></i>rejected</span><span><i class=k style=background:#4fc3ff></i>heading</span></header>
<div id=wrap><img id=src src="/stream?fps=12&scale=0.5"><canvas id=ov></canvas></div>
<script>
const $=id=>document.getElementById(id),img=$('src'),cv=$('ov'),cx=cv.getContext('2d');let view=[1920,1080];
fetch('/status').then(r=>r.json()).then(s=>{if(s.screen)view=s.screen.view});
const COL={bar:'#ff4040',mover:'#38e26b',probe:'#ffd23f',target:'#ff3df0',rejected:'#8a8fa0',heading:'#4fc3ff',cursor:'#ffffff'};
async function tick(){try{const d=await (await fetch('/detections')).json();
const r=cv.getBoundingClientRect();cv.width=r.width;cv.height=r.height;
const k=Math.min(r.width/view[0],r.height/view[1]),ox=(r.width-view[0]*k)/2,oy=(r.height-view[1]*k)/2;
cx.clearRect(0,0,cv.width,cv.height);const stale=d.age_ms==null||d.age_ms>1500;
$('why').textContent=d.text||(stale?'no bot posting':'');$('age').textContent=d.age_ms!=null?(d.source+' · '+d.age_ms+' ms ago'):'';
if(stale)return;cx.lineWidth=2;cx.font='12px system-ui';
for(const it of d.items||[]){const c=it.color||COL[it.label]||'#fff';cx.strokeStyle=c;cx.fillStyle=c;
 const x=ox+it.x*k,y=oy+it.y*k,w=(it.w||0)*k,h=(it.h||0)*k;
 if(it.label==='heading'){cx.beginPath();cx.moveTo(x,y);cx.lineTo(x+w,y+h);cx.stroke();cx.beginPath();cx.arc(x+w,y+h,4,0,7);cx.fill();}
 else if(it.label==='probe'||it.label==='target'||it.label==='cursor'){cx.beginPath();cx.arc(x,y,it.label==='target'?18:12,0,7);cx.stroke();}
 else if(it.label==='rejected'){cx.beginPath();cx.moveTo(x-6,y-6);cx.lineTo(x+6,y+6);cx.moveTo(x+6,y-6);cx.lineTo(x-6,y+6);cx.stroke();}
 else cx.strokeRect(x,y,Math.max(w,3),Math.max(h,3));
 if(it.text)cx.fillText(it.text,x,y-4);}
}catch(e){$('why').textContent='deskd not reachable'}}
setInterval(tick,100);
// the MJPEG connection dies when deskd restarts and an <img> never retries: reconnect on error, and when the
// daemon comes back after being unreachable
let down=false;img.onerror=()=>setTimeout(()=>img.src='/stream?fps=12&scale=0.5&t='+Date.now(),1000);
setInterval(async()=>{try{await fetch('/status');if(down){down=false;img.src='/stream?fps=12&scale=0.5&t='+Date.now();}}catch(e){down=true}},2000);
</script>"""


STATUS_PAGE = """<!doctype html><meta charset=utf-8><title>deskdriver</title>
<style>body{margin:0;background:#0b0e14;color:#dfe5f1;font:15px system-ui;display:flex;flex-direction:column;height:100vh}
header{display:flex;gap:18px;align-items:center;padding:10px 16px;background:#141a26;border-bottom:1px solid #26304a}
.dot{width:12px;height:12px;border-radius:50%;background:#555}.dot.on{background:#4f8cff;box-shadow:0 0 12px #4f8cff}
.dot.drive{background:#ff9f43;box-shadow:0 0 14px #ff9f43}b{color:#fff}img{flex:1;min-height:0;object-fit:contain;background:#000}
small{color:#8892a8}#idle{flex:1;display:flex;align-items:center;justify-content:center;color:#8892a8;text-align:center;padding:20px}
button{background:#26304a;color:#dfe5f1;border:1px solid #3a4766;border-radius:6px;padding:4px 10px;cursor:pointer}
#lk{padding:12px 16px;background:#10141e;border-bottom:1px solid #26304a}#lk h2{margin:0 0 6px;font-size:17px}#lk p{margin:0 0 6px;color:#aab3c8}
#lk ol{margin:6px 0;padding-left:20px;line-height:2}#lk a{color:#c58aff}#lk input{background:#0b0e14;color:#fff;border:1px solid #3a4766;border-radius:6px;padding:5px 8px;font:15px ui-monospace,monospace}
#lkCode{width:8em;text-transform:uppercase;letter-spacing:.08em}.go{background:#c58aff;color:#120d1c;border:0;font-weight:700}
#lk pre{max-height:220px;overflow:auto;background:#0b0e14;border:1px solid #26304a;border-radius:6px;padding:8px;font-size:12px;white-space:pre-wrap;margin:8px 0 0}
#lk summary{cursor:pointer;color:#8892a8;margin-top:4px}.lrow{display:flex;gap:10px;align-items:center;flex-wrap:wrap;padding:3px 0}.lrow small{color:#8892a8}
.ld{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:6px;background:#555}
.ld.waiting,.ld.running{background:#40c878}.ld.building{background:#c58aff;box-shadow:0 0 10px #c58aff}.ld.offline{background:#ff4858}.ld.starting{background:#ffc83c}</style>
<header><span class=dot id=dot></span><span id=state>connecting</span><span id=lease></span><span id=steps></span>
<small id=age></small><button id=show></button></header>
<section id=lk><div id=lkRows></div>
<div id=lkPair hidden><h2 id=lkHead>Link this computer to VoidLux</h2>
<p id=lkWhy>VoidLux then builds your games here, with your own Claude Code, in a sandbox. deskdriver keeps the link running and shows it in the tray.</p>
<ol><li>Open <a id=lkPage href="https://voidlux.com/link" target=_blank rel=noopener>voidlux.com/link</a>, sign in, and press <b>Make a pairing code</b>.</li>
<li>Paste the code here: <input id=lkCode placeholder="ABCD-EFGH" maxlength=9 autocomplete=off spellcheck=false> <button id=lkGo class=go>Link this computer</button></li></ol>
<details><summary>Another VoidLux server</summary><input id=lkServer value="https://voidlux.com" spellcheck=false size=32></details>
<pre id=lkOut hidden></pre></div>
<details id=lkMore hidden><summary>Link another VoidLux, or this one again</summary></details></section>
<img id=shot alt="" hidden>
<div id=idle>Nobody is driving. The screen shows here while an agent drives.<br>(Shown while idle, it shows this page inside itself, a mirror; the button shows it anyway.)</div>
<script>
const $=id=>document.getElementById(id);let busy=false;
async function tick(){try{const s=await (await fetch('/status')).json();
const drive=s.lease||(s.frame_age_ms!=null&&s.steps>window._steps);window._steps=s.steps;
$('dot').className='dot '+(s.state!=='ready'?'':drive?'drive':'on');
$('state').innerHTML=s.state==='ready'?'<b>ready</b> '+s.screen.view.join('x'):s.state;
$('lease').innerHTML=s.lease?'driving: <b>'+s.lease.agent+'</b> '+(s.lease.note||'')+' ('+Math.round(s.lease.expires_in)+'s)':'idle';
$('steps').textContent='steps '+s.steps;
link(s.link||[],s.pairing||{});
const see=(drive||always)&&s.state==='ready';$('shot').hidden=!see;$('idle').hidden=see;
if(see&&!busy){busy=true;const i=new Image();i.onload=()=>{$('shot').src=i.src;busy=false};i.onerror=()=>busy=false;
i.src='/screenshot?format=jpeg&quality=70&scale=0.6&t='+Date.now();}}catch(e){$('state').textContent='deskd not reachable'}}
// VoidLux Link: a row per link with its state and buttons; the pairing form when none is set up (or asked for again)
let lkSig='',asked=false;const esc=t=>String(t??'').replace(/[&<>"]/g,c=>'&#'+c.charCodeAt(0)+';'),host=l=>(l.server||'').split('://').pop().split('/')[0];
function link(all,pr){const L=all.filter(l=>l.managed||l.state!=='stopped'),on=L.some(l=>l.state!=='stopped');
 const word=l=>l.state==='building'?'building <b>'+esc(l.game)+'</b>'+(l.label?' ('+esc(l.label)+')':''):l.state==='waiting'||l.state==='running'?'<b>connected</b>, waiting for a build':l.state==='offline'?'<b>cannot reach VoidLux</b>':l.state==='starting'?'starting…':'<b>stopped</b>';
 const html=L.map(l=>'<div class=lrow><span class="ld '+l.state+'"></span><span>VoidLux Link · '+esc(host(l))+': '+word(l)+'</span>'
  +(l.error&&l.state!=='waiting'&&l.state!=='building'?'<small>'+esc(l.error.slice(0,120))+'</small>':'')
  +(l.state==='building'&&l.game?'<a href="'+esc(l.server)+'/studio/open/'+esc(l.game)+'" target=_blank rel=noopener>Open in the Studio</a>':'')
  +(l.run_by==='outside'?'<small>(started outside deskdriver)</small>':'')+(l.version?'<small>v'+esc(l.version)+'</small>':'')+'</div>').join('')
  +(L.length?'<div class=lrow>'+(on?'<button data-lk=stop>Stop VoidLux Link</button>':'<button data-lk=start class=go>Start VoidLux Link</button>')+'</div>':'');
 if(html!==lkSig){lkSig=html;$('lkRows').innerHTML=html;}
 const pairing=pr.state==='running'||pr.state==='failed'||(pr.state==='ok'&&Date.now()/1000-(pr.ended||0)<30);
 $('lkPair').hidden=!(L.length===0||asked||pairing);$('lkMore').hidden=L.length===0||asked||pairing;
 $('lkHead').textContent=L.length?'Link to another VoidLux, or pair this one again':'Link this computer to VoidLux';
 const out=$('lkOut');if(pr.output!==undefined&&pr.state!=='idle'){out.hidden=false;const t=pr.output+(pr.state==='failed'?'\\n✗ '+(pr.error||'it failed'):pr.state==='ok'?'\\n✓ Linked. deskdriver starts VoidLux Link and keeps it running.':'');if(out.textContent!==t){out.textContent=t;out.scrollTop=1e9;}}
 $('lkGo').disabled=pr.state==='running';$('lkGo').textContent=pr.state==='running'?'Linking…':'Link this computer';}
$('lkMore').addEventListener('toggle',()=>{if($('lkMore').open){asked=true;$('lkMore').open=false;}});
$('lkServer').oninput=()=>{const v=$('lkServer').value.trim().replace(/[/]+$/,'');$('lkPage').href=v+'/link';$('lkPage').textContent=v.split('://').pop()+'/link';};
async function lkPost(path,body){const r=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})});const j=await r.json().catch(()=>({}));if(!r.ok)throw new Error(j.error||r.status);return j;}
$('lkGo').onclick=async()=>{try{await lkPost('/link/pair',{code:$('lkCode').value,server:$('lkServer').value});tick();}catch(e){const o=$('lkOut');o.hidden=false;o.textContent='✗ '+e.message;}};
$('lkCode').addEventListener('keydown',e=>{if(e.key==='Enter')$('lkGo').click();});
$('lkRows').onclick=async e=>{const b=e.target.closest('[data-lk]');if(!b)return;b.disabled=true;try{await lkPost('/link/'+b.dataset.lk);}catch(x){const o=$('lkOut');o.hidden=false;o.textContent='✗ '+x.message;}setTimeout(tick,600);};
let always=location.search.includes('live');const say=()=>$('show').textContent=always?'Show the screen only while driving':'Show the screen now';
$('show').onclick=()=>{always=!always;say();tick()};say();
if(location.search.includes('live')){$('shot').src='/stream?scale=0.6';busy=true;}
setInterval(tick,700);tick();
</script>"""


LINKLOG_PAGE = """<!doctype html><meta charset=utf-8><title>VoidLux Link log</title>
<style>body{margin:0;background:#0b0e14;color:#dfe5f1;font:14px system-ui}header{padding:10px 16px;background:#141a26;border-bottom:1px solid #26304a}
h2{margin:0;font-size:16px}section{padding:10px 16px}section h3{margin:0 0 6px;font-size:14px;color:#c58aff}p{margin:4px 0;color:#aab3c8}
pre{background:#05070b;border:1px solid #26304a;border-radius:6px;padding:10px;font:12px/1.45 ui-monospace,monospace;white-space:pre-wrap;max-height:70vh;overflow:auto;margin:6px 0 0}
code{background:#141a26;padding:1px 5px;border-radius:4px}</style>
<header><h2>VoidLux Link log</h2></header><div id=all>loading…</div>
<script>
const esc=t=>String(t??'').replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));const stuck={};
async function tick(){try{const j=await (await fetch('/link/log')).json();const all=document.getElementById('all');
 if(!j.logs.length){all.innerHTML='<section><p>No VoidLux Link on this computer yet: link it from the <a href="/" style="color:#c58aff">deskdriver page</a>.</p></section>';return;}
 for(const l of j.logs){let s=document.getElementById('s-'+l.name);if(!s){s=document.createElement('section');s.id='s-'+l.name;s.innerHTML='<h3></h3><p class=why></p><pre></pre>';if(all.textContent==='loading…')all.textContent='';all.appendChild(s);
   s.querySelector('pre').addEventListener('scroll',e=>{const p=e.target;stuck[l.name]=p.scrollTop+p.clientHeight<p.scrollHeight-20;});}
  s.querySelector('h3').textContent='VoidLux Link · '+l.name+' · '+l.state;s.querySelector('.why').innerHTML=l.note?esc(l.note):'<code>'+esc(l.path)+'</code>';
  const pre=s.querySelector('pre');pre.hidden=!l.text;if(pre.textContent!==l.text){pre.textContent=l.text;if(!stuck[l.name])pre.scrollTop=1e9;}}
}catch(e){document.getElementById('all').textContent='deskd is not reachable';}}
tick();setInterval(tick,2000);
</script>"""

TFJS_PAGE = """<!doctype html><meta charset=utf-8><title>deskdriver · tfjs eyes</title>
<style>body{margin:0;background:#0b0e14;color:#dfe5f1;font:14px system-ui}header{padding:8px 12px;background:#141a26}
#wrap{position:relative;display:inline-block}canvas{position:absolute;left:0;top:0}img{display:block;max-width:100vw}</style>
<header>TensorFlow.js eyes: <b id=model>loading coco-ssd…</b> · <span id=stat></span> · posts to /detections at <span id=fps>0</span> fps</header>
<div id=wrap><img id=src src="/stream?fps=15&scale=0.5"><canvas id=ov></canvas></div>
<pre id=list></pre>
<script>if(location.search.includes('quiet')){document.getElementById('wrap').style.cssText='position:absolute;left:-10000px;top:0';}</script>
<script src="https://cdn.jsdelivr.net/npm/@tensorflow/tfjs@4.22.0/dist/tf.min.js"></script>
<script src="https://cdn.jsdelivr.net/npm/@tensorflow-models/coco-ssd@2.2.3/dist/coco-ssd.min.js"></script>
<script>
const img=document.getElementById('src'),ov=document.getElementById('ov'),ctx=ov.getContext('2d');
const scale=2; // the stream is half the view; detections are posted in view pixels
let model=null,n=0,t0=performance.now();
console.log('eyes: page up, tf '+(window.tf?tf.version.tfjs:'MISSING')+' backend '+(window.tf?tf.getBackend():'-'));
img.addEventListener('error',()=>console.log('eyes: stream image error'));
cocoSsd.load({base:'lite_mobilenet_v2'}).then(m=>{model=m;console.log('eyes: model loaded');document.getElementById('model').textContent='coco-ssd (lite_mobilenet_v2)';loop();}).catch(e=>console.log('eyes: model failed '+e.message));
async function loop(){
  if(img.naturalWidth){ov.width=img.naturalWidth;ov.height=img.naturalHeight;
    try{const preds=await model.detect(img,20,0.35);
      ctx.clearRect(0,0,ov.width,ov.height);ctx.strokeStyle='#4f8cff';ctx.fillStyle='#4f8cff';ctx.lineWidth=2;ctx.font='13px system-ui';
      const items=preds.map(p=>{const [x,y,w,h]=p.bbox;ctx.strokeRect(x,y,w,h);ctx.fillText(p.class+' '+p.score.toFixed(2),x+2,y+12);
        return {label:p.class,score:+p.score.toFixed(3),x:Math.round(x*scale),y:Math.round(y*scale),w:Math.round(w*scale),h:Math.round(h*scale)};});
      fetch('/detections',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({items,source:'coco-ssd'})});
      n++;if(n==1||n%200==0)console.log('eyes: tick '+n+' objects '+items.length);document.getElementById('stat').textContent=items.length+' objects';
      document.getElementById('list').textContent=items.map(i=>i.label+' '+i.score+' @'+i.x+','+i.y+' '+i.w+'x'+i.h).join(String.fromCharCode(10));
      if(n%10==0){document.getElementById('fps').textContent=(10000/(performance.now()-t0)).toFixed(1);t0=performance.now();}
    }catch(e){document.getElementById('stat').textContent='error: '+e.message;if(n<3)console.log('eyes: detect error '+e.message);}}
  else if(n==0&&!window._w){window._w=1;console.log('eyes: waiting for the first stream frame (naturalWidth 0)');}
  setTimeout(loop, 10);}
</script>"""


# -- HTTP -----------------------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    desk: Desk = None  # set by main
    key: str = ""      # the owner key (deskdriver/auth.py), set by main
    hosts: set = {"127.0.0.1", "localhost"}  # Host names deskd answers to (a page on another site cannot reach it by DNS)
    protocol_version = "HTTP/1.1"
    PAGES = ("/", "/overlay", "/tfjs", "/linklog")  # HTML with no secrets in it; what they fetch needs the key (a cookie, from ?k=)

    def _given_key(self) -> str:
        auth = self.headers.get("Authorization") or ""
        if auth.startswith("Bearer "):
            return auth[7:].strip()
        if self.headers.get("X-Desk-Key"):
            return self.headers.get("X-Desk-Key").strip()
        c = SimpleCookie(self.headers.get("Cookie") or "")
        return c["desk_key"].value if "desk_key" in c else ""

    def _ok_key(self, given: str) -> bool:
        return bool(given) and bool(self.key) and hmac.compare_digest(given.encode(), self.key.encode())

    def _guard(self) -> bool:
        """True when the request may go on; otherwise the refusal is sent. A wrong Host is 421, a missing key 401."""
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
        if host not in self.hosts:
            self._json({"ok": False, "error": f"deskd answers only to {sorted(self.hosts)}, not to '{host}'"}, 421)
            return False
        if not self._ok_key(self._given_key()):
            self._json({"ok": False, "error": f"deskd needs its key: send 'Authorization: Bearer <key>', the key in {KEY_FILE}"}, 401)
            return False
        return True

    def _page(self, body_text: str, q: dict, path: str):
        """A page deskd serves. Opened with ?k=<key>: a cookie is set and the address loses the key."""
        if "k" in q:
            if not self._ok_key(q["k"]):
                return self._json({"ok": False, "error": "wrong key"}, 401)
            rest = "&".join(f"{k}={v}" for k, v in q.items() if k != "k")
            self.send_response(303)
            self.send_header("Location", path + ("?" + rest if rest else ""))
            self.send_header("Set-Cookie", f"desk_key={self.key}; Path=/; HttpOnly; SameSite=Strict")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = body_text.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):  # quieter
        log.debug("http " + fmt, *args)

    def _json(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n))
        except json.JSONDecodeError as e:
            raise StepError(f"bad JSON body: {e}") from None

    def _run(self, fn):
        try:
            fn()
        except StepError as e:
            self._json({"ok": False, "error": str(e)}, e.status)
        except (PortalError, ValueError) as e:
            self._json({"ok": False, "error": str(e)}, 400)
        except Exception as e:  # noqa: BLE001
            log.exception("request failed")
            self._json({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path == "/health":  # open: is deskd up, and nothing else
            return self._run(lambda: self._json({"ok": True, "state": self.desk.state()}))
        if u.path in self.PAGES:
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
            if host not in self.hosts:
                return self._json({"ok": False, "error": "wrong host"}, 421)
            return self._page({"/": STATUS_PAGE, "/overlay": OVERLAY_PAGE, "/tfjs": TFJS_PAGE, "/linklog": LINKLOG_PAGE}[u.path], q, u.path)
        if not self._guard():
            return
        if u.path == "/status":
            return self._run(lambda: self._json({"ok": True, **self.desk.status()}))
        if u.path == "/link/log":
            return self._run(lambda: self._json({"ok": True, "logs": self.desk.links.logs(int(q.get("lines", 400)))}))
        if u.path == "/link":
            return self._run(lambda: self._json({"ok": True, "link": self.desk.links.status(), "pairing": self.desk.links.pairing}))
        if u.path == "/clipboard":
            return self._run(lambda: self._json({"ok": True, "text": self.desk.portal.read_clipboard()}))
        if u.path == "/detections":
            return self._run(lambda: self._json({"ok": True, **self.desk.detections,
                                                 "age_ms": round((time.time() - self.desk.detections["t"]) * 1000) if self.desk.detections["t"] else None}))
        if u.path == "/raw":
            # the latest frame as raw RGB bytes (no encoding), for reflex loops: ?scale=0.5|0.25|1
            def go():
                if not self.desk.screen or self.desk.screen.frame is None:
                    raise StepError("no frame yet", 503)
                frame, ts = self.desk.screen.snapshot()
                try:                              # "1", "1.0", "0.5", ".25" ... (string keys missed "1.0")
                    step = {1.0: 1, 0.5: 2, 0.25: 4}.get(float(q.get("scale", "0.5")), 2)
                except ValueError:
                    step = 2
                sub = frame[::step, ::step]
                data = sub.tobytes()
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("X-Desk-Image-Size", f"{sub.shape[1]}x{sub.shape[0]}")
                self.send_header("X-Desk-Frame", str(self.desk.screen.count))
                self.send_header("X-Desk-Scale", str(1.0 / step))
                self.end_headers()
                self.wfile.write(data)
            return self._run(go)
        if u.path == "/stream":
            # MJPEG live view of the screen buffer (multipart/x-mixed-replace), ~fps frames per second
            def go():
                fps = max(1.0, min(30.0, float(q.get("fps", 10))))
                scale = float(q.get("scale", 0.5))
                quality = int(q.get("quality", 70))
                self.send_response(200)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                last = -1
                while True:
                    if not self.desk.screen or self.desk.screen.frame is None:
                        time.sleep(0.5)
                        continue
                    if self.desk.screen.count != last:
                        last = self.desk.screen.count
                        data, _ = self.desk.shot(scale, None, "jpeg", quality, False)
                        self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                         + str(len(data)).encode() + b"\r\n\r\n" + data + b"\r\n")
                        self.wfile.flush()
                    time.sleep(1.0 / fps)
            try:
                return self._run(go)
            except (BrokenPipeError, ConnectionResetError):
                return
        if u.path in ("/screenshot", "/screen"):
            def go():
                region = None
                if "region" in q:
                    region = tuple(int(float(v)) for v in q["region"].split(","))
                    if len(region) != 4:
                        raise StepError("region must be x,y,w,h")
                fmt = "jpeg" if q.get("format", "png").lower() in ("jpg", "jpeg") else "png"
                data, size = self.desk.shot(float(q["scale"]) if "scale" in q else None, region, fmt,
                                            int(q.get("quality", 85)), q.get("native") in ("1", "true"))
                self.send_response(200)
                self.send_header("Content-Type", f"image/{fmt}")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("X-Desk-Image-Size", f"{size[0]}x{size[1]}")
                vw, vh, _ = self.desk.view()
                self.send_header("X-Desk-View-Size", f"{vw}x{vh}")
                self.end_headers()
                self.wfile.write(data)
            return self._run(go)
        self._json({"ok": False, "error": "not found"}, 404)

    def do_POST(self):
        if not self._guard():
            return
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}

        def go():
            body = self._body()
            agent = body.get("agent") or q.get("agent") or self.headers.get("X-Desk-Agent")
            links = self.desk.links
            if u.path == "/link/pair":  # {code, server}: link this computer to a VoidLux (deskdriver/link.py Links.pair)
                links.pair(str(body.get("code", "")), str(body.get("server") or "https://voidlux.com"))
                self._json({"ok": True, "link": links.status(), "pairing": links.pairing})
            elif u.path == "/link/start":
                links.start_all()
                self._json({"ok": True, "link": links.status()})
            elif u.path == "/link/stop":  # a build sends its work back first: answered at once, it stops in the background
                threading.Thread(target=links.stop_all, name="link-stop", daemon=True).start()
                self._json({"ok": True})
            elif u.path == "/step":
                step = {k: v for k, v in body.items() if k != "agent"}
                self._json({"ok": True, "results": self.desk.run_steps([step], agent)})
            elif u.path == "/steps":
                steps = body.get("steps")
                if not isinstance(steps, list) or not steps:
                    raise StepError("'steps' must be a non-empty list")
                self._json({"ok": True, "results": self.desk.run_steps(steps, agent)})
            elif u.path == "/lease":
                if not agent:
                    raise StepError("'agent' is required")
                self._json(self.desk.acquire(agent, float(body.get("ttl", 60)), body.get("note"),
                                             float(body.get("wait", 0))))
            elif u.path == "/release":
                if not agent:
                    raise StepError("'agent' is required")
                self._json(self.desk.release(agent))
            elif u.path == "/detections":
                items = body.get("items")
                if not isinstance(items, list):
                    raise StepError("'items' must be a list of {label, score, x, y, w, h} in view pixels")
                self.desk.detections = {"t": time.time(), "frame": int(body.get("frame", 0)), "items": items[:200],
                                        "source": str(body.get("source", "tfjs"))[:40],
                                        "text": str(body.get("text", ""))[:200]}
                self._json({"ok": True, "n": len(items)})
            elif u.path == "/clipboard":
                if "text" not in body:
                    raise StepError("'text' is required")
                self.desk.portal.set_clipboard(str(body["text"]))
                self._json({"ok": True})
            elif u.path == "/reconnect":
                if body.get("forget_token"):
                    Portal.forget_token()
                threading.Thread(target=self.desk._reconnect, daemon=True).start()
                self._json({"ok": True, "state": self.desk.state()})
            else:
                raise StepError("not found", 404)
        self._run(go)

    def do_DELETE(self):
        if not self._guard():
            return
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path == "/lease":
            agent = q.get("agent") or self.headers.get("X-Desk-Agent") or ""
            return self._run(lambda: self._json(self.desk.release(agent)))
        self._json({"ok": False, "error": "not found"}, 404)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="deskd", description="virtual mouse, keyboard and screen buffer for agents")
    ap.add_argument("--host", default=os.environ.get("DESK_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("DESK_PORT", "7777")))
    ap.add_argument("--max-width", type=int, default=int(os.environ.get("DESK_MAX_WIDTH", "1920")),
                    help="screenshots (and the coordinate space) are downscaled to fit this width")
    ap.add_argument("--cursor", choices=["embedded", "hidden"], default=os.environ.get("DESK_CURSOR", "embedded"),
                    help="draw the pointer into screenshots or not")
    ap.add_argument("--source", choices=["monitor", "window", "any", "virtual"], default=os.environ.get("DESK_SOURCE", "monitor"))
    ap.add_argument("--input", choices=["portal", "gamescope"], default=os.environ.get("DESK_INPUT", "portal"),
                    help="gamescope: keys and clicks go to the game's own gamescope display (share its window as the source)")
    ap.add_argument("--xdisplay", default=os.environ.get("DESK_XDISPLAY", "auto"), help="gamescope X display, e.g. :2")
    ap.add_argument("--forget", action="store_true", help="drop the saved permission and ask again")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    if a.forget:
        Portal.forget_token()

    desk = Desk(a.max_width, a.cursor, a.source, a.input, a.xdisplay)
    Handler.desk = desk
    Handler.key = owner_key(create=True)  # deskdriver/auth.py: made on the first start, 0600
    Handler.hosts = {"127.0.0.1", "localhost", a.host.lower()}
    os.chmod(KEY_FILE, 0o600) if KEY_FILE.exists() else None
    desk.links = Links()   # VoidLux Link: run and watched (deskdriver/link.py); DESK_LINK=0 only watches
    # `desk stop` sends SIGTERM: end the way the tray's Quit does, so a link deskd started is stopped (its build's work sent back)
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=desk.quit, name="quit", daemon=True).start())
    Indicator(desk)
    Tray(desk)
    server = ThreadingHTTPServer((a.host, a.port), Handler)
    server.daemon_threads = True
    log.info("deskd listening on http://%s:%d", a.host, a.port)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        desk.connect()
        vw, vh, _ = desk.view()
        log.info("screen ready: %dx%d view (%dx%d frame)", vw, vh, *desk.screen.size)
    except Exception as e:  # noqa: BLE001
        log.error("not connected yet (%s); POST /reconnect to try again", e)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        desk.links.stop_all(outside=False)
        desk.portal.close()
        server.shutdown()


if __name__ == "__main__":
    main()
