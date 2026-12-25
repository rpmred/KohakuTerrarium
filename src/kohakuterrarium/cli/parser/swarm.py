"""Argument parser for ``kt swarm`` orchestration commands."""

from __future__ import annotations

from typing import Any


def add_swarm_subparser(subparsers: Any) -> None:
    """Register ``kt swarm`` and its subcommands."""
    swarm = subparsers.add_parser(
        "swarm",
        help="Manage Jetski-compatible swarm boards, workers, fenced tasks, facts, and fleet plists",
    )
    swarm.add_argument(
        "--dir",
        dest="board_dir",
        default=".kt-swarm",
        help="Directory holding board.jsonl and board_state.json (default: .kt-swarm)",
    )
    swarm.add_argument(
        "--swarm-id",
        default="default",
        help="Swarm identifier (default: default)",
    )
    sub = swarm.add_subparsers(dest="swarm_action", metavar="ACTION")

    init_p = sub.add_parser("init", help="Initialize a swarm board")
    init_p.add_argument("--coordinator", default="coordinator")
    init_p.add_argument("--title", default="")

    sub.add_parser("status", help="Show swarm roster and unread counts")

    add_p = sub.add_parser("add", help="Add one or more workers")
    add_p.add_argument("name", help="Worker name (or base name with --n/--tasks)")
    add_p.add_argument("brief", help="Initial assignment posted to the board")
    add_p.add_argument("--actor", default="coordinator")
    add_p.add_argument("--role", default="worker")
    add_p.add_argument("--model", default="inherit")
    add_p.add_argument("--n", type=int, default=1)
    add_p.add_argument("--tasks", nargs="*", default=None)

    kill_p = sub.add_parser("kill", help="Permanently kill a worker")
    kill_p.add_argument("name")
    kill_p.add_argument("--actor", default="coordinator")

    post_p = sub.add_parser("post", help="Post a typed message to the board")
    post_p.add_argument("--author", default="coordinator")
    post_p.add_argument("--kind", default="fyi")
    post_p.add_argument("--channel", default="")
    post_p.add_argument("text")

    read_p = sub.add_parser("read", help="Read unread messages for a member")
    read_p.add_argument("member")
    read_p.add_argument("--peek", action="store_true", help="Do not advance cursor")

    invite_p = sub.add_parser("invite", help="Mint a 1-use standing fleet invite")
    invite_p.add_argument("name")
    invite_p.add_argument("--ttl", type=float, default=86400.0)

    plist_p = sub.add_parser(
        "fleet-plist",
        help="Generate a macOS launchd LaunchAgent plist for a standing fleet member",
    )
    plist_p.add_argument("name", help="Fleet member name")
    plist_p.add_argument("--board-url", required=True, help="ABB or KT board URL")
    plist_p.add_argument("--workspace", required=True, help="Member working directory")
    plist_p.add_argument("--invite", default="", help="Optional 1-use invite code")
    plist_p.add_argument("--out", default="", help="Write plist (mode 0600) to path")
