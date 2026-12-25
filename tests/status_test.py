"""Exercise the status publisher with synthetic public runs and commit statuses."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml


WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/status.yml"
COMMAND = next(step["run"] for step in yaml.safe_load(WORKFLOW.read_text())["jobs"]["publish"]["steps"]
               if step.get("id") == "publish")
HEAD = "a" * 40
MERGE = "b" * 40
URL = "https://github.com/example/actions/runs/"


class Status(unittest.TestCase):
    def publish(self, source, suffix="", conclusion="success", previous=()):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "run.json").write_text(json.dumps({
                "display_title": f"Tests {HEAD} from {source}{suffix}", "id": 42,
                "html_url": URL + "42", "conclusion": conclusion,
            }))
            stub = """
gh() {
  if [[ "$2" != --method ]]; then echo "$PREVIOUS"; return; fi
  printf '%s\\n' "$@" >> posts
}
"""
            (root / "posts").touch()
            subprocess.run(["bash", "-eo", "pipefail", "-c", stub + COMMAND], cwd=root, check=True,
                           timeout=5, env={"PATH": os.environ["PATH"], "RUNNER_TEMP": directory,
                                           "PREVIOUS": json.dumps({"statuses": previous})})
            return (root / "posts").read_text().splitlines()

    def test_scopes_and_failures(self):
        for source, suffix, contexts in (
            (HEAD, " full", ["CI Full"]), (HEAD, "", ["CI Full", "CI Gate"]),
            (MERGE, "", ["CI Gate"]), (MERGE, " pair", ["CI Gate"]),
        ):
            for conclusion, state in ((None, "pending"), ("success", "success"), ("failure", "failure"),
                                      ("cancelled", "error")):
                with self.subTest(source=source, suffix=suffix, conclusion=conclusion):
                    posts = self.publish(source, suffix, conclusion)
                    self.assertEqual([arg for arg in posts if arg.startswith("context=")],
                                     [f"context={context}" for context in contexts])
                    self.assertEqual(posts.count("state=" + state), len(contexts))
                    self.assertEqual(posts.count(f"repos/weavertech-group/sop-plus/statuses/{HEAD}"), len(contexts))

    def test_ignore_late_or_duplicate_updates_only_for_the_matching_context(self):
        newer = {"context": "CI Gate", "state": "success", "target_url": URL + "43"}
        duplicate = {"context": "CI Full", "state": "success", "target_url": URL + "42"}
        posts = self.publish(HEAD, conclusion="failure", previous=[newer])
        self.assertIn("context=CI Full", posts)
        self.assertNotIn("context=CI Gate", posts)
        self.assertEqual(self.publish(HEAD, previous=[newer, duplicate]), [])
