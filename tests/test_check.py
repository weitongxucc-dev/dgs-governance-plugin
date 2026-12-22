import json
import unittest
from pathlib import Path

from cli.check import check

ROOT = Path(__file__).resolve().parents[1]


def load(name):
    return json.loads((ROOT / "examples" / name).read_text(encoding="utf-8"))


class GovernanceTests(unittest.TestCase):
    def setUp(self):
        self.current = load("current.json")
        self.m = load("automatic-drafts.json")

    def report(self):
        return check(self.current, self.m)

    def test_backend_only_change_reaches_ui(self):
        self.m = load("missing-ui.json")
        self.m["changes"] = ["automation"]
        report = self.report()
        self.assertEqual(report["reread"], ["ui"])
        for field in "entry access denied states cancel resume result recovery evidence".split():
            self.assertIn("experience." + field, report["missing"])

    def test_each_omission(self):
        self.assertTrue(self.report()["declarations_complete"])
        for section in ("experience", "product", "ack"):
            for field in list(self.m[section]):
                with self.subTest(field=field):
                    old = self.m[section].pop(field)
                    self.assertIn(f"{section}.{field}", self.report()["missing"])
                    self.m[section][field] = old

    def test_impact_is_selective(self):
        self.current["domains"]["engineering"] = "2"
        self.assertTrue(self.report()["declarations_complete"])
        self.current["domains"]["global"] = "2"
        self.assertEqual(self.report()["reread"], ["global"])

    def test_declared_scope_cannot_hide_inferred_ui(self):
        self.m["scope"] = []
        del self.m["read"]["ui"]
        self.assertEqual(self.report()["reread"], ["ui"])

    def test_fix_requires_no_research(self):
        self.m = dict(task="S1", thread="t", changes=["fix"], summary="修复字号",
                      scope=["ui"], read={"global": "1", "ui": "2"}, evidence="复现后回归")
        self.assertTrue(self.report()["declarations_complete"])
        self.m["changes"] = ["internal"]
        self.assertEqual(self.report()["missing"], ["unchanged_behavior"])

    def test_core_design_needs_separate_records(self):
        self.m["changes"] = ["core_ui"]
        self.m["experience"].update(related_pages="首页和资料", legacy_routes="保留原入口",
                                    accessibility="读屏与大字走查")
        self.m["design"] = {"accepted": "样板确认记录 A", "implementation": True}
        self.assertEqual(set(self.report()["missing"]),
                         {"design." + k for k in "audience host benchmarks components prototype implementation".split()})

    def test_redesign_includes_old_routes(self):
        self.m["changes"] = ["core_ui"]
        missing = self.report()["missing"]
        for field in ("related_pages", "legacy_routes", "accessibility"):
            self.assertIn("experience." + field, missing)

    def test_external_and_acknowledgement(self):
        self.m["changes"] = ["external"]
        self.m["ack"]["adjustment"] = "收到"
        self.assertEqual(set(self.report()["missing"]),
                         {"experience.destination", "experience.cost", "experience.confirmation", "ack.adjustment"})

    def test_invalid_input(self):
        for bad in (["unknown"], [], "fix", [False]):
            with self.assertRaises(ValueError):
                check(self.current, {"changes": bad})
        with self.assertRaises(ValueError):
            check(dict(self.current, status="proposed"), self.m)
        del self.current["domains"]["global"]
        with self.assertRaises(ValueError):
            self.report()
