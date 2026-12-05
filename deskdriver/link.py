"""VoidLux Link, run and watched by deskd: the daemon that builds VoidLux games on this computer (voidlux-link.mjs, set up by
https://voidlux.com/link/setup) as part of the desk, so the tray says whether it is connected and what it is building.

Each link is a config folder, ~/.config/voidlux-link*/ (one per VoidLux server: setup.sh names a second one
voidlux-link-<host>). One with a start.sh (what setup.sh writes) is run by deskd: started with deskd, started again when it
dies (sooner after a long run, slower after quick failures, given up after five quick ones in a row), stopped with deskd. One
already running when deskd starts (started by hand in a terminal) is left alone and only watched. The daemon says what it is
doing in <folder>/live.json (version 0.1.8 on): starting, waiting, building (game, label), offline (error), stopped.

DESK_LINK=0 turns the running off (links are still watched). The daemon's output goes to
~/.local/state/deskdriver/link-<name>.log.
"""
import glob
import json
import logging
import os
import re
import signal
import urllib.request
import subprocess
import threading
import time
from pathlib import Path

log = logging.getLogger("desk.link")

STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")) / "deskdriver"
STALE = 60           # live.json not rewritten for this long (it is every 15 s): the daemon is gone
QUICK = 20           # an exit this soon after starting is a quick failure
GIVE_UP = 5          # quick failures in a row before deskd stops trying


def _alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError, TypeError):
        return False


def _iso_age(s) -> float:
    try:
        from datetime import datetime
        return time.time() - datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except Exception:  # noqa: BLE001
        return 1e9


def _version() -> str:
    try:
        from importlib.metadata import version
        return version("deskdriver")
    except Exception:  # noqa: BLE001
        return "dev"


def _daemon_pids() -> dict:
    """Running `voidlux-link.mjs run` processes of this user, by the config folder each uses (its VOIDLUX_LINK_HOME, else the
    default): how an older daemon, without live.json, is seen, so deskd never starts a second one for the same folder."""
    found, me = {}, os.getuid()
    default = str(Path.home() / ".config" / "voidlux-link")
    for d in glob.glob("/proc/[0-9]*"):
        try:
            if os.stat(d).st_uid != me:
                continue
            argv = Path(d, "cmdline").read_bytes().split(b"\0")
            if not any(a.endswith(b"voidlux-link.mjs") for a in argv) or b"run" not in argv:
                continue
            env = dict(kv.split(b"=", 1) for kv in Path(d, "environ").read_bytes().split(b"\0") if b"=" in kv)
            home = env.get(b"VOIDLUX_LINK_HOME", default.encode()).decode()
            found[os.path.realpath(home)] = int(Path(d).name)
        except (OSError, ValueError):
            continue
    return found


def _path_with_tools(env: dict) -> dict:
    """A desktop-started deskd has the bare PATH: add ~/.local/bin (claude) and nvm's newest node, for start.sh files older than
    the ones that name them (setup.sh writes the full paths now)."""
    extra = [str(Path.home() / ".local" / "bin")]
    nvm = sorted(glob.glob(str(Path.home() / ".nvm" / "versions" / "node" / "v*" / "bin")),
                 key=lambda p: [int(x) if x.isdigit() else 0 for x in Path(p).parent.name[1:].split(".")])
    if nvm:
        extra.append(nvm[-1])
    env["PATH"] = ":".join(extra + [env.get("PATH", "/usr/local/bin:/usr/bin:/bin")])
    return env


