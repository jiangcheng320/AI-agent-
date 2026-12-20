# Daily preparation operations

These scripts were copied from `/workspace/daily_run` into the `cctv-sources`
development branch so changes can be reviewed and tested before promotion.
The current live scripts and the backup in `/workspace/ttauto_export/daily_run_snapshot`
remain untouched.

## Completion status fix

The Dec 4 run produced 1 READY draft against a target of 5. The old
orchestrator reported `pool_or_limit_exhausted` but returned success. The
candidate now uses exit code `3` for any run below the target, `2` for the
existing cost-cap condition, and `0` only when the full target is reached.
No content gate was loosened, and no candidate or attempt limit was increased.

## Safety and promotion

The scripts contain fixed production paths by design. The preparation script
and executable hooks refuse execution until they are promoted to
`/workspace/daily_run` (and `/workspace/daily_run/hooks`). Do not run them from
this development checkout.
Promotion is a separate operator step after review. The daily runtime's `env.sh`,
keys, task database, outputs, logs, and backups are not part of this source
directory.

## Offline checks

```sh
PYTHONPATH=ops/hooks python3 -m unittest -v test_orchestrate_completion
PYTHONPATH=ops/hooks python3 ops/hooks/test_task_exception_guard.py
bash -n ops/daily_prepare.sh
```

These checks do not invoke the model, collect news, access Toutiao, or publish.
