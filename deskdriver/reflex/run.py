"""desk-reflex: run a reflex policy against the desk.  desk-reflex comet --seconds 60 [--debug DIR] [--dry]

Policies are plugins. Two come with deskdriver (comet, generic); any installed package adds more through the entry-point
group "deskdriver.policies": its name is what this command takes, its value a Policy subclass (deskdriver.reflex.runner)
made as Cls(debug_dir=..., dry=..., **params), the --set values. A policy that reads a JSON spec says NEEDS_SPEC = True
and is made as Cls(spec_path, debug_dir=..., dry=...). deskdriver-poe2 is one: `desk-reflex arpg` once it is installed.
"""
import argparse
import logging
import os
import sys
from importlib import import_module
from importlib.metadata import entry_points

from .runner import run

BUILTIN = {"comet": "deskdriver.reflex.comet:CometTag", "generic": "deskdriver.reflex.generic:Generic"}


def policies() -> dict:
    """name -> 'module:Class', the built-in ones first; an installed plugin cannot replace a built-in name."""
    found = dict(BUILTIN)
    for ep in entry_points(group="deskdriver.policies"):
        found.setdefault(ep.name, ep.value)
    return found


def load(ref: str):
    mod, _, cls = ref.partition(":")
    return getattr(import_module(mod), cls)


def main(argv=None):
    known = policies()
    ap = argparse.ArgumentParser(prog="desk-reflex", description="fast game-playing loops on top of deskd",
                                 epilog="policies here: " + ", ".join(sorted(known)) + " (more come from installed plugins)")
    ap.add_argument("game", choices=sorted(known))
    ap.add_argument("--seconds", type=float, default=60)
    ap.add_argument("--url", default=os.environ.get("DESK_URL", "http://127.0.0.1:7777"))
    ap.add_argument("--agent", default=os.environ.get("DESK_AGENT", "reflex"))
    ap.add_argument("--debug", help="directory for annotated frames")
    ap.add_argument("--dry", action="store_true", help="see but never press anything")
    ap.add_argument("--spec", help="a policy that reads a JSON spec (generic): the spec file")
    ap.add_argument("--stop-file", help="stop when this file appears")
    ap.add_argument("--set", action="append", default=[], help="policy parameter, e.g. --set look=1.2")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    params = {}
    for kv in a.set:
        k, v = kv.split("=", 1)
        try:
            params[k] = float(v)
        except ValueError:
            params[k] = v
    if a.debug:
        os.makedirs(a.debug, exist_ok=True)
    cls = load(known[a.game])
    if getattr(cls, "NEEDS_SPEC", False):
        if not a.spec:
            sys.exit(f"{a.game} needs --spec file.json")
        policy = cls(a.spec, debug_dir=a.debug, dry=a.dry)  # a spec policy takes its settings from the spec
    else:
        policy = cls(debug_dir=a.debug, dry=a.dry, **params)
    result = run(policy, seconds=a.seconds, base=a.url, agent=a.agent, stop_file=a.stop_file)
    print(result, policy.status())


if __name__ == "__main__":
    main()