class Link:
    """One link: its folder, its daemon (ours or someone else's), and why it is not running when it is not."""

    def __init__(self, home: Path):
        self.home = home
        self.name = home.name[len("voidlux-link-"):] if home.name.startswith("voidlux-link-") else "default"
        self.start_sh = home / "start.sh"
        self.managed = self.start_sh.exists()   # deskd runs it; otherwise only watched
        self.proc: subprocess.Popen | None = None
        self.proc_pid = 0
        self.want = False
        self.started_at = 0.0
        self.quick_fails = 0
        self.next_try = 0.0
        self.error: str | None = None
        self.log_path = STATE_DIR / f"link-{self.name}.log"
        try:
            self.server = json.loads((home / "config.json").read_text()).get("server", "")
        except Exception:  # noqa: BLE001
            self.server = ""

    # -- what the daemon says ---------------------------------------------------------------------
    def live(self) -> dict | None:
        """live.json when a daemon is behind it (its pid alive and the file fresh); for a daemon too old to write one, what is
        known from its process (state "running"); else None."""
        d = self._live_file()
        if d and d.get("state") != "stopped" and _alive(d.get("pid")) and _iso_age(d.get("at")) <= STALE:
            return d
        pid = _daemon_pids().get(os.path.realpath(self.home))
        return {"pid": pid, "state": "running", "server": self.server} if pid else None

    def _live_file(self) -> dict | None:
        try:
            return json.loads((self.home / "live.json").read_text())
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _working(d) -> bool:
        """The builder is doing something now: a tool runs (Blender, a Godot export…) or it did something in the last 4 s."""
        act = (d or {}).get("act")
        if not act or (d or {}).get("state") != "building":
            return False
        age = _iso_age(act.get("at"))
        return age < 4 or (bool(act.get("running")) and age < 600)

    def ours(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def status(self) -> dict:
        d = self.live()
        running = self.ours() or d is not None
        if d and not (d.get("state") == "running" and self.ours()):
            state = d.get("state", "starting")
        elif self.ours():
            state = "starting"   # an older daemon (no live.json) or one that has not written it yet
        else:
            state = "stopped"
        by = "deskd" if self.ours() else ("outside" if d else None)
        return {"name": self.name, "server": self.server or (d or {}).get("server", ""), "state": state,
                "game": (d or {}).get("game"), "label": (d or {}).get("label"), "since": (d or {}).get("since"),
                "error": (d or {}).get("error") or (None if running else self.error), "last": (d or {}).get("last"),
                "version": (d or {}).get("version"), "act": (d or {}).get("act"), "working": self._working(d), "pid": (self.proc.pid if self.ours() else (d or {}).get("pid")),
                "run_by": by, "managed": self.managed, "wanted": self.want, "log": str(self.log_path)}

    # -- running it -----------------------------------------------------------------------------------
    def start(self):
        if not self.managed:
            return
        self.want, self.quick_fails, self.next_try, self.error = True, 0, 0.0, None

    def _spawn(self):
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        if self.log_path.exists() and self.log_path.stat().st_size > 2_000_000:
            self.log_path.replace(self.log_path.with_suffix(".log.1"))
        logf = open(self.log_path, "ab")
        logf.write(f"\n--- deskd starts VoidLux Link ({time.strftime('%Y-%m-%d %H:%M:%S')}) ---\n".encode())
        logf.flush()
        env = _path_with_tools(dict(os.environ))
        env["VOIDLUX_LINK_HOME"] = str(self.home)
        env["VOIDLUX_LINK_VIA"] = "deskdriver " + _version()  # told to VoidLux with each poll: /link shows "through deskdriver"
        # its own session: Ctrl-C on deskd's terminal is not the daemon's, deskd decides when it stops
        self.proc = subprocess.Popen(["bash", str(self.start_sh)], stdout=logf, stderr=subprocess.STDOUT,
                                     stdin=subprocess.DEVNULL, env=env, start_new_session=True)
        logf.close()
        self.started_at = time.time()
        log.info("VoidLux Link %s started (pid %d), log %s", self.name, self.proc.pid, self.log_path)

    def stop(self, wait: float | None = None):
        """Ctrl-C to the daemon: a running build is stopped and its work sent back before it ends. Ours, or the one started
        outside deskd (the person asked, from the tray). wait: seconds to give it (default 90 while building, 10 otherwise)."""
        self.want, self.error = False, None
        st = self.status()
        pid = st["pid"]
        if not pid or st["state"] == "stopped":
            return
        if wait is None:
            wait = 90 if st["state"] == "building" else 10
        log.info("stopping VoidLux Link %s (pid %s, %s)", self.name, pid, st["state"])
        try:
            os.kill(int(pid), signal.SIGINT)
        except OSError:
            return
        end = time.time() + wait
        while time.time() < end and _alive(pid):
            if self.proc is not None:
                self.proc.poll()
            time.sleep(0.2)
        if _alive(pid):
            log.warning("VoidLux Link %s did not stop in %.0f s: SIGTERM", self.name, wait)
            try:
                os.kill(int(pid), signal.SIGTERM)
            except OSError:
                pass

    def _last_line(self) -> str:
        """The daemon's last word when it is an error (what die() prints: "voidlux-link: ..."), else ''."""
        try:
            lines = [ln for ln in self.log_path.read_text(errors="replace").splitlines() if ln.strip() and not ln.startswith("---")]
            last = lines[-1] if lines else ""
            return last[len("voidlux-link: "):][-200:] if last.startswith("voidlux-link: ") else ""
        except Exception:  # noqa: BLE001
            return ""

    def tick(self):
        """Every two seconds: notice an exit, start again when wanted."""
        if self.proc is not None and self.proc.poll() is not None:
            rc, ran = self.proc.returncode, time.time() - self.started_at
            self.proc_pid = self.proc.pid  # bash execs node: the daemon's pid is this one
            self.proc = None
            if not self.want:
                return
            f = self._live_file() or {}
            why = (f.get("error") if f.get("pid") == self.proc_pid else None) or self._last_line()
            if ran < QUICK:
                self.quick_fails += 1
            else:
                self.quick_fails = 0
            if "not paired" in why or "pairing" in why or self.quick_fails >= GIVE_UP:
                self.want = False
                self.error = why or f"it exited {rc}"
                log.error("VoidLux Link %s stopped (exit %s): %s; not started again", self.name, rc, self.error)
                return
            delay = 3 if self.quick_fails == 0 else min(300, 5 * 2 ** (self.quick_fails - 1))
            self.next_try = time.time() + delay
            self.error = why or f"it exited {rc}"
            log.warning("VoidLux Link %s exited %s after %.0f s (%s); again in %d s", self.name, rc, ran, self.error, delay)
        if self.want and self.proc is None and time.time() >= self.next_try and self.live() is None:
            try:
                self._spawn()
            except Exception as e:  # noqa: BLE001
                self.error = f"could not start: {e}"
                self.quick_fails += 1
                self.next_try = time.time() + 30


def _folders() -> list[Path]:
    return [Path(p) for p in sorted(glob.glob(str(Path.home() / ".config" / "voidlux-link*"))) if (Path(p) / "config.json").exists()]


SERVER_OK = re.compile(r"^(https://[a-z0-9.-]+(:\d+)?|http://(127\.0\.0\.1|localhost)(:\d+)?)$")
CODE_OK = re.compile(r"^[A-Z0-9]{4}-[A-Z0-9]{4}$")
ANSI = re.compile(r"\x1b\[[0-9;]*m")


class Links:
    """Every link on this computer, the thread that keeps them running, and pairing a new one (pair())."""

    def __init__(self, autostart: bool | None = None):
        if autostart is None:
            autostart = os.environ.get("DESK_LINK", "1") != "0"
        self.autostart = autostart
        self.pairing: dict = {"state": "idle"}   # idle | running | ok | failed, with the setup's output
        self.links = [Link(p) for p in _folders()]
        for ln in self.links:
            if autostart and ln.managed:
                if ln.live():
                    log.info("VoidLux Link %s is already running (pid %s), started outside deskd: watched, not started",
                             ln.name, ln.live().get("pid"))
                ln.start()   # wanted: if the outside one ends, deskd starts its own
        if self.links:
            log.info("VoidLux Links: %s", ", ".join(f"{ln.name} ({'run by deskd' if ln.managed else 'watched'})" for ln in self.links))
        threading.Thread(target=self._loop, name="link", daemon=True).start()

    def _loop(self):
        while True:
            for ln in self.links:
                try:
                    ln.tick()
                except Exception as e:  # noqa: BLE001
                    log.debug("link %s: %s", ln.name, e)
            time.sleep(2)

    def status(self) -> list[dict]:
        """Each link's status, at most a second old (the tray asks twice a second, and an older daemon is found by a /proc scan)."""
        now = time.time()
        if now - getattr(self, "_at", 0) > 1.0:
            self._cached, self._at = [ln.status() for ln in self.links], now
        return self._cached

    def fresh(self):
        self._at = 0

    def summary(self) -> dict | None:
        """The one state the tray shows: building beats offline beats waiting beats stopped; None with no link at all."""
        shown = [s for s in self.status() if s["managed"] or s["state"] != "stopped"]  # a watched link that is not running is not news
        if not shown:
            return None
        order = {"building": 0, "offline": 1, "starting": 2, "waiting": 3, "running": 3, "stopped": 4}
        return min(shown, key=lambda s: order.get(s["state"], 5))

    def running(self) -> bool:
        return any(s["state"] != "stopped" for s in self.status())

    def rescan(self) -> list["Link"]:
        """Folders that appeared since (a pairing): added, and returned."""
        have = {ln.home for ln in self.links}
        new = [Link(p) for p in _folders() if p not in have]
        self.links.extend(new)
        self.fresh()
        return new

    def pair(self, code: str, server: str = "https://voidlux.com") -> dict:
        """Link this computer to a VoidLux with a pairing code from <server>/link: runs that server's setup (the same script as
        the one-liner on the page: checks Node, git, Claude Code and bubblewrap, downloads the daemon, finds Godot and Blender,
        pairs, writes start.sh) without starting it, then deskd starts and keeps it. In the background: pairing says how it goes."""
        code, server = code.strip().upper(), server.strip().rstrip("/")
        if not CODE_OK.match(code):
            raise ValueError("a pairing code looks like ABCD-EFGH: make one on the VoidLux Link page")
        if not SERVER_OK.match(server):
            raise ValueError("the server must be https:// (plain http only to 127.0.0.1 or localhost)")
        if self.pairing.get("state") == "running":
            raise ValueError("a pairing is already going")
        self.pairing = {"state": "running", "server": server, "output": "", "started": time.time()}
        threading.Thread(target=self._pair, args=(code, server), name="link-pair", daemon=True).start()
        return self.pairing

    def _pair(self, code: str, server: str):
        p = self.pairing
        mtime = lambda f: (f / "config.json").stat().st_mtime if (f / "config.json").exists() else 0  # noqa: E731
        before = {f: mtime(f) for f in _folders()}
        try:
            with urllib.request.urlopen(server + "/link/setup", timeout=30) as r:
                script = r.read()
            if not script.startswith(b"#!"):
                raise RuntimeError(f"{server}/link/setup is not the setup script")
            env = _path_with_tools(dict(os.environ))
            env["VOIDLUX_LINK_NOSTART"] = "1"
            env.pop("VOIDLUX_LINK_HOME", None)
            proc = subprocess.Popen(["bash", "-s", "--", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, env=env, cwd=str(Path.home()))
            proc.stdin.write(script)
            proc.stdin.close()
            for raw in proc.stdout:
                p["output"] += ANSI.sub("", raw.decode(errors="replace"))
            rc = proc.wait(timeout=600)
            if rc != 0:
                raise RuntimeError("the setup stopped (above)")
            self.rescan()
            for ln in self.links:  # the folder just paired: a new one, or one paired again (its settings changed)
                if before.get(ln.home) == mtime(ln.home):
                    continue
                try:
                    ln.server = json.loads((ln.home / "config.json").read_text()).get("server", ln.server)
                except Exception:  # noqa: BLE001
                    pass
                ln.managed = ln.start_sh.exists()
                if ln.managed:
                    if ln.status()["state"] != "stopped":
                        ln.stop()   # running on the old pairing: start it again on the new one
                    ln.start()
            p["state"] = "ok"
            log.info("linked to %s; VoidLux Link started", server)
        except Exception as e:  # noqa: BLE001
            p["state"], p["error"] = "failed", str(e)
            log.warning("pairing with %s failed: %s", server, e)
        finally:
            p["ended"] = time.time()
            self.fresh()

    def logs(self, lines: int = 400) -> list[dict]:
        """Each link's log, its last lines, for deskd's /linklog page; for one started outside deskd (in a terminal), why there is
        none here."""
        out = []
        for ln, st in zip(self.links, self.status()):
            if not ln.managed and st["state"] == "stopped":
                continue
            text = ""
            try:
                text = "\n".join(ln.log_path.read_text(errors="replace").splitlines()[-max(1, min(lines, 5000)):])
            except OSError:
                pass
            note = None
            if st["run_by"] == "outside":
                note = (f"This one was started outside deskdriver (pid {st['pid']}, probably in a terminal), so its output goes there. "
                        "Stop it (Ctrl-C in that terminal) and deskdriver starts its own, with its log here.")
                if text:
                    note += " Below: the last log from when deskdriver ran it."
            elif not text:
                note = "Nothing logged yet: deskdriver has not run it." if st["state"] == "stopped" else "Nothing logged yet."
            out.append({"name": ln.name, "state": st["state"], "path": str(ln.log_path), "text": ANSI.sub("", text), "note": note})
        return out

    def start_all(self):
        for ln in self.links:
            ln.start()
        self.fresh()

    def stop_all(self, wait: float | None = None, outside: bool = True):
        """Stop every link (in parallel: each may be sending a build's work back). outside=False leaves the ones deskd did
        not start (deskd quitting stops only its own)."""
        ts = []
        for ln in self.links:
            if outside or ln.ours():
                t = threading.Thread(target=ln.stop, args=(wait,), daemon=True)
                t.start()
                ts.append(t)
            else:
                ln.want = False
        for t in ts:
            t.join()
        self.fresh()
