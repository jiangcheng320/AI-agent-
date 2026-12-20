import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest

spec = importlib.util.spec_from_file_location("history", Path(__file__).resolve().parents[1] / "ttauto/pipeline/history.py")
history = importlib.util.module_from_spec(spec)
spec.loader.exec_module(history)


def task(key, status="PUBLISHED", title="标题", body="正文", **changes):
    values = dict(task_id=key, status=status, payload={"content": {"title": title, "body": body}})
    values.update(changes)
    return SimpleNamespace(**values)


class Queue:
    def __init__(self, rows):
        self.rows = rows
        self.args = None

    def list_tasks(self, **kwargs):
        self.args = kwargs
        return self.rows[:kwargs["limit"]]


class HistoryTests(unittest.TestCase):
    def test_query_and_exclude_current(self):
        q = Queue([task("self"), task("other", "READY")])
        self.assertEqual(history.load_review_history(q, "self"), ([{"task_id": "other", "title": "标题", "body": "正文"}], False))
        self.assertEqual(q.args, dict(status=history.HISTORY_STATUSES, limit=102, order="updated_at DESC, rowid DESC"))

    def test_empty_history(self):
        self.assertEqual(history.load_review_history(Queue([]), "self"), ([], False))

    def test_bound_and_truncation(self):
        q = Queue([task("self")] + [task(str(i)) for i in range(101)])
        entries, truncated = history.load_review_history(q, "self")
        self.assertEqual(len(entries), 100)
        self.assertTrue(truncated)

    def test_exact_bound(self):
        self.assertFalse(history.load_review_history(Queue([task(str(i)) for i in range(100)]), "self")[1])

    def test_title_only_is_retained(self):
        self.assertEqual(history.load_review_history(Queue([task("a", body="")]), "self")[0][0]["title"], "标题")

    def test_malformed_history_refused(self):
        for item in (task("a", payload={}), task("a", body=None), task("a", title="", body=" ")):
            with self.subTest(item=item), self.assertRaises(ValueError):
                history.load_review_history(Queue([item]), "self")

    def test_duplicate_or_unexpected_status_refused(self):
        for rows in ([task("a"), task("a")], [task("a", "REJECTED")]):
            with self.assertRaises(ValueError):
                history.load_review_history(Queue(rows), "self")

    def test_read_failure_propagates(self):
        class Broken:
            def list_tasks(self, **kwargs):
                raise OSError("database unavailable")
        with self.assertRaises(OSError):
            history.load_review_history(Broken(), "self")

    def test_unknown_publication_included(self):
        self.assertEqual(len(history.load_review_history(Queue([task("a", "UNKNOWN")]), "self")[0]), 1)


if __name__ == "__main__":
    unittest.main()
