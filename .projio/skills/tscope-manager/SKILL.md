---
name: tscope-manager
description: >
  TensorScope's manager: the adapter for the project-manager core. Use when the
  user asks for an overview of TensorScope work (viewer feature/perf batches on
  the frontend and backend, branch and verification-gate state, and issues or
  notes arriving from other projects such as pixecog), or opens the standing
  `tscope-manager` session. Loads the core first.
metadata:
  short-description: TensorScope adapter for the project-manager core
  tags: [manager, orchestration, adapter]
---

# tscope-manager: the adapter

**Load the core first:** the `project-manager` skill
(`.claude/skills/project-manager/SKILL.md`). This file only fills in what is
specific to TensorScope; the core's rules are not repeated here. Machine keys
are in `.projio/manager.yml`.

## Names

- Standing manager: `tscope-manager`.
- Work sessions: `tscope-<unit> · <CODE> · <item>`, for example
  `tscope-frontend · OVR · channel overscan`; the code is the kickoff's on the
  board. Units are those in `.projio/manager.yml` (frontend, backend, docs,
  bench).
- Messaging: the standing manager keeps Remote Control on (the core's Start
  and Messaging); other machines are reached by exact session name, by a
  `[from tensorscope]` note only when that fails.
- Opener: `projio-orient` (plus CLAUDE.md's documentation map), then the
  kickoff's handoff via `note_resolve(note_id=…)` (handoffs are notio notes,
  `note_list(note_type="handoff")`). Wrap: `session-wrap`, ending with the
  three-line report to `tscope-manager`.
- Working copy: `/storage2/arash/projects/tensorscope` (the main clone;
  current branch `feat/longfile-neuroscope`, trunk `master` — no `main`).
  A second worktree `/storage2/arash/projects/tensorscope-npix` carries the
  npix branches; npix-branch kickoffs run there, never in the main clone.
  Fresh git worktrees lack `frontend/node_modules`, so frontend work shares
  an existing checkout instead of a new worktree.
- Starting sessions: on the user's go for a kickoff, the manager starts it
  with `start_session` where the client has it (the core's Levels,
  Dispatcher): nested, fresh, the kickoff as the prompt, sharing
  `/storage2/arash/projects/tensorscope` with the "touch only your files,
  commit by path, switch no branch" line. Without the tool, the user pastes
  the kickoff.
- Sidebar: the manager files itself in the section `managers` (the core's
  Start).

## Board

`.scratch/tscope-manager-board.md` (gitignored). Refresh with `round.py
board`, open it with `show_pane(pane="file",
path=".scratch/tscope-manager-board.md")`. Delegate opens with
**Recommended now** (the kickoffs to start next, in order, each with its
reason, then what to hold); keep it current every round. Other managers in
Sync: `projio-manager` (owns the project-manager core / projio-workflow
plugin), `worklog-manager` (cross-project, when it runs), `pix-manager`
(pixecog, the main source of incoming issues).

**Decisions (drill).** Record each answer, dated, in the notio note or
handoff the decision is about (`note_update`); design decisions land in the
relevant `docs/design/*.md` or ADR. Relay it to the session concerned.

## Units of work and where their state lives

| Unit | State lives in |
|---|---|
| frontend | `frontend/src` (+ vitest suites in place); gates: `pixi run frontend-test`, `pixi run bash -c "cd frontend && npx tsc -b"` |
| backend | `src/tensorscope`, `tests/`; gate: `pixi run test` (PYTHONPATH=src) |
| docs | `docs/` (ADRs, design docs, `docs/log/*` notio notes), CLAUDE.md, README, CHANGELOG |
| bench | `bench/` (nav_audit, serve launchers), `scripts/` |

**Incoming.** Notio notes in `docs/log/issue` and `docs/log/idea`; a note
titled `[from <project>] …` (pixecog is the usual sender) is incoming.
Handoffs are notio handoff notes in `docs/log/handoff`.

## What belongs to the sessions (the manager never edits)

- Everything under the units' paths: `frontend/`, `src/`, `tests/`,
  `bench/`, `scripts/`, and design docs a session is drafting.
- The working tree usually carries live uncommitted work (it does now, on
  `feat/longfile-neuroscope`): never commit, stash or clean it.

## Collision unit

The unit (frontend / backend / docs / bench). frontend is the usual
collision — most view work touches `frontend/src`. The main clone is also a
shared checkout with a pinned branch: sessions there commit by path and
switch no branch; anything that needs another branch runs in its own
worktree (backend-only) or in `tensorscope-npix` (npix branches).

## Integration (only when the user asks)

1. Merge the feature branch into `master` in the main clone (never push
   unasked; branches live: `feat/longfile-neuroscope`,
   `feat/npix-event-tooling-p1`).
2. Gates: `pixi run test` · `pixi run frontend-test` · `pixi run bash -c
   "cd frontend && npx tsc -b"`; a render-affecting change also needs
   `/verify-ui` (jsdom can't prove a canvas paints).
3. Rebuild the served bundle with `pixi run frontend-build` (it overwrites
   `src/tensorscope/static/` — stale static shadows fresh dist on :8000).

Push: only when the user asks (decided 2026-11-24).

## TensorScope-specific round sections

- **Branch state:** `git -C /storage2/arash/projects/tensorscope branch -v`
  — which feature branches are ahead of `master`, and what the shared
  clone's checked-out branch is right now.
- **Live servers:** is anything serving on :8000 (FastAPI) or :5173 (vite)?
  (`ss -tlnp 2>/dev/null | grep -E ':(8000|5173)'`). Agents cannot launch
  the live app (the foreground launcher is SIGTERM-killed); only report,
  never kill — a human starts/stops these, via `make dev-ui` /
  `make audit-ui` (screen) or `setsid … & disown`.
- **Verification debt:** open `/verify-ui` obligations named in the newest
  handoffs (changes that pass tests but were never seen to paint).

## Not the manager's

- Editing code, tests, or the frontend bundle; running `/ultra-batch` or
  workflows (user opt-in only).
- Launching or killing the live servers and the long-lived vite on :5173
  (tensorscope-npix) — protected.
- Merging or pushing branches without the user's word; `data/` and the
  real-data launchers' datasets.
