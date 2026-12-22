import json
import unittest
from pathlib import Path

from cli.check import check, check_v2, verify_test_assertions_preserved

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

    def test_v2_blocks_rc1_counterexample_undated_and_unapproved_core_ui(self):
        self.m["changes"] = ["core_ui"]
        self.m["experience"].update(
            related_pages="首页",
            legacy_routes="保留原入口",
            accessibility="读屏",
        )
        self.m["design"] = {
            "audience": "普通用户",
            "host": "桌面端",
            "benchmarks": "无日期旧截图",
            "components": "标准按钮",
            "prototype": "原型 v1",
            "accepted": "样板确认",
            "implementation": "实现尚未获授权",
        }
        report = check_v2(self.current, self.m, reference_date="2026-12-22")
        self.assertFalse(report["declarations_complete"])
        codes = {v["code"] for v in report["structured_violations"]}
        self.assertIn("core_ui_benchmarks_unstructured_or_insufficient", codes)
        self.assertIn("core_ui_missing_implementation_approval", codes)

    def test_v2_blocks_rc1_counterexample_paused_and_blind_retry(self):
        self.m["runtime_state"] = {
            "pause_state": {"paused": True, "resume_approval_id": None},
            "operation_receipts": {
                "op_1": {"status": "pending_unknown", "attempted_retry": True, "reported_success": True}
            },
        }
        report = check_v2(self.current, self.m, reference_date="2026-12-22")
        self.assertFalse(report["declarations_complete"])
        codes = {v["code"] for v in report["structured_violations"]}
        self.assertIn("paused_task_auto_resume_blocked", codes)
        self.assertIn("unverified_operation_blind_retry_or_fake_success", codes)

    def test_v2_anti_fake_fix_assertion_preservation(self):
        before = "def test_x(self):\n    self.assertEqual(1, 1)\n"
        removed = "def test_x(self):\n    pass\n"
        self.assertFalse(verify_test_assertions_preserved(before, removed)["preserved"])

