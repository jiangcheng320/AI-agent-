"""Execute the actual orchestrator main AST with isolated, no-network boundaries."""
import ast
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace

from candidate_order import RANKING_SCOPE, validate_candidate_pack

NOOP = '初审没有「推测当事实」标记，无需改稿，保持原状态'


class StageOutcomes(unittest.TestCase):
    def run_case(self, overrides=None):
        overrides = overrides or {}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clock = datetime.now(timezone.utc)
            (root / 'candidates.json').write_text(json.dumps({
                'clock': clock.isoformat(), 'ranking_policy': 'v2-012', 'ranking_scope': RANKING_SCOPE,
                'total': 1, 'eligible': 1, 'excluded': [],
                'candidates': [{'task_id': 'task', 'eligible': True, 'status': 'COLLECTED'}]}), encoding='utf-8')
            calls = []
            def captured(argv, stem):
                stage = stem.split('_', 1)[0]
                calls.append(stage)
                defaults = {'gen': (0, {'task_id': 'task', 'task_status': 'QUALITY_PASSED', 'outcome': {'ok': False}}),
                            'revise': (1, {'task_id': 'task', 'ok': False, 'status': 'QUALITY_PASSED',
                                           'revised': False, 'flagged_count': 0, 'flagged_codes': [], 'reason': NOOP}),
                            'illust': (0, {'task_id': 'task', 'ok': True}),
                            'gate': (0, {'content_id': 'task', 'trusted': True, 'ok': True})}
                rc, data = overrides.get(stage, defaults[stage])
                if isinstance(data, str):
                    return rc, data, ''
                if stage in ('revise', 'illust'):
                    data = {'results': [data]}
                return rc, 'log before result\n' + json.dumps(data, indent=2), ''
            def export(*args, **kwargs):
                calls.append('export')
                return {'body_chars': 123}
            def fail_exception(*args, **kwargs):
                raise AssertionError('unexpected exception path')
            globals_ = dict(Path=Path, os=SimpleNamespace(environ={}), json=json,
                            LOGS=root, HOOKS=root, TZ=timezone.utc, datetime=datetime,
                            validate_candidate_pack=validate_candidate_pack,
                            resolve_out_dir=lambda: (root, 'day', root / 'day'),
                            now_iso=clock.isoformat, spend=lambda: {'total_yuan': 0, 'cap_yuan': 1},
                            cost_stop_required=lambda s: False, MAX_READY=5, MAX_ATTEMPTS=12,
                            run_captured=captured, cap_hit=lambda *a: False,
                            load_task=lambda tid: {'status': 'READY' if 'illust' in calls else 'QUALITY_PASSED'},
                            estimated_cost_delta=lambda *a: 0, export_ready=export,
                            CostCapAbort=type('CostCapAbort', (Exception,), {}),
                            is_cost_cap=lambda e: False, record_task_exception=fail_exception,
                            completion_exit_code=lambda count, reason: 3 if count < 5 else 0)
            module = ast.parse(Path(__file__).with_name('orchestrate.py').read_text(encoding='utf-8'))
            functions = [n for n in module.body if isinstance(n, ast.FunctionDef) and n.name in
                         ('last_json', 'parse_gate', 'parse_cmd_results', 'main')]
            exec(compile(ast.Module(body=functions, type_ignores=[]), 'orchestrate-main', 'exec'), globals_)
            with contextlib.redirect_stdout(io.StringIO()):
                globals_['main']()
            summary = json.loads((root / 'day' / 'summary.json').read_text(encoding='utf-8'))
            return calls, summary

    def check_block(self, stage, result, calls, recorded_stage):
        observed, summary = self.run_case({stage: result})
        self.assertEqual(observed, calls)
        self.assertEqual(summary['produced_count'], 0)
        self.assertEqual(summary['attempts'][0]['stage'], recorded_stage)

    def test_generation_nonzero_even_with_old_quality_state(self):
        self.check_block('gen', (1, {'outcome': {'ok': False}}), ['gen'], 'generate')

    def test_revision_nonzero_even_with_success_flag(self):
        self.check_block('revise', (1, {'task_id': 'task', 'ok': True}), ['gen', 'revise'], 'revise')

    def test_revision_loose_reason_not_noop(self):
        self.check_block('revise', (1, {'ok': False, 'reason': '错误：没有标记结果'}), ['gen', 'revise'], 'revise')

    def test_illustration_nonzero(self):
        self.check_block('illust', (1, {'task_id': 'task', 'ok': True}), ['gen', 'revise', 'illust'], 'illustrate-promote')

    def test_illustration_truthy_string(self):
        self.check_block('illust', (0, {'task_id': 'task', 'ok': 'false'}), ['gen', 'revise', 'illust'], 'illustrate-promote')

    def test_gate_nonzero(self):
        self.check_block('gate', (1, {'content_id': 'task', 'trusted': True, 'ok': True}), ['gen', 'revise', 'illust', 'gate'], 'cq-gate')

    def test_gate_truthy_string(self):
        self.check_block('gate', (0, {'content_id': 'task', 'trusted': True, 'ok': 'false'}), ['gen', 'revise', 'illust', 'gate'], 'cq-gate')

    def test_documented_noop_kept(self):
        calls, summary = self.run_case()
        self.assertEqual(calls, ['gen', 'revise', 'illust', 'gate', 'export'])
        self.assertEqual(summary['produced_count'], 1)

    def test_normal_revision_success(self):
        calls, summary = self.run_case({'revise': (0, {'task_id': 'task', 'ok': True})})
        self.assertEqual(calls[-1], 'export')
        self.assertEqual(summary['produced_count'], 1)


    def test_generation_wrong_task(self):
        self.check_block('gen', (0, {'task_id': 'other', 'task_status': 'QUALITY_PASSED'}), ['gen'], 'generate')

    def test_generation_missing_report_status(self):
        self.check_block('gen', (0, {'task_id': 'task'}), ['gen'], 'generate')

    def test_revision_wrong_task(self):
        self.check_block('revise', (0, {'task_id': 'other', 'ok': True}), ['gen', 'revise'], 'revise')

    def test_illustration_wrong_task(self):
        self.check_block('illust', (0, {'task_id': 'other', 'ok': True}), ['gen', 'revise', 'illust'], 'illustrate-promote')

    def test_gate_wrong_task(self):
        self.check_block('gate', (0, {'content_id': 'other', 'trusted': True, 'ok': True}), ['gen', 'revise', 'illust', 'gate'], 'cq-gate')

    def test_gate_untrusted(self):
        self.check_block('gate', (0, {'content_id': 'task', 'trusted': False, 'ok': True}), ['gen', 'revise', 'illust', 'gate'], 'cq-gate')

    def test_multiple_results(self):
        raw = json.dumps({'results': [{'task_id': 'task', 'ok': True}, {'task_id': 'other', 'ok': True}]})
        self.check_block('illust', (0, raw), ['gen', 'revise', 'illust'], 'illustrate-promote')

    def test_duplicate_key(self):
        raw = '{"content_id":"task","trusted":true,"ok":false,"ok":true}'
        self.check_block('gate', (0, raw), ['gen', 'revise', 'illust', 'gate'], 'cq-gate')

    def test_truncated_prefix_cannot_be_salvaged(self):
        raw = '{"broken":\n  {"content_id":"task","trusted":true,"ok":true}'
        self.check_block('gate', (0, raw), ['gen', 'revise', 'illust', 'gate'], 'cq-gate')

    def test_nonfinite_result(self):
        raw = '{"content_id":"task","trusted":true,"ok":true,"extra":NaN}'
        self.check_block('gate', (0, raw), ['gen', 'revise', 'illust', 'gate'], 'cq-gate')


if __name__ == '__main__':
    unittest.main()
