---
name: ttauto-daily-prep
description: Use when the user asks to inspect or improve this CCTV-sourced Toutiao daily-preparation project, review its generated drafts, or check its preparation status. This skill prepares and verifies drafts only; it does not publish to Toutiao.
---

# TTAuto daily preparation

Use this skill for the copied project in the current workspace. Treat the
original daily runner and the fixed production version as read-only.

## Boundaries

- Do not read `~/.config/ttauto/secrets/`, environment key values, or key-loader
  files. Let the application load credentials when the user explicitly asks
  for a real model-backed run.
- Do not enable the publisher or scheduler, log in to Toutiao, or publish.
- Do not run `ops/daily_prepare.sh` or any script under `ops/hooks/` from this
  development checkout. Those copies are intentionally inert and contain
  production paths; promotion requires the operator to place them under
  `/workspace/daily_run` after review.
- Do not change `/workspace/daily_run/repo_632cd35` or `/workspace/daily_run`
  while working on the development copy.

## Workflow

1. Read `PROJECT_STATUS.md`, `README.md`, and `ops/README.md` before changing
   behavior. Preserve the project's fail-closed content, source, and rights
   checks.
2. For a draft review, inspect the selected output's body, manifest, and gate
   evidence together. Report READY separately from published; READY is only a
   checked draft.
3. For operations changes, run the offline tests documented in `ops/README.md`
   when the user asks for verification. Never run the live preparation flow as
   a test.
4. Report the number of READY drafts against the configured target. A shortfall
   is an incomplete run even if the loop stopped normally.

## Related GitHub skills

The upstream `mf-yang/toutiao-ops` project focuses on creator-account actions
such as publishing and analytics. Do not use it to bypass this project's
publisher gate. Content-writing or extraction skills may inform a future
adapter, but must not replace source verification or the local compliance gate.
