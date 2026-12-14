#!/usr/bin/env python3
"""Reserve repository paths on a shared Git-backed Markdown board."""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import unicodedata
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path


REF = "refs/heads/coordination/claims"
RECENT_CLOSED = 50
GIT_TIMEOUT = 30


class BoardError(Exception):
    pass


def git(directory, *args, data=None, check=True):
    env = os.environ.copy()
    for key in (
        "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE",
    ):
        env.pop(key, None)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["LC_ALL"] = "C"
    try:
        result = subprocess.run(
            ["git", "-C", str(directory), *args], input=data, encoding="utf-8",
            capture_output=True, timeout=GIT_TIMEOUT, env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise BoardError(f"git {args[0]} could not complete. Check board access and rerun status.") from error
    if check and result.returncode:
        raise git_error(args[0], result)
    return result


def git_error(operation, result):
    detail = (result.stderr or result.stdout).strip()
    detail = re.sub(r"(https?://)[^/\s]+@", r"\1[redacted]@", detail)
    return BoardError(f"git {operation} failed: {detail}")


def text_arg(value):
    value = value.strip()
    if not value or not value.isprintable():
        raise argparse.ArgumentTypeError("Supply a nonempty, single-line value.")
    return value


def scope_arg(value):
    if value == ".":
        return value
    path = value.removesuffix("/")
    if (
        not path.isprintable() or "\\" in path or path != path.strip()
        or any(part in ("", ".", "..") for part in path.split("/"))
    ):
        raise argparse.ArgumentTypeError(f"Use a literal repository-relative path: {value!r}")
    return path


def path_key(path):
    return unicodedata.normalize("NFC", path).casefold()


def overlaps(first, second):
    first, second = path_key(first), path_key(second)
    return (
        "." in (first, second) or first == second
        or first.startswith(second + "/") or second.startswith(first + "/")
    )


def now():
    return datetime.now(timezone.utc).replace(microsecond=0)


def span(value):
    delimiter = "`" * (1 + max((len(run) for run in re.findall(r"`+", value)), default=0))
    return f"{delimiter} {value} {delimiter}"


def render(state):
    lines = ["# Claims board", "", "Updated by `claims/board.py`. Times use UTC."]
    for heading, rows in (
        ("Active", [row for row in state if row["state"] == "active"]),
        ("Recently closed", [row for row in state if row["state"] != "active"]),
    ):
        lines.extend(["", f"## {heading}", ""])
        if not rows:
            lines.append("None.")
        for row in rows:
            paths = ", ".join(span(path) for path in row["paths"])
            lines.extend([
                f'- {span(row["id"])} {span(row["state"])} {span(row["owner"])} '
                f'on {span(row["work"])} for {span(row["task"])}',
                f'  - Paths {paths}',
                f'  - Started {row["started"]} · Updated {row["updated"]}',
            ])
            if row["state"] != "active":
                lines.append(f'  - Evidence {span(row["proof"])}')
            if row.get("approval"):
                lines.append(f'  - Owner approval {span(row["approval"])}')
    return "\n".join(lines) + "\n"


def remote_url(root):
    override = root / "claims" / "remote"
    if override.is_file():
        remote = override.read_text(encoding="utf-8").strip()
        if not remote or any(character.isspace() for character in remote):
            raise BoardError("claims/remote must contain one canonical Git URL.")
        return remote
    remote = git(root, "remote", "get-url", "--push", "origin").stdout.strip()
    if ":" not in remote:
        return str((root / remote).resolve())
    return remote


def read_board(scratch, remote, *, allow_missing=False):
    if allow_missing:
        result = git(scratch, "ls-remote", "--exit-code", "--refs", "--", remote, REF, check=False)
        if result.returncode == 2:
            return "", []
        if result.returncode:
            raise git_error("ls-remote", result)
    git(scratch, "fetch", "--quiet", "--no-tags", "--depth=1", "--", remote, REF)
    tip = git(scratch, "rev-parse", "--verify", "FETCH_HEAD^{commit}").stdout.strip()
    data = json.loads(git(scratch, "show", f"{tip}:state.json").stdout)
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("claims"), list):
        raise BoardError("The claims board has an unsupported format.")
    return tip, data["claims"]


def publish(scratch, remote, tip, state, message):
    state_blob = json.dumps({"version": 1, "claims": state}, ensure_ascii=False, indent=2) + "\n"
    tree_entries = []
    for name, content in (("claims.md", render(state)), ("state.json", state_blob)):
        digest = git(scratch, "hash-object", "-w", "--stdin", data=content).stdout.strip()
        tree_entries.append(f"100644 blob {digest}\t{name}\n")
    tree = git(scratch, "mktree", data="".join(tree_entries)).stdout.strip()
    parent = ["-p", tip] if tip else []
    commit = git(
        scratch, "-c", "user.name=Claims Board", "-c", "user.email=claims-board@users.noreply.github.com",
        "-c", "commit.gpgSign=false", "commit-tree", tree, *parent, "-m", message,
    ).stdout.strip()
    # Use the exact observed tip, including an empty tip for initial creation.
    result = git(
        scratch, "push", "--porcelain", "--no-follow-tags", f"--force-with-lease={REF}:{tip}",
        "--", remote, f"{commit}:{REF}", check=False,
    )
    if result.returncode == 0:
        return True
    if "(stale info)" in result.stdout or "cannot lock ref" in result.stderr:
        return False
    raise git_error("push", result)


