from __future__ import annotations

from pathlib import Path
import unittest

from lanebox.yaml_lite import parse_yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "pr-preview-lane.yml"


class PrPreviewWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.raw = WORKFLOW.read_text(encoding="utf-8")
        self.doc = parse_yaml(self.raw)
        self.runs = "\n".join(
            str(step.get("run", ""))
            for job in self.doc["jobs"].values()
            for step in job.get("steps", [])
        )

    def test_triggers_cover_full_pull_request_lifecycle(self) -> None:
        triggers = self.doc["on"]
        self.assertEqual(
            triggers["pull_request"]["types"],
            ["opened", "synchronize", "reopened", "closed"],
        )
        self.assertIn("workflow_call", triggers)
        self.assertTrue(triggers["workflow_call"]["secrets"]["LANEBOX_TOKEN"]["required"])

    def test_lanectl_invoked_against_configured_control_plane(self) -> None:
        self.assertIn("LANEBOX_URL", self.doc["env"])
        self.assertIn("LANEBOX_TOKEN", self.doc["env"])
        self.assertIn("https://github.com/RoyalXC/lanebox/releases/latest/download/lanectl.py", self.raw)
        for needle in ("plan --json", "deploy --wait --json", "smoke", "--verify-service", "teardown --tag"):
            self.assertIn(needle, self.runs)

    def test_sticky_comment_and_teardown_lifecycle(self) -> None:
        self.assertIn("gh api", self.runs)
        self.assertIn("--method PATCH", self.runs)
        self.assertIn("startswith(env.MARKER)", self.runs)
        self.assertIn("PREVIEW_URL=$PREVIEW_SCHEME://$LANE_TAG.$domain", self.runs)
        teardown_job = self.doc["jobs"]["teardown"]
        self.assertIn("github.event.action == 'closed'", teardown_job["if"])
        self.assertIn("inputs.teardown == true", teardown_job["if"])


if __name__ == "__main__":
    unittest.main()
