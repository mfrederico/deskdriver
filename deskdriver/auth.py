"""deskd's owner key.

deskd answers on 127.0.0.1, where every program of every user on this computer can reach it, and a sandboxed agent too
when its sandbox shares the network (VoidLux Link's bubblewrap jail does). Without a key any of them could watch the
screen (/stream, /screenshot, /raw) and drive the desktop. So every request but /health carries the owner key:

  - the key lives in ~/.config/deskdriver/owner.key (0600, in a 0700 folder), made by deskd on its first start; only
    this user can read it, and a sandbox that hides the home folder cannot;
  - a program sends it as `Authorization: Bearer <key>` (or `X-Desk-Key: <key>`);
  - a page deskd serves (/, /overlay, /tfjs) is opened once with ?k=<key>, which sets a SameSite=Strict, HttpOnly
    cookie and drops the key from the address; its own requests then carry the cookie.

Every program in this package sends the key by itself: importing `deskdriver` installs a urllib handler that adds it
to requests for deskd's own address and port (DESK_URL, else 127.0.0.1:7777), and to no other address.
DESK_KEY in the environment overrides the file.
"""
import os
import pathlib
import secrets
import urllib.parse
import urllib.request

CONF_DIR = pathlib.Path(os.environ.get("XDG_CONFIG_HOME") or pathlib.Path.home() / ".config") / "deskdriver"
KEY_FILE = CONF_DIR / "owner.key"


def owner_key(create: bool = False) -> str:
    """The owner key: DESK_KEY, else the key file. With create, deskd makes the file when it is missing."""
    env = (os.environ.get("DESK_KEY") or "").strip()
    if env:
        return env
    try:
        return KEY_FILE.read_text().strip()
    except FileNotFoundError:
        if not create:
            return ""
    CONF_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(CONF_DIR, 0o700)
    key = secrets.token_urlsafe(32)
    fd = os.open(KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(key + "\n")
    return key


def _desk_endpoint() -> tuple[set, int]:
    u = urllib.parse.urlparse(os.environ.get("DESK_URL") or "http://127.0.0.1:7777")
    return {"127.0.0.1", "localhost", (u.hostname or "127.0.0.1").lower()}, u.port or 7777


class _KeyHandler(urllib.request.BaseHandler):
    """Adds the owner key to urllib requests for deskd's address and port, and to nothing else."""
    handler_order = 100

    def http_request(self, req):
        hosts, port = _desk_endpoint()
        u = urllib.parse.urlparse(req.full_url)
        if (u.hostname or "").lower() in hosts and (u.port or 80) == port and not req.has_header("Authorization"):
            key = owner_key()
            if key:
                req.add_unredirected_header("Authorization", "Bearer " + key)
        return req


def install() -> None:
    urllib.request.install_opener(urllib.request.build_opener(_KeyHandler()))
