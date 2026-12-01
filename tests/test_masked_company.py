"""Onboard the masked fixture company through pm.py, then plan its roadmap."""

import unittest

import masked_company
import test_pm

import pm


class MaskedCompanyTests(unittest.TestCase):
    setUp = test_pm.HubTests.setUp

    def cli(self, *args):
        return masked_company.pm(self.root, list(args))

    def test_fixture_onboards_a_studio_with_metrics_initiatives_and_roadmap(self):
        names = masked_company.seed(self.root)
        status = self.cli("onboarding", "status")
        self.assertTrue(status["ready"])
        self.assertTrue(all(status["walkthroughs"][stage]["complete"] for stage in ("company", "pm", "product")))
        for metric in ("arr", "nrr"):
            self.assertEqual(self.cli("metric", "show", metric)["authority"], "company")
        roadmap = self.cli("roadmap", "--product", "agents")
        self.assertEqual([(row["id"], row["horizon"]) for row in roadmap], [
            (f"{names['product']}/org-ai-context", "now"), (f"{names['product']}/agent-connectors", "next"),
            (f"{names['product']}/managed-mcp-auth", "later")])
        self.assertEqual(roadmap[2]["areas"], ["product/agents/area/mcp"])
        inbox = self.cli("initiative", "show", "agents", f"{names['product']}/feedback-language")
        self.assertEqual(inbox["initiative"]["phase"], "inbox")
        self.assertEqual(pm.check(self.root), [])
        with self.assertRaisesRegex(ValueError, "fresh Studio"):
            masked_company.seed(self.root)

    def test_fixture_leaves_a_started_capture_plan_alone(self):
        plan = {"revision": 0, "purpose": "Capture company context", "sources": ["Company overview deck"]}
        masked_company.pm(self.root, ["company-onboarding", "plan"], plan)
        with self.assertRaisesRegex(ValueError, "fresh Studio"):
            masked_company.seed(self.root)
        self.assertEqual(self.cli("company-onboarding", "status")["revision"], 1)


if __name__ == "__main__":
    unittest.main()