def reserve(state, paths, claim_id):
    for row in state:
        if row["state"] == "active" and row["id"] != claim_id:
            for wanted in paths:
                for held in row["paths"]:
                    if overlaps(wanted, held):
                        raise BoardError(f"{wanted} overlaps {held}, held by {row['owner']} ({row['id']}).")


def apply_change(args, state, claim_id, work):
    timestamp = now().isoformat()
    if args.action == "claim":
        reserve(state, args.paths, claim_id)
        state.append({
            "id": claim_id, "owner": args.owner, "work": work, "task": args.task,
            "paths": list(dict.fromkeys(args.paths)), "started": timestamp,
            "updated": timestamp, "state": "active",
        })
        return

    row = next((entry for entry in state if entry["id"] == claim_id), None)
    if row is None or row["state"] != "active":
        raise BoardError(f"No active claim with ID {claim_id}.")
    if args.action != "release" and row["owner"] != args.owner:
        raise BoardError(f"Claim {claim_id} is owned by {row['owner']}.")
    if args.action == "extend":
        reserve(state, args.paths, claim_id)
        row["paths"] = list(dict.fromkeys([*row["paths"], *args.paths]))
    elif args.action in ("done", "release"):
        row["state"] = "done" if args.action == "done" else "released"
        row["proof"] = args.proof
        if args.action == "release":
            row["approval"] = args.approval
    row["updated"] = timestamp


def run(args, scratch, root, remote):
    if args.action == "status":
        _, state = read_board(scratch, remote)
        print(render(state), end="")
        stale_before = now() - timedelta(hours=2)
        for row in state:
            if row["state"] == "active" and datetime.fromisoformat(row["updated"]) <= stale_before:
                print(f"Idle for at least two hours and still held: {row['id']} ({row['owner']})", file=sys.stderr)
        return

    claim_id = uuid.uuid4().hex if args.action == "claim" else getattr(args, "id", "")
    work = ""
    if args.action == "claim":
        work = git(root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        if work == "HEAD":
            work = git(root, "rev-parse", "--short", "HEAD").stdout.strip()

    for _ in range(5):
        tip, state = read_board(scratch, remote, allow_missing=args.action == "init")
        if args.action == "init" and tip:
            print(f"Board already initialized at {REF}.")
            return
        if args.action != "init":
            apply_change(args, state, claim_id, work)
        active = [row for row in state if row["state"] == "active"]
        closed = sorted((row for row in state if row["state"] != "active"), key=lambda row: row["updated"])
        message = f"Update claims board ({args.action} {claim_id})" if claim_id else "Initialize claims board"
        if publish(scratch, remote, tip, active + closed[-RECENT_CLOSED:], message):
            print(claim_id if claim_id else f"Initialized {REF}.")
            return
    raise BoardError("The board changed repeatedly. Refresh status and retry before editing.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("init", help="Create the shared board on the canonical remote")
    commands.add_parser("status", help="Read the current board")
    claim = commands.add_parser("claim", help="Reserve one or more repository-relative paths")
    claim.add_argument("--owner", required=True, type=text_arg)
    claim.add_argument("--task", required=True, type=text_arg)
    claim.add_argument("paths", nargs="+", type=scope_arg)
    for name in ("extend", "heartbeat", "done", "release"):
        command = commands.add_parser(name)
        if name == "release":
            command.add_argument("--approval", required=True, type=text_arg)
        else:
            command.add_argument("--owner", required=True, type=text_arg)
        if name in ("done", "release"):
            command.add_argument("--proof", required=True, type=text_arg)
        command.add_argument("id", type=text_arg)
        if name == "extend":
            command.add_argument("paths", nargs="+", type=scope_arg)
    args = parser.parse_args()

    try:
        root = Path(git(Path.cwd(), "rev-parse", "--show-toplevel").stdout.strip())
        remote = remote_url(root)
        with tempfile.TemporaryDirectory(prefix="claims-board-") as scratch:
            git(scratch, "init", "--quiet", "--bare", "--template=")
            run(args, scratch, root, remote)
    except (BoardError, KeyError, TypeError, ValueError, OSError) as error:
        print(f"Claims board: {error}", file=sys.stderr)
        if args.action in ("claim", "extend"):
            print("Confirm ownership with status before editing any requested path.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
