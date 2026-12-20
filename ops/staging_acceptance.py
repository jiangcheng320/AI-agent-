"""Explicit empty-node integration acceptance; no scheduler, provider or web server start."""
import argparse
from datetime import date
import hashlib
import importlib.util
import json
from pathlib import Path
import sys

from ops.deployment_preflight import _directory, _unique, _invalid
from ops import staging_initialize as staging


def _bound_checkout(checkout):
    root = _directory(checkout)
    if Path(__file__).resolve().parents[1] != root:
        raise ValueError('acceptance must execute from the selected checkout')
    if Path(staging.__file__).resolve() != root / 'ops/staging_initialize.py':
        raise ValueError('initializer imported from different checkout')
    for name in ('ttauto', 'content_quality'):
        spec = importlib.util.find_spec(name)
        if spec is None or spec.origin is None or Path(spec.origin).resolve() != root / name / '__init__.py':
            raise ValueError('application package imported from different checkout')
    if not sys.dont_write_bytecode:
        raise ValueError('run with -B to preserve verified source tree')
    return root


def _require_empty_snapshot(report):
    if report['schema'] != 'management-snapshot-v1' or report['account_id'] != staging.ACCOUNT or report['read_only'] is not True:
        raise ValueError('unexpected management report identity')
    if any(report[k] is not False for k in ('publish_authorized', 'payment_authorized', 'action_authorized')):
        raise ValueError('unexpected management permission')
    sections = report['sections']
    if set(sections) != {'production', 'finance', 'budget', 'strategy'} or any(s['status'] != 'READ_OK' for s in sections.values()):
        raise ValueError('management section unavailable')
    p, f, b, s = (sections[k]['data'] for k in ('production', 'finance', 'budget', 'strategy'))
    if (p['task_count'] != 0 or p['held_release_count'] != 0 or p['invalid_payload_count'] != 0
            or p['generated_unclassified'] != 0 or p['generated_scripts_by_type'] != dict.fromkeys(('article','micro_post','video'), 0)
            or p['local_ready_candidates_by_type'] != dict.fromkeys(('article','micro_post'), 0)):
        raise ValueError('new queue is not empty')
    if (f['archived_period_coverage_complete'] is not False or f['bundle_count'] != 0
            or f['declared_reconciled_net_fen'] is not None or not f['missing_intervals']):
        raise ValueError('empty archive incorrectly represented')
    budget = b['budget_snapshot']
    if (b['attempt_count'] != 0 or b['complete_locally_matched_cost_fen'] is not None
            or budget['cap_fen'] != 0 or budget['remaining_admission_fen'] != 0 or budget['blocked'] is not True):
        raise ValueError('zero budget incorrectly represented')
    if s['archived_period_coverage_complete'] is not False or s['review_signals_by_type'] is not None or s['action_authorized'] is not False:
        raise ValueError('empty strategy history incorrectly represented')
    if set(report['alerts']) != {'FINANCE_INCOMPLETE', 'BUDGET_ADMISSION_BLOCKED', 'STRATEGY_HISTORY_INCOMPLETE'}:
        raise ValueError('unexpected empty-node alerts')


def _db_hashes(state):
    return {name: hashlib.sha256((state / name).read_bytes()).hexdigest() for name in staging.DATABASES}


def accept(profile, checkout, state_root, commit, config_path, day):
    root = _bound_checkout(checkout)
    state = _directory(state_root)
    if date.fromisoformat(day).isoformat() != day:
        raise ValueError('invalid acceptance date')
    result = staging.initialize(profile, root, state, commit, config_path)
    if result['status'] != 'EMPTY_DATABASES_INITIALIZED_NOT_AUTHORIZED' or result['deployment_authorized'] is not False:
        raise ValueError('staging initialization not verified')
    marker = state / 'ACCEPTANCE_INCOMPLETE'
    with marker.open('x', encoding='utf-8') as stream:
        stream.write('Integration not verified. Do not start.\n')
    from ttauto.management_snapshot import management_snapshot
    from ttauto.management_html import render
    before = _db_hashes(state)
    report = management_snapshot(queue_path=state / 'queue.sqlite', archive_path=state / 'history.sqlite',
                                 archive_objects=state / 'archive_objects', budget_path=state / 'budget.sqlite',
                                 budget_objects=state / 'bill_objects', account_id=staging.ACCOUNT,
                                 envelope_id=staging.ENVELOPE, day=day, start_date=day, end_date=day,
                                 accounting_offset='+08:00')
    _require_empty_snapshot(report)
    html = render(report)
    if not all(x in html for x in ('<!doctype html>', '离线只读', '预算准入已冻结', '声明净额</dt><dd>未知')):
        raise ValueError('management page does not show expected empty state')
    if before != _db_hashes(state):
        raise ValueError('management read changed main database files')
    staging._check_databases(state)
    with (state / 'snapshot.json').open('x', encoding='utf-8') as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2, allow_nan=False)
    with (state / 'management.html').open('x', encoding='utf-8') as stream:
        stream.write(html)
    acceptance = {'schema': 'empty-node-acceptance-v1', 'status': 'EMPTY_NODE_INTEGRATION_OK_NOT_AUTHORIZED',
                  'source_commit': commit, 'day': day, 'main_db_bytes_unchanged_by_snapshot': True,
                  'management_sections_read': sorted(report['sections']), 'alerts': report['alerts'],
                  'deployment_authorized': False, 'service_start_authorized': False,
                  'network_isolation_verified': False, 'production_ready': False}
    with (state / 'acceptance.json').open('x', encoding='utf-8') as stream:
        json.dump(acceptance, stream, indent=2, ensure_ascii=False)
    marker.unlink()
    return acceptance


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('profile', 'checkout', 'state_root'):
        parser.add_argument(name, type=Path)
    parser.add_argument('commit')
    parser.add_argument('staging_config', type=Path)
    parser.add_argument('day')
    parser.add_argument('--initialize', action='store_true', required=True)
    args = parser.parse_args(argv)
    try:
        with args.profile.open('rb') as stream:
            raw = stream.read(16385)
        if len(raw) > 16384:
            raise ValueError('profile too large')
        profile = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique, parse_constant=_invalid)
        result = accept(profile, args.checkout, args.state_root, args.commit, args.staging_config, args.day)
    except (Exception, KeyboardInterrupt) as exc:
        print(json.dumps({'status': 'BLOCKED_OR_INCOMPLETE', 'error_type': type(exc).__name__,
                          'deployment_authorized': False, 'service_start_authorized': False}))
        return 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
