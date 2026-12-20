"""Initialize empty staging databases only after isolated deployment preflight."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3

from ops.deployment_preflight import (_directory, _profile, _read_staging_config,
                                      _staging_bytes, _unique, _invalid, preflight)

ACCOUNT = 'staging-only'
ENVELOPE = 'zero-budget'
DATABASES = {'queue.sqlite': 'tasks', 'history.sqlite': 'bundles',
             'budget.sqlite': 'attempts', 'proposals.sqlite': 'proposals'}


def _no_overrides():
    if any(k.upper().startswith('TTAUTO_') and v for k, v in os.environ.items()):
        raise ValueError('runtime overrides present')


def _effective_config(config, state, expected):
    if config.raw != expected:
        raise ValueError('loaded configuration differs from canonical staging plan')
    for actual, wanted in ((config.db_path, state / 'queue.sqlite'),
                           (config.media_dir, state / 'media'),
                           (config.app.log_dir, state / 'logs'),
                           (config.quality.audit_dir, state / 'review')):
        if Path(actual).resolve() != wanted:
            raise ValueError('effective path differs from staging plan')
    if config.app.mode != 'dry_run' or config.publisher.session_state != '':
        raise ValueError('unsafe effective mode')
    for value in (config.publisher.enabled, config.scheduler.enabled, config.scheduler.collect_on_daily,
                  config.scheduler.collect_enabled, config.llm.enabled, config.llm.allow_local_model_config,
                  config.media.download_enabled, config.official.enabled, config.news.enabled,
                  config.notify.enabled, config.quality.network_verification):
        if value is not False:
            raise ValueError('unsafe effective switch')
    if config.collector.sources or config.official.sources or config.news.sources:
        raise ValueError('effective source list must be empty')
    for value in (config.pipeline.require_quality_check, config.pipeline.require_fact_check,
                  config.pipeline.require_rights_check, config.quality.enabled,
                  config.quality.require_ai_label, config.quality.high_risk_requires_human,
                  config.llm.forbid_unverified_specifics):
        if value is not True:
            raise ValueError('effective safety switch missing')
    for value in (config.limits.daily_target, config.limits.article_target, config.limits.micro_post_target,
                  config.limits.video_target, config.limits.publish_daily_cap, config.scheduler.max_model_calls_per_run):
        if type(value) is not int or value != 0:
            raise ValueError('nonzero staging allowance')


def _load_config(path, state, expected):
    from ttauto.config import load_config
    config = load_config(path, use_env=False)
    _effective_config(config, state, expected)
    _no_overrides()
    return config


def _initialize_databases(state, config):
    from ttauto import db_guard, operations_history, spend_budget, operations_experiment
    from ttauto.queue import TaskQueue
    _no_overrides()
    path = state / 'queue.sqlite'
    if db_guard.same_file(path, db_guard.PRODUCTION_DB):
        raise ValueError('production database refused')
    db_guard.mark_as_test(path)
    with TaskQueue(path, busy_timeout_ms=config.database.busy_timeout_ms,
                   journal_mode=config.database.journal_mode, max_attempts=config.queue.max_attempts,
                   recover_running_to=config.queue.recover_running_to,
                   recover_publishing_to=config.queue.recover_publishing_to,
                   timezone=config.app.timezone) as queue:
        if queue.read_only:
            raise ValueError('test queue not writable')
        queue.init_db()
        if db_guard.missing_schema(queue.conn, queue._REQUIRED_SCHEMA):
            raise ValueError('queue schema incomplete')
    operations_history.initialize(state / 'history.sqlite')
    spend_budget.initialize(state / 'budget.sqlite', ACCOUNT, ENVELOPE, 0)
    operations_experiment.initialize(state / 'proposals.sqlite')
    if operations_history.list_bundles(state / 'history.sqlite'):
        raise ValueError('unexpected archive records')
    budget = spend_budget.snapshot(state / 'budget.sqlite', ACCOUNT, ENVELOPE)
    if budget['cap_fen'] != 0 or budget['remaining_admission_fen'] != 0 or budget['blocked'] is not True:
        raise ValueError('zero budget not enforced')


def _check_databases(state):
    for filename, table in DATABASES.items():
        path = state / filename
        if path.is_symlink() or not path.is_file():
            raise ValueError('staging database missing')
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
            db.execute('PRAGMA query_only=ON')
            if db.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
                raise ValueError('database integrity check failed')
            if db.execute(f'SELECT count(*) FROM {table}').fetchone() != (0,):
                raise ValueError('new database unexpectedly contains records')
    with closing(sqlite3.connect((state / 'budget.sqlite').as_uri() + '?mode=ro', uri=True)) as db:
        if db.execute('SELECT account_id,envelope_id,cap_fen FROM envelope').fetchall() != [(ACCOUNT, ENVELOPE, 0)]:
            raise ValueError('unexpected budget identity or amount')


def initialize(profile, checkout, state_root, commit, staging_config):
    """Explicit first initialization only; failed or existing state is never reused."""
    _no_overrides()
    profile = _profile(profile)
    root, state = _directory(checkout), _directory(state_root)
    if preflight(profile, root, state, commit, staging_config=staging_config)['status'] != 'PRECHECK_OK_NOT_AUTHORIZED':
        raise ValueError('deployment precheck blocked')
    expected = _staging_bytes(profile, state, commit)
    if _read_staging_config(staging_config, root, state) != expected:
        raise ValueError('staging configuration changed')
    config = _load_config(staging_config, state, json.loads(expected))
    if next(state.iterdir(), None) is not None:
        raise ValueError('new empty state required')
    marker = state / 'INCOMPLETE'
    with marker.open('x', encoding='utf-8') as stream:
        stream.write('Staging initialization incomplete. Do not start.\n')
        stream.flush()
        os.fsync(stream.fileno())
    if set(state.iterdir()) != {marker}:
        raise ValueError('staging directory changed')
    for name in ('logs', 'media', 'review', 'archive_objects', 'bill_objects'):
        (state / name).mkdir(mode=0o700)
    _initialize_databases(state, config)
    _check_databases(state)
    report = {'schema': 'staging-initialization-v1', 'status': 'EMPTY_DATABASES_INITIALIZED_NOT_AUTHORIZED',
              'source_commit': commit, 'mode': profile['mode'], 'role': profile['role'],
              'databases': list(DATABASES), 'account_id': ACCOUNT, 'envelope_id': ENVELOPE,
              'cap_fen': 0, 'deployment_authorized': False, 'service_start_authorized': False,
              'network_isolation_verified': False, 'production_ready': False}
    with (state / 'initialization.json').open('x', encoding='utf-8') as stream:
        json.dump(report, stream, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    marker.unlink()
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('profile', 'checkout', 'state_root'):
        parser.add_argument(name, type=Path)
    parser.add_argument('commit')
    parser.add_argument('staging_config', type=Path)
    parser.add_argument('--initialize', action='store_true', required=True)
    args = parser.parse_args(argv)
    try:
        with args.profile.open('rb') as stream:
            raw = stream.read(16385)
        if len(raw) > 16384:
            raise ValueError('profile too large')
        report = initialize(json.loads(raw.decode('utf-8'), object_pairs_hook=_unique, parse_constant=_invalid),
                            args.checkout, args.state_root, args.commit, args.staging_config)
    except (Exception, KeyboardInterrupt):
        print(json.dumps({'status': 'BLOCKED_OR_INCOMPLETE', 'deployment_authorized': False}))
        return 1
    print(json.dumps(report, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
