# Claims board

## Purpose

Codex, Claude Code and human collaborators reserve repository paths before editing. One board is shared across branches, worktrees and clones that use the same Git remote. An agent can review code without reserving it.

## Structure

- `board.py` runs the board commands with Git and Python 3.9 or later.
- `test_board.py` exercises the workflow against a disposable Git remote.
- The `coordination/claims` branch contains the live `claims.md` and its state. Browse that branch on your Git host or run `status` for the current Markdown. Use the client for updates.
- The client uses the `origin` push URL. A repo that needs a separate private board can commit `claims/remote` containing one canonical, credential-free Git URL. Every participating checkout must use the same destination.

## Conventions

1. Read the board. Use a unique session owner such as `codex-web-42` or `claude-web-42`, a short task description and the smallest appropriate repository-relative path scopes. Include affected tests, generated files and both sides of renames. Use literal paths. A directory covers all descendants and `.` covers the repository. Claim symlink targets by their actual repository paths before editing through a link.
2. Wait for `claim` to return an ID before editing. If a requested path overlaps an active claim, coordinate with its owner. Keep unrelated changes in their own worktree. Check the working diff before editing and preserve changes already present there.
3. Use `extend` before touching paths outside the current claim. Use `heartbeat` when work pauses or stretches across sessions. A claim idle for two hours remains held. The repo owner can authorize `release` after confirming the previous writer has stopped and deciding what to do with any changes. The approval text is an audit record and depends on collaborators respecting the owner’s decision.
4. Close after the change lands or the integrator accepts the handoff. Record the exact checks and results, including any skipped checks, and the commit, PR or worktree when applicable. For an abandoned task with no outstanding edits, the holder can close it with a note describing the disposition. Recheck the current board before proceeding after a command failure or session interruption.

Use safe task descriptions and evidence. Board history has the same visibility as its Git remote. Use a private coordination remote for a public repo if metadata is private. Store evidence that includes secrets, customer records or sensitive material in the repo’s approved system and refer to it using an approved identifier.

### Repository workflow

This board and its Git history are public. Use public-safe owner labels, paths, task summaries and proof. Refer only to public commits, checks or issues. For work with private metadata, have the owner serialize edits through an approved private channel.

## Interfaces

Run commands from the code checkout. Before introducing parallel work, the repo owner initializes the board once using a Git identity that can create and update the branch. Both agents need Git credentials that work in a temporary Git repository and permission to update the same ref. Repo-only credential configuration may need to be supplied through the environment or a standard credential helper.

```sh
python3 claims/board.py init
python3 claims/board.py status
python3 claims/board.py claim --owner codex-web-42 --task 'Update the public landing page' 'src/app/(marketing)/page.tsx'
python3 claims/board.py extend --owner codex-web-42 CLAIM_ID 'src/app/(marketing)/page.test.tsx'
python3 claims/board.py heartbeat --owner codex-web-42 CLAIM_ID
python3 claims/board.py done --owner codex-web-42 --proof 'PR 123 accepted. Landing-page tests passed.' CLAIM_ID
```

For an owner-approved release after a session stops:

```sh
python3 claims/board.py release --approval 'Repo owner approved in task WEB-42' --proof 'Previous session stopped. Integrator has the partial changes.' CLAIM_ID
```

Use the usual repository checks and review process for code changes. The shared board guards requests made through this client and relies on people and agents following the workflow for their edits. While board access is unavailable, work read-only or have the repo owner serialize writers. Board updates use an exact expected Git ref and add a single child commit. The code branches and the orphan board branch have separate histories. View older closed claims in the board’s Git history.

Run the focused check with `python3 claims/test_board.py`.

## Learnings

- 2026-12-13. A separate clone or hosted job needs a shared remote. The Markdown file in a code checkout has that checkout’s own update history.
