"""Check of the site map (docs/deploy.md#site-map): what of it cannot be used, and which libraries
z/OS does not give.

    python -m rosetta.agent.site_map_check [--system SYSTEM] [--read [--from N]]

Run in the agent pod, with the pod's environment. Without `--read` nothing is asked of z/OS. With
it, each different library is listed once through the bridge, as a chat's `member_list` is, one
after the other. Where the security product decides, a library that does not exist and one the
z/OS user may not read can look the same, and each counts against the limits the chats share
(mcp/refused_names.py): the run therefore stops after `REFUSED_MAX` of them, at the first other
fault, and says where to go on. The limit itself is unchanged, and a library that was listed
costs the chats no count afterwards. Printed are places in the file and systems, never a name.
At a site with several z/OS systems (docs/deploy.md#systems-file) each library is asked for through each
connector of its system, which counts on its own; a system without a connector is named and passed over.
Exit codes: 0 all given, 1 something is not, 2 nothing could be checked, 3 stopped early."""

from __future__ import annotations

import argparse
import hashlib
import sys
from collections.abc import Callable, Iterator

from rosetta.agent.live_state import (
    NAME_REFUSED,
    NOT_CATALOGED_TEXT,
    ZosListing,
    library_request,
    read_named,
)
from rosetta.config import Settings
from rosetta.site_map import SiteMap
from rosetta.zos_names import on_system
from rosetta.zos_systems import ZosSystems

REFUSED_MAX = 2
# This command's own caller tag: its count is not a user's.
CALLER = hashlib.sha256(b"rosetta.agent.site_map_check").hexdigest()
# What a listing's outcome code says of the library; any other code stops the run.
SAYS = {
    None: "given",
    "denied": "not on the bridge's list (ZOS_READ_LIBRARY_ALLOWLIST)",
    "not_found": "not found, or it may not be read",
    "not_readable": "does not exist, or the z/OS user may not read it",
    "not_cataloged": NOT_CATALOGED_TEXT,  # proposed 2026-12-26
    "not_online": "not confirmed on disk, so it is neither listed nor recalled",  # decided 2026-12-29
}


def places(site: SiteMap, only: str = "", systems: ZosSystems | None = None) -> Iterator[tuple[str, str]]:
    """(place in the file, exact library name) once per different library, in the file's order; with several
    systems once per connector, the name on its system."""
    seen: set[tuple[str, str]] = set()
    for system, there in ((one, there) for one in site.systems for there in (systems.names_of(one.name) if systems else ("",))):
        if only and system.name != only:
            continue
        connector = systems.connector_of(there) if systems else None
        found = [(f"roles.{role.name} on {there or system.name}, library {index}", name)
                 for role in site.roles for index, name in enumerate(site.libraries(role, system), start=1)]
        found += [(f"facts on {there or system.name}", name.partition("(")[0]) for name, _ in site.facts_names(system)[:1]]
        for place, name in found:
            if (key := (connector.id if connector else "", name)) not in seen:
                seen.add(key)
                yield place, on_system(there, name)


def check(
    site: SiteMap, listed: Callable[[str], str | None] | None, *, only: str = "", start: int = 1,
    say: Callable[[str], None] = print, systems: ZosSystems | None = None,
) -> int:
    """`listed` lists one library and returns the outcome's code, None when it was given; without it
    only the file is checked."""
    bad = False
    for problem in site.problems():
        bad = True
        say(f"NOT USABLE  {problem}")
    for system in site.systems if systems else ():
        if systems and not systems.names_of(system.name) and only in ("", system.name):
            say(f"NOT ASKED   {system.name}: no connector of the systems file speaks for it")
    todo = list(places(site, only, systems))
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
        refused += code in NAME_REFUSED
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
        return check(site, None, only=args.system, systems=settings.several_systems())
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
        system, _, library = name.rpartition(":")
        asked = library_request({"library": library})
        assert asked is not None  # the map holds only names of this grammar
        one = read_named(settings, bridge, "site-map-check", ZosListing, asked.on(system), CALLER, step=0, max_rows=1,
                         max_chars=200)
        # A list that was cut, here to one row, is a library that was given.
        return None if one.outcome == "truncated" else one.code

    try:
        return check(site, listed, only=args.system, start=args.start, systems=settings.several_systems())
    finally:
        bridge.close()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
