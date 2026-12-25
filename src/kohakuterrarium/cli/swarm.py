"""CLI implementation for ``kt swarm`` orchestration commands."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import plistlib
import sys
from pathlib import Path

from kohakuterrarium.terrarium.orchestration import (
    FileBoardStore,
    OrchestrationError,
    SwarmManager,
)


def render_fleet_launchd_plist(
    name: str,
    *,
    board_url: str,
    workspace: str,
    invite: str = "",
    kt_bin: str = "kt",
) -> bytes:
    """Build a macOS launchd LaunchAgent plist matching Jetski's standing fleet semantics."""
    label = f"com.kohakuterrarium.fleet.{name}"
    env = {
        "KT_BOARD_URL": board_url,
        "KT_FLEET_MEMBER": name,
        "KT_FLEET_WORKSPACE": workspace,
    }
    if invite:
        env["KT_BOARD_INVITE"] = invite
    log_dir = str(Path.home() / ".kohakuterrarium" / "fleet" / name)
    payload = {
        "Label": label,
        "ProgramArguments": [kt_bin, "swarm", "status"],
        "WorkingDirectory": workspace,
        "EnvironmentVariables": env,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 30,
        "StandardOutPath": f"{log_dir}/stdout.log",
        "StandardErrorPath": f"{log_dir}/stderr.log",
    }
    return plistlib.dumps(payload)


def _emit(data: object) -> int:
    sys.stdout.write(json.dumps(data, indent=2, sort_keys=True) + "\n")
    return 0


def swarm_cli(args: argparse.Namespace) -> int:
    """Dispatch ``kt swarm`` subcommands."""
    action = getattr(args, "swarm_action", None)
    if not action:
        sys.stderr.write(
            "usage: kt swarm <init|status|add|kill|post|read|invite|fleet-plist>\n"
        )
        return 2

    if action == "fleet-plist":
        blob = render_fleet_launchd_plist(
            args.name,
            board_url=args.board_url,
            workspace=args.workspace,
            invite=args.invite,
        )
        if args.out:
            out_path = Path(args.out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(blob)
            os.chmod(out_path, 0o600)
            return _emit({"written": str(out_path), "mode": "0600"})
        sys.stdout.write(blob.decode("utf-8"))
        return 0

    try:
        board = FileBoardStore(args.board_dir, swarm_id=args.swarm_id)
        if action == "init":
            swarm = SwarmManager(board, coordinator=args.coordinator)
            if args.title:
                swarm.set_title(args.coordinator, args.title)
            return _emit(
                {
                    "swarm_id": board.swarm_id,
                    "coordinator": swarm.coordinator,
                    "title": board.title,
                    "dir": str(Path(args.board_dir).resolve()),
                }
            )

        swarm = SwarmManager(board, coordinator=board.coordinator or "coordinator")
        if action == "status":
            return _emit(
                {
                    "swarm_id": board.swarm_id,
                    "title": board.title,
                    "coordinator": swarm.coordinator,
                    "members": [
                        {
                            "name": e.name,
                            "role": e.role,
                            "model": e.model,
                            "state": e.state.value,
                            "owner": e.owner,
                            "killed": e.killed,
                            "unread": e.unread,
                        }
                        for e in swarm.status()
                    ],
                }
            )
        if action == "add":
            created = asyncio.run(
                swarm.add_worker(
                    args.actor,
                    args.name,
                    args.brief,
                    role=args.role,
                    model=args.model,
                    n=args.n,
                    tasks=args.tasks,
                )
            )
            return _emit({"added": [m.to_dict() for m in created]})
        if action == "kill":
            killed = asyncio.run(swarm.kill_worker(args.actor, args.name))
            return _emit({"killed": killed.to_dict()})
        if action == "post":
            msg = board.post(args.author, args.kind, args.text, channel=args.channel)
            return _emit(msg.to_dict())
        if action == "read":
            msgs = board.read(args.member, advance=not args.peek)
            return _emit({"messages": [m.to_dict() for m in msgs]})
        if action == "invite":
            inv = board.create_invite(args.name, ttl_s=args.ttl)
            return _emit(inv.to_dict())
    except (OrchestrationError, ValueError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 1
    return 2
