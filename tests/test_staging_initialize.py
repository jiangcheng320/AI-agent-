import io
import json
import os
import sqlite3
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ops import deployment_preflight as deploy, staging_initialize as init
import test_deployment_preflight


def effective_fixture(doc):
    cfg = SimpleNamespace(raw=doc)
    for k, v in doc.items():
        setattr(cfg, k, SimpleNamespace(**v))
    cfg.db_path = Path(doc['database']['path'])
    cfg.media_dir = Path(doc['media']['dir'])
    return cfg


def fixture_databases(state, config):
    # Actual SQLite files, deliberately synthetic schemas; not the app adapters.
    for filename, table in init.DATABASES.items():
        with closing(sqlite3.connect(state / filename)) as db, db:
            db.execute(f'CREATE TABLE {table}(id TEXT PRIMARY KEY)')
            if filename == 'budget.sqlite':
                db.execute('CREATE TABLE envelope(account_id TEXT,envelope_id TEXT,cap_fen INTEGER)')
                db.execute('INSERT INTO envelope VALUES(?,?,0)', (init.ACCOUNT, init.ENVELOPE))


class StagingInitializeTests(unittest.TestCase):
    def setUp(self):
        # The real initializer requires a clean environment. Only fixture
        # storage and configuration adapters are used in these tests.
        clean = patch.dict(os.environ, {k: "" for k in os.environ if k.upper().startswith("TTAUTO_")})
        clean.start()
        self.addCleanup(clean.stop)
        self.f = f = test_deployment_preflight.DeploymentTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.config = f.state.with_name('isolated.yaml')
        self.config.write_bytes(deploy.generate_staging_config(f.profile, f.root, f.state, f.sha))
        self.args = f.profile, f.root, f.state, f.sha, self.config
        self.load = patch.object(init, '_load_config', side_effect=self.load_fixture).start()
        self.create = patch.object(init, '_initialize_databases', side_effect=fixture_databases).start()
        self.addCleanup(patch.stopall)

    def load_fixture(self, path, state, expected):
        cfg = effective_fixture(json.loads(path.read_bytes()))
        init._effective_config(cfg, state, expected)
        return cfg

    def test_initialize_and_refuse_replay(self):
        before = self.config.read_bytes(), (self.f.root / 'config.yaml').read_bytes()
        r = init.initialize(*self.args)
        self.assertEqual(r['status'], 'EMPTY_DATABASES_INITIALIZED_NOT_AUTHORIZED')
        self.assertFalse(r['deployment_authorized'])
        self.assertFalse(r['service_start_authorized'])
        self.assertFalse((self.f.state / 'INCOMPLETE').exists())
        self.assertTrue((self.f.state / 'initialization.json').is_file())
        init._check_databases(self.f.state)
        with self.assertRaises(ValueError):
            init.initialize(*self.args)
        self.assertEqual(self.create.call_count, 1)
        self.assertEqual(before, (self.config.read_bytes(), (self.f.root / 'config.yaml').read_bytes()))

    def test_invalid_preflight_never_initializes(self):
        self.config.write_text('{}')
        with self.assertRaises(ValueError):
            init.initialize(*self.args)
        self.load.assert_not_called()
        self.create.assert_not_called()
        self.assertEqual(list(self.f.state.iterdir()), [])

    def test_effective_configuration_mismatch(self):
        doc = json.loads(self.config.read_bytes())
        cfg = effective_fixture(doc)
        cfg.publisher.enabled = True
        with self.assertRaises(ValueError):
            init._effective_config(cfg, self.f.state, doc)
        cfg.publisher.enabled = False
        cfg.limits.publish_daily_cap = 1
        with self.assertRaises(ValueError):
            init._effective_config(cfg, self.f.state, doc)
        cfg.limits.publish_daily_cap = 0
        cfg.db_path = self.f.root / 'data/tasks.db'
        with self.assertRaises(ValueError):
            init._effective_config(cfg, self.f.state, doc)

    def test_unlisted_environment_override_blocked(self):
        with patch.dict(os.environ, {'TTAUTO_UNKNOWN_OVERRIDE': 'fixture'}):
            with self.assertRaises(ValueError):
                init.initialize(*self.args)
        self.create.assert_not_called()
        self.assertEqual(list(self.f.state.iterdir()), [])

    def test_partial_failure_retains_marker(self):
        def fail(state, config):
            (state / 'queue.sqlite').touch()
            raise RuntimeError('fixture')
        self.create.side_effect = fail
        with self.assertRaises(RuntimeError):
            init.initialize(*self.args)
        self.assertTrue((self.f.state / 'INCOMPLETE').is_file())
        self.assertTrue((self.f.state / 'queue.sqlite').exists())
        self.assertFalse((self.f.state / 'initialization.json').exists())
        with self.assertRaises(ValueError):
            init.initialize(*self.args)
        self.assertEqual(self.create.call_count, 1)

    def test_nonempty_database_and_bad_budget_refused(self):
        def bad(state, config):
            fixture_databases(state, config)
            with closing(sqlite3.connect(state / 'budget.sqlite')) as db, db:
                db.execute('UPDATE envelope SET cap_fen=100')
        self.create.side_effect = bad
        with self.assertRaisesRegex(ValueError, 'budget'):
            init.initialize(*self.args)
        self.assertTrue((self.f.state / 'INCOMPLETE').exists())
        with closing(sqlite3.connect(self.f.state / 'queue.sqlite')) as db, db:
            db.execute("INSERT INTO tasks VALUES('unexpected')")
        with self.assertRaisesRegex(ValueError, 'records'):
            init._check_databases(self.f.state)

    def test_cli_explicit_and_result(self):
        profile = self.f.state.with_name('profile.json')
        profile.write_text(json.dumps(self.f.profile))
        args = [str(profile), str(self.f.root), str(self.f.state), self.f.sha, str(self.config)]
        with self.assertRaises(SystemExit), patch('sys.stderr', io.StringIO()):
            init.main(args)
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(init.main(args + ['--initialize']), 0)
        self.assertFalse(json.loads(out.getvalue())['production_ready'])


if __name__ == '__main__':
    unittest.main()
