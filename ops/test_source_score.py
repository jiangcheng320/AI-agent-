"""Isolate the real scoring function and existing pure registry functions from app imports."""
import ast
from pathlib import Path
from typing import Any, Dict, List, Tuple
import unittest

ROOT = Path(__file__).resolve().parents[1] / "content_quality"


def load_functions(path, names, namespace):
    parsed = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    functions = [node for node in parsed.body
                 if isinstance(node, ast.FunctionDef) and node.name in names]
    if {node.name for node in functions} != set(names):
        raise AssertionError("source function missing")
    exec(compile(ast.Module(body=functions, type_ignores=[]), str(path), "exec"), namespace)


ns = {"Any": Any, "Dict": Dict, "List": List, "Tuple": Tuple}
load_functions(ROOT / "source_registry.py", {"normalize_host", "_host_of", "independent_source_count"}, ns)
load_functions(ROOT / "hot_selector.py", {"_multi_source_score"}, ns)
score = ns["_multi_source_score"]


def entry(host, sha, **changes):
    row = dict(source_host=host, content_sha256=sha, independent_source=True, is_reprint=False)
    row.update(changes)
    return row


class SourceScoreTests(unittest.TestCase):
    def test_distinct_sources(self):
        self.assertEqual(score({"merged_sources": [entry("a.example", "a" * 64),
                                                   entry("b.example", "b" * 64)]})[0], 1.0)

    def test_duplicate_host(self):
        value, reasons = score({"merged_sources": [entry("www.a.example", "a" * 64),
                                                   entry("A.EXAMPLE.", "b" * 64)]})
        self.assertEqual(value, .5)
        self.assertIn("same_host", " ".join(reasons))

    def test_duplicate_content(self):
        value, reasons = score({"merged_sources": [entry("a.example", "a" * 64),
                                                   entry("b.example", "a" * 64)]})
        self.assertEqual(value, .5)
        self.assertIn("same_content", " ".join(reasons))

    def test_reprint_and_non_independent(self):
        value, reasons = score({"merged_sources": [entry("a.example", "a" * 64, is_reprint=True),
                                                   entry("b.example", "b" * 64, independent_source=False)]})
        self.assertEqual(value, .2)
        self.assertIn("reprint", " ".join(reasons))
        self.assertIn("not_independent", " ".join(reasons))

    def test_duplicate_legacy_names(self):
        value, reasons = score({"merged_sources": ["same", "same"]})
        self.assertEqual(value, .5)
        self.assertIn("legacy_string_entry", " ".join(reasons))

    def test_legacy_distinct_names_compatible(self):
        self.assertEqual(score({"merged_sources": ["a", "b"]})[0], 1.0)

    def test_fallback(self):
        self.assertEqual(score({"merged_sources": [], "corroborating_sources": ["a"]})[0], .5)

    def test_missing_or_wrong_container(self):
        for topic in ({}, {"merged_sources": "a"}, {"merged_sources": {"a": 1}}):
            self.assertEqual(score(topic)[0], .2)

    def test_does_not_mutate_input(self):
        rows = [entry("a.example", "a" * 64), entry("a.example", "b" * 64)]
        original = [dict(row) for row in rows]
        score({"merged_sources": rows})
        self.assertEqual(rows, original)


if __name__ == "__main__":
    unittest.main()
