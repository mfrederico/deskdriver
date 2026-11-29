"""deskdriver: a virtual mouse, keyboard and screen buffer that agents drive over HTTP or MCP."""
__version__ = "0.1.0"

# every request this package makes to deskd carries the owner key (deskdriver/auth.py)
from . import auth as _auth  # noqa: E402
_auth.install()
