"""Check of the site map (docs/deploy.md#site-map): what of it cannot be used, and which libraries
z/OS does not give.

    python -m rosetta.agent.site_map_check [--system SYSTEM] [--read [--from N]]

Run in the agent pod, with the pod's environment. Without `--read` nothing is asked of z/OS. With
it, each different library is listed once through the bridge, as a chat's `member_list` is, one
after the other. Where the security product decides, a library that does not exist and one the
z/OS user may not read look the same, and each counts against the limits the chats share
(mcp/refused_names.py): the run therefore stops after `REFUSED_MAX` of them, at the first other
fault, and says where to go on. The limit itself is unchanged, and a library that was listed
costs the chats no count afterwards. Printed are places in the file and systems, never a name.
Exit codes: 0 all given, 1 something is not, 2 nothing could be checked, 3 stopped early."""

from __future__ import annotations

import argparse
import hashlib
import sys
from collections.abc import Callable, Iterator

from rosetta.config import Settings
from rosetta.site_map import SiteMap

REFUSED_MAX = 2
# This command's own caller tag: its count is not a user's.
CALLER = hashlib.sha256(b"rosetta.agent.site_map_check").hexdigest()
# What a listing's outcome code says of the library; any other code stops the run.
SAYS = {
    None: "given",
    "denied": "not on the bridge's list (ZOS_READ_LIBRARY_ALLOWLIST)",
    "not_found": "not found, or it may not be read",
    "not_readable": "does not exist, or the z/OS user may not read it",
}


def places(site: SiteMap, only: str = "") -> Iterator[tuple[str, str]]:
    """(place in the file, exact library name) once per different library, in the file's order."""
    seen: set[str] = set()
    for system in site.systems:
        if only and system.name != only:
            continue
        found = [(f"roles.{role.name} on {system.name}, library {index}", name)
                 for role in site.roles for index, name in enumerate(site.libraries(role, system), start=1)]
        found += [(f"facts on {system.name}", name.partition("(")[0]) for name, _ in site.facts_names(system)[:1]]
        for place, name in found:
            if name not in seen:
                seen.add(name)
                yield place, name


def check(
    site: SiteMap, listed: Callable[[str], str | None] | None, *, only: str = "", start: int = 1,
    say: Callable[[str], None] = print,
) -> int:
    """`listed` lists one library and returns the outcome's code, None when it was given; without it
    only the file is checked."""
    bad = False
    for problem in site.problems():
        bad = True
        say(f"NOT USABLE  {problem}")
    todo = list(places(site, only))
    if listed is None:
        say(f"{len(todo)} different libraries; --read asks z/OS for each once")
        return 1 if bad else 0
    if start > len(todo):
        say(f"--from is past the last of {len(todo)} libraries; nothing was asked for")
        return 2
    refused = 0
    for number, (place, name) in enumerate(todo, start=1):
        if number < start:
            continue
        code = listed(name)
        if code not in SAYS:
            say(f"STOPPED     {number} {place}: {code}; go on later with --from {number}")
            return 3
        say(f"{'OK         ' if code is None else 'NOT GIVEN  '} {number} {place}: {SAYS[code]}")
        bad = bad or code is not None
        refused += code == "not_readable"
        if refused >= REFUSED_MAX and number < len(todo):
            say(f"STOPPED     after {refused} refused names, so that the chats keep theirs; go on in 15 minutes "
                f"with --from {number + 1}")
            return 3
    return 1 if bad else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check the site map and, with --read, its libraries.")
    parser.add_argument("--system", default="")
    parser.add_argument("--read", action="store_true")
    parser.add_argument("--from", dest="start", type=int, default=1)
    args = parser.parse_args(argv)
    settings = Settings()
    site = settings.site_map()
    if site is None:
        print("no site map in this pod (SITE_MAP_FILE)", file=sys.stderr)
        return 2
    if args.system and args.system not in {one.name for one in site.systems}:
        print("--system is no system of the map", file=sys.stderr)
        return 2
    if not args.read:
        return check(site, None, only=args.system)
    from rosetta.agent.live_state import list_named_library, listing_target
    from rosetta.agent.zowe_mcp import ZoweMCPError, build_zowe_mcp

    bridge = build_zowe_mcp(settings)
    try:
        if bridge is None or "member_list" not in bridge.list_tools():
            print("the bridge offers no member_list (ZOS_READ_ENABLED_TOOLS), so no library can be asked for",
                  file=sys.stderr)
            return 2
    except ZoweMCPError as exc:
        print(f"the bridge did not answer: {exc.code}", file=sys.stderr)
        return 2

    def listed(name: str) -> str | None:
        target = listing_target(name)
        assert target is not None  # the map holds only names of this grammar
        return list_named_library(settings, bridge, "site-map-check", target, CALLER, step=0, max_rows=1,
                                  max_chars=200).code

    try:
        return check(site, listed, only=args.system, start=args.start)
    finally:
        bridge.close()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
