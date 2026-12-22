#!/usr/bin/env python3
"""Source-only RPi5-first local policy acceptance (owner decision 2026-12-22)."""
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DECISION_DATE = "2026-12-22"


def select_route(scenario):
    if scenario["error"]:
        return "STOP"
    if not scenario["authority"]:
        return "STOP"
    if scenario["rpi5"]:
        return "RPI5"
    if scenario["ci"]:
        return "GITHUB_ACTIONS"
    if scenario["connector"]:
        return "CONNECTOR_FALLBACK"
    return "STOP"


class Rpi5FirstPolicyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.policy = json.loads((ROOT / ".github/rpi5-first-v1.json").read_text())
        cls.routing = json.loads((ROOT / ".github/start-mode-routing.json").read_text())
        cls.agents = (ROOT / "AGENTS.md").read_text()
        cls.doc = (ROOT / "docs/GITHUB_FIRST_RDC_ADOPTION_V1.md").read_text()

    def test_policy_identity_and_decision(self):
        self.assertEqual(self.policy["schema"], "rozkalns.rpi5-first.consumer.v1")
        self.assertEqual(self.policy["repository"], "rozkalnsandris/hermes-deals")
        self.assertEqual(self.policy["owner_decision"]["date"], DECISION_DATE)
        self.assertIn("GitHub-first", self.policy["owner_decision"]["supersedes"])

    def test_primary_operator_is_claude(self):
        op = self.policy["operator"]
        self.assertEqual(op["primary"], "Muse")
        for key in ("carries_work_end_to_end", "merge_when_ci_fully_green_allowed",
                    "report_result_to_owner", "post_live_check_required"):
            self.assertIs(op[key], True, key)
        local = self.routing["rpi5_first"]
        self.assertEqual(local["primary_operator"], "Muse")
        self.assertEqual(local["consumer_adapter"], ".github/rpi5-first-v1.json")
        self.assertEqual(local["owner_decision"], DECISION_DATE)

    def test_mandatory_rpi5_priority(self):
        x = self.policy["routing"]
        self.assertIs(x["per_step_required"], True)
        self.assertEqual(x["default_route"], "RPI5_GIT_GH")
        self.assertIs(x["connector_is_fallback_only"], True)
        self.assertEqual(x["order"], [
            "RPI5_GIT_GH", "GITHUB_HOSTED_CI",
            "GITHUB_CONNECTOR_FALLBACK", "STOP",
        ])
        local = self.routing["rpi5_first"]
        for key in ("mandatory_per_step", "connector_is_fallback_only",
                    "merge_when_ci_fully_green_allowed",
                    "preserve_hermes_deals_strict_live_classes",
                    "independent_of_command_mode"):
            self.assertIs(local[key], True, key)
        self.assertEqual(local["route"], "RPI5_GIT_GH")
        self.assertNotIn("github_first_rdc_fallback", self.routing)

    def test_rpi5_clone_boundaries(self):
        r = self.policy["rpi5"]
        self.assertEqual(r["clean_clone"], "~/muse-work/hermes-deals")
        self.assertEqual(r["owner_checkout_untouched"], "~/hermes-deals")
        self.assertIs(r["fetch_and_verify_head_before_work"], True)

    def test_strict_boundaries_and_fail_closed(self):
        for group in ("fail_closed", "hermes_local_stricter"):
            for key, value in self.policy[group].items():
                self.assertIs(value, True, key)
        self.assertEqual(self.routing["default_continuation_mode"], "FAST-LANE v2.2")
        self.assertIn("STRICT", self.agents)
        self.assertIn("Merge never authorizes deployment", self.agents)
        self.assertIn("AUTO-RUN-FULL-QUEUE", self.routing["explicit_modes"])
        self.assertIn("No provider LLM API key", self.agents)

    def test_decision_matrix(self):
        cases = self.policy["cases"]
        self.assertEqual(len(cases), 6)
        self.assertEqual(len(set(c["name"] for c in cases)), 6)
        for case in cases:
            with self.subTest(scenario=case["name"]):
                self.assertEqual(select_route(case), case["expected"])

    def test_human_document_and_agents(self):
        for text in ("## RPi5-first - Muse is the primary operator (owner decision 2026-12-22)",
                     ".github/rpi5-first-v1.json", "~/muse-work/hermes-deals"):
            self.assertIn(text, self.agents)
        self.assertNotIn("## GitHub-first / RDC fallback v1 (mandatory)", self.agents)
        for text in ("SUPERSEDED", "2026-12-22", "RPi5-first"):
            self.assertIn(text, self.doc)


if __name__ == "__main__":
    unittest.main()
