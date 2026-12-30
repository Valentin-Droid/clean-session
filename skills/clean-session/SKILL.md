---
name: clean-session
description: Clean up what Claude Code left behind once a PR is merged and its issue closed - worktree, local branch, screenshots, session scratchpads. Use as soon as a PR is merged during the session (by you or the user) or the user says it is, when a clean-session reminder appears at session start, or when the user asks to clean up worktrees, branches, screenshots, scratchpads or disk space from finished work.
allowed-tools: Bash(python3 ${CLAUDE_SKILL_DIR}/scripts/clean_session.py scan*)
---

# Clean session

Work is **finished** when its PR is merged and its issue is closed. The script decides what is finished, from GitHub and git; you present its list, ask once, and pass back the IDs the user accepted. Answer in the user's language.

## 1. Scan

From the main checkout of the repository:

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/clean_session.py" scan --pr <N>
```

Pass `--pr` (repeatable) for the PR that was just merged or that the reminder names. Leave it out when the user wants everything finished in the repository. The scan is read-only and may take 20 seconds on a large repository.

If this session is itself inside the worktree to delete, leave it first: `ExitWorktree` with `action: "keep"` if the session entered it with `EnterWorktree`. Otherwise tell the user to run the skill from the main checkout, and stop.

If the script reports an error, relay it and stop. Its checks are the only basis for a deletion, so there is no manual fallback.

## 2. Show the list and ask once

Show the user, with sizes and the total:

- **READY**: worktrees, branches, scratchpads and screenshots of finished work. When an issue was found by its number in a PR title or branch name, say so: it is a guess the user should be able to correct. When a scratchpad `contains git repositories`, name them: check them for unpushed commits (`git -C <path> log --branches --not --remotes --oneline`) and mention what you find.
- **ASK**, as a separate group: no issue linked, unknown origin, or files that exist nowhere else. Summarise long groups by kind and folder, with counts.
- **KEPT**: one line each, with the reason. For an issue still open, offer to close it and scan again; closing it is the user's call.

Then ask a single question covering the READY group, with ASK items as an explicit extra choice. If READY and ASK are both empty, say so in one line and finish.

The question is what authorises the deletion, however the skill was started. An earlier "clean up when it is merged" authorises the scan, not the list.

## 3. Delete

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/clean_session.py" clean <ID> <ID> ...
```

Pass exactly the accepted IDs. A worktree and its branch go together. Several gigabytes can take minutes: run it in the background then.

The script scans again first and refuses an ID whose content changed. On `REFUSED` or `FAILED`, report the reason and scan again; a new list needs a new answer. Deleting by hand (`rm`, `git worktree remove --force`, `git branch -D`) would skip the checks that protect unsaved work.

## 4. Report

Say what was removed, the space freed, and what was kept and why. Include the `git branch '<name>' <sha>` restore commands the script printed: the commits stay recoverable until git collects them. Deleted worktree files, scratchpads and screenshots are not recoverable.
