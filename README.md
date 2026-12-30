# clean-session

A Claude Code skill that cleans up after finished work. Once a PR is merged and its issue closed, it finds the worktree, the local branch, the screenshots and the session scratchpads that are still on your disk, shows them with their size, and deletes them after one confirmation.

It fits workflows where a session starts from an issue and ends in a PR, such as [Matt Pocock's skills](https://github.com/mattpocock/skills).

## Install

```bash
npx skills add Valentin-Droid/clean-session -g -a claude-code
```

You need macOS or Linux, `git`, Python 3.9+, and [`gh`](https://cli.github.com) signed in. On macOS the script uses `lsof`, which ships with the system.

## When it runs

| Situation | What happens |
| --- | --- |
| A PR is merged during a session | Claude starts the skill from its description |
| You say a PR is merged, or ask for a cleanup | Claude starts the skill |
| A PR is merged on github.com with no session open | Nothing, unless you add the reminder below |

### Optional reminder at session start

A `SessionStart` hook can tell Claude that finished work is still on disk. It is read-only, takes one or two seconds, covers PRs merged in the last 14 days, and stays silent on any error.

`npx skills` installs the skill folder only, not hooks. Either add this to `~/.claude/settings.json`:

```json
{
  "hooks": {
    "SessionStart": [
      {
        "matcher": "startup",
        "hooks": [
          {
            "type": "command",
            "command": "python3 ~/.claude/skills/clean-session/scripts/clean_session.py hook",
            "timeout": 10
          }
        ]
      }
    ]
  }
}
```

or install the repository as a plugin, which brings the skill and the hook together (use this instead of `npx skills`, not in addition):

```
/plugin marketplace add Valentin-Droid/clean-session
/plugin install clean-session@clean-session
```

## What counts as finished

- **PR merged.** The local branch tip must be the head of the merged PR, an ancestor of it, or already in the remote base branch. This works for squash and rebase merges. A deleted upstream branch proves nothing and is ignored.
- **Issue closed.** Issues come from GitHub's own PR link. GitHub only creates that link for PRs into the default branch, so the fallbacks are closing keywords in the PR body, then `(#12)` in the PR title and a number in the branch name such as `feature/12-login`. The list says which one was used.

## What is deleted, and what is not

| | Ready after one confirmation | Listed apart, only if you name it | Kept |
| --- | --- | --- | --- |
| Worktree and branch | PR merged, issue closed, clean | No issue linked; `.env`, key or database files with no identical copy in the main checkout; untracked media of unknown origin | Issue open, uncommitted files, commits missing from the PR, another PR open on the branch, active session, process running inside, locked |
| Scratchpad | Every feature branch the session touched is finished | The session never left the default branch | One of its branches is not finished, or the session is active |
| Screenshots in the main checkout | Untracked, taken by a capture command in a session whose work is finished | Any other untracked image or video | Tracked by git, or taken for unfinished work |

If the branch is checked out in the main checkout, the script switches to the PR's base branch before deleting it. Other ignored files in a worktree, such as `node_modules` or build output, go with it.

Never deleted: transcripts in `~/.claude/projects`, the default branch, `main`, `master`, `develop`, `dev`, `trunk`, `staging`, `production`, `gh-pages`, `release/*`, and remote branches.

Deletion takes the IDs from the list you saw. The script scans again first and refuses an item that changed in between.

## Use the script directly

```bash
python3 skills/clean-session/scripts/clean_session.py scan            # read-only
python3 skills/clean-session/scripts/clean_session.py scan --pr 42 --json
python3 skills/clean-session/scripts/clean_session.py clean <ID> ...
```

## Limits

- GitHub only.
- Sessions are matched to branches through Claude Code's local transcripts and its `sessions` directory. Their format is not documented and may change. If the session directory is missing, any session active in the last 30 minutes counts as active.
- A scratchpad whose transcript is gone cannot be matched and is not listed.

## Tests

```bash
python3 tests/test_clean_session.py
```

They build throwaway repositories in a temporary directory with a fake `gh`.

## License

MIT
