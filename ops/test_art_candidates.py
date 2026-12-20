import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest

spec = importlib.util.spec_from_file_location("art_candidates", Path(__file__).resolve().parents[1] / "ttauto/media/art_candidates.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def asset(aid="a", kind="image", candidate=True, allowed=True):
    return SimpleNamespace(asset_id=aid, media_type=kind, publish_candidate=candidate, allowed=allowed)


def check(a):
    return SimpleNamespace(ok=a.allowed)


class ArtCandidateTests(unittest.TestCase):
    def test_valid_existing_image_preserved(self):
        a = asset()
        self.assertEqual(module.authorized_images([a], check), [a])

    def test_base_flag_not_full_license(self):
        self.assertEqual(module.authorized_images([asset(allowed=False)], check), [])

    def test_unqualified_not_checked(self):
        def unexpected(a):
            self.fail("should not check")
        self.assertEqual(module.authorized_images([asset(candidate=False), asset(candidate=1), asset(kind="video"), asset(aid="")], unexpected), [])

    def test_duplicate_ids_not_repeated(self):
        a = asset()
        self.assertEqual(module.authorized_images([a, a], check), [a])

    def test_verifier_exception_propagates(self):
        def broken(a):
            raise OSError("verifier unavailable")
        with self.assertRaises(OSError):
            module.authorized_images([asset()], broken)

    def test_nonboolean_verdict_refused(self):
        self.assertEqual(module.authorized_images([asset(allowed=1)], check), [])

    def test_ai_id_must_be_in_candidates(self):
        self.assertEqual(module.selected_ai_image([asset("other")], "generated"), [])

    def test_ai_selects_only_returned_id(self):
        a = asset("generated")
        self.assertEqual(module.selected_ai_image([asset("other"), a], "generated"), [a])

    def test_missing_ai_id_refused(self):
        for aid in (None, "", " "):
            self.assertEqual(module.selected_ai_image([asset()], aid), [])


if __name__ == "__main__":
    unittest.main()
