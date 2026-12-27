# DtekParser

DTEK power-outage schedules of two houses (sources `kem` and `krem`) go to Telegram chats and a mini app, next to
the houses' real power. One repo, four parts. Each part's rules are in `.claude/rules/` and load when one of its
files is opened; read them yourself before working on a part any other way.

| Part | Code | Runs as | Rules |
|---|---|---|---|
| server | `app/` | container `dtek-service` at home | `server.md` |
| client | `app/static/page.html` | the mini app page, served by the server and by the reserve | `client.md` |
| deye-reserve | `deye_reserve/` | container `deye-reserve` at home: krem's battery planner | `deye-reserve.md` |
| reserve | `edge/` | Cloudflare workers `dtek-edge` and `dtek-brain`: stand in while home is down | `edge.md` |

## How work is done
- The main session orchestrates on the latest Fable at high effort (`.claude/settings.json`): it plans, briefs,
  verifies, and alone commits, pushes and deploys. It reads only what it needs to brief and verify, and answers
  quick questions itself.
- Implementation, research and review go to `worker` subagents with clean contexts, on the latest Opus at xhigh
  effort (`.claude/agents/worker.md`). Do not pass them another model or effort.
- A brief stands on its own: the goal, the part and its files, the decisions that apply, the check to run, what
  done looks like. Run workers in parallel only on independent work in separate files.
- Accept a result on evidence: read the diff and the check's output. A change that is not trivial is also
  reviewed by a fresh worker, for correctness against the brief.
- Instructions and comments describe the present only. When a decision changes, rewrite its line as if it had
  always been so: no dates, no history, no changelog. The history is `git log`.
- Comments are the exception: write one only where it is critically needed — a constraint, a reason or a quirk
  of an outside system that the code cannot show and that a reader would break without. Never say what the code
  does.

## Commits
- One branch, `main`. `.githooks/` refuses any other (`git config core.hooksPath .githooks`, once per clone).
- One commit per feature, made when the owner accepts the feature as done. Nothing is committed before that, and
  small fixes on the way get no commits of their own. Split a feature into two or three commits only when each is
  a self-contained step that leaves `main` working.
- Message: `<part>: <what changes>`, imperative, at most 72 characters; then a few lines on why, if the subject
  does not say it. Parts: `server`, `client`, `deye-reserve`, `reserve`, `repo`.
- Never amend, rebase or force-push what is pushed. A problem found after shipping is a new commit, shipped the
  same way.

## Done = commit + push + deploy + check
1. `tools/test.sh` passes. It tests the working tree as it is: here when pytest and the dependencies import,
   otherwise in a throwaway container on the home server.
2. Commit and `git push origin main`.
3. Reserve: `tools/cloudflare.py brain show` and `tools/cloudflare.py edge show`; `upload` whichever differs, the
   brain first. Afterwards `show` says `same` for every module.
4. Home: `tools/deploy.sh` (`--dry-run` first lists what would change). It ends with the services' state and health.
5. Report the outputs.

`tools/deploy.sh` (even with `--dry-run`) and `tools/cloudflare.py … upload` refuse unless the checkout is `main`,
has no uncommitted changes to tracked files and equals `origin/main`. Code reaches the server and Cloudflare in no
other way: no scp, rsync, `docker cp`, editing in place or `docker compose build` there. Roll back with
`git revert`, push, deploy.

The home server is `ssh ${DTEK_DEPLOY_HOST:-ubuntu}`, directory `/opt/dtek-service`. The Cloudflare tool takes
`CLOUDFLARE_API_TOKEN` and `CLOUDFLARE_ACCOUNT_ID` from the environment.

## For every part
- The repo and its Actions logs are public: no real address, coordinates, chat id or token in code, tests, commit
  messages or logs. Examples use "вул. Прикладна". The real values live only in the server's `.env` and in the
  workers' secrets.
- `/opt/dtek-service/.env` is configuration, not code: edit it there, then `docker compose up -d --no-build dtek`
  or `reserve` (the compose names of `dtek-service` and `deye-reserve`). Both read the `DEYE_RESERVE_*` panel,
  sun-model and night-hour keys: after changing one of those, recreate both.
- Kept for good on the server — never delete, thin out or rewrite: `data/deye/`, `data/lines-krem.jsonl`,
  `reserve-data/archive/`, `reserve-data/journal-*.jsonl`, `reserve-data/rescued/`.
