"""Operator-facing commands for durable HC identity memory."""

from __future__ import annotations

import argparse
import json
import sys

from . import identity


def cmd_identity(args: argparse.Namespace, store) -> int:
    try:
        if args.identity_cmd == "show":
            payload = identity.context(args.name)
            print(
                json.dumps(
                    {
                        "name": payload.name,
                        "profile": payload.profile,
                        "capsule": payload.capsule,
                        "raw_snapshot": payload.raw_snapshot,
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
            return 0
        if args.identity_cmd == "history":
            print(json.dumps(identity.list_snapshots(args.name), indent=2, sort_keys=True))
            return 0
        if args.identity_cmd == "clear":
            changed = identity.clear(args.name, part=args.part)
            print(
                f"cleared {args.part} memory for {args.name}"
                if changed
                else f"no {args.part} memory found for {args.name}"
            )
            return 0
    except identity.IdentityError as exc:
        print(f"hc identity: {exc}", file=sys.stderr)
        return 1
    raise SystemExit(f"unknown identity subcommand: {args.identity_cmd!r}")
