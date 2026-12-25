"""Exercise the actual host commands with synthetic plans and Git candidates."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml


WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/tests.yml"
STEPS = yaml.safe_load(WORKFLOW.read_text())["jobs"]["host"]["steps"]
COMMANDS = {step["id"]: step["run"] for step in STEPS if "id" in step and "run" in step}


class HostSteps(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def step(self, name, status=0, **env):
        result = subprocess.run(
            ["bash", "-eo", "pipefail", "-c", COMMANDS[name]], cwd=self.root,
            capture_output=True, text=True, timeout=5, env={"PATH": os.environ["PATH"], **env},
        )
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        return result

    def test_exact_merge_revision_and_clean_checkout(self):
        def git(*args):
            return subprocess.check_output(
                ["git", "-c", "user.name=Test", "-c", "user.email=ci@example.invalid", *args],
                cwd=self.root, text=True, stderr=subprocess.PIPE,
            ).strip()

        git("init", "-q")
        (self.root / ".gitignore").write_text(".env\n")
        git("add", ".gitignore")
        git("commit", "-qm", "base")
        base = git("rev-parse", "HEAD")
        git("commit", "--allow-empty", "-qm", "head")
        head = git("rev-parse", "HEAD")
        merge = git("commit-tree", "HEAD^{tree}", "-p", base, "-p", head, "-m", "merge")
        git("checkout", "-q", "--detach", merge)
        self.step("candidate", SOURCE_SHA=merge, CI_BASE_SHA=base, HEAD_SHA=head)
        self.step("candidate", 1, SOURCE_SHA=merge, CI_BASE_SHA=head, HEAD_SHA=base)
        self.step("candidate", 1, SOURCE_SHA=head, CI_BASE_SHA="", HEAD_SHA=head)
        self.step("verify")
        (self.root / ".gitignore").write_text(".env\n*.tmp\n")
        git("add", ".gitignore")
        (self.root / "unexpected").touch()
        dirty = self.step("verify", 1)
        self.assertIn(".gitignore", dirty.stderr)
        self.assertIn("unexpected", dirty.stderr)

    def test_selects_only_required_builds_and_suites(self):
        plan = self.root / "plan"
        outputs = self.root / "outputs"
        for covered in (True, False):
            with self.subTest(covered=covered):
                plan.write_text(json.dumps({
                    "checks": {
                        "buildClient": True, "buildProcessor": True, "buildE2eClient": covered,
                        "pluginsInstall": True, "pythonDirs": ["integrations/workbuddy/yanwai"],
                    },
                    "vitest": {
                        "unit": ["tests/processor-bundle-runtime.test.ts"] if covered else ["other.test.ts"],
                        "postgres": [], "archive": ["archive.test.ts"], "perf": [],
                    },
                }))
                outputs.write_text("")
                self.step("checks", SOP_PLUS_CI_PLAN=plan, GITHUB_OUTPUT=outputs)
                selected = dict(line.split("=", 1) for line in outputs.read_text().splitlines())
                for key in ("buildClient", "buildProcessor"):
                    self.assertEqual(selected[key], "false" if covered else "true")
                for key in ("pluginsInstall", "unit", "archive", "reports", "workbuddyPython"):
                    self.assertEqual(selected[key], "true")
                for key in ("postgres", "perf", "python", "archivePython"):
                    self.assertEqual(selected[key], "false")

    def test_dispatch_cannot_suppress_checks_or_replace_the_local_selection(self):
        event = self.root / "event.json"
        plan = self.root / "plan.json"
        revision = {"source": "1" * 40, "base": "2" * 40, "head": "3" * 40}
        env = {
            "SOP_PLUS_CI_PLAN": plan, "GITHUB_EVENT_PATH": event,
            "SOURCE_SHA": revision["source"], "CI_BASE_SHA": revision["base"], "HEAD_SHA": revision["head"],
        }
        for light, host_db, browser_db, browser in (
            (True, False, False, False), (False, True, False, False),
            (False, False, False, True), (False, True, True, True),
        ):
            resources = {"lightweight": light, "hostPostgres": host_db, "browserPostgres": browser_db}
            selected = {
                **resources,
                "browser": {"mode": "selective" if browser else "none", "activeSuites": ["sample"] if browser else []},
                "vitest": {"unit": ["example.test.ts"]},
            }
            plan.write_text(json.dumps(selected))
            hints = {**revision, **resources, "browser": browser}
            event.write_text(json.dumps({"inputs": {"plan": json.dumps(hints)}}))
            self.step("selection", **env)
            for key, value in {**hints, "vitest": {}}.items():
                with self.subTest(hints=hints, changed=key):
                    wrong = {**hints, key: not value if isinstance(value, bool) else "invalid"}
                    event.write_text(json.dumps({"inputs": {"plan": json.dumps(wrong)}}))
                    result = self.step("selection", 5, **env)
                    self.assertIn("do not match", result.stderr)
            self.assertEqual(json.loads(plan.read_text()), selected)

    def test_archive_is_owned_by_one_runner_and_the_host_keeps_its_other_media_checks(self):
        plan = self.root / "plan"
        outputs = self.root / "outputs"
        archive_steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["archive"]["steps"]
        archive_plan = next(step for step in archive_steps if step.get("id") == "plan")
        for split, count, office, python in (
            (False, 1, False, []), (True, 4, False, []), (True, 4, True, []),
            (True, 4, False, ["tests"]), (True, 0, False, []),
        ):
            with self.subTest(split=split, count=count, office=office, python=python):
                plan.write_text(json.dumps({
                    "checks": {"officeAttachments": office, "pythonDirs": python, "workbuddyWindows": False},
                    "vitest": {"unit": [], "archive": ["archive.test.ts"] * count, "postgres": [], "perf": []},
                    "needsHostMediaTools": bool(count or office or python),
                }))
                env = dict(SOP_PLUS_CI_PLAN=str(plan), GITHUB_OUTPUT=str(outputs), SPLIT_ARCHIVE=str(split).lower())
                outputs.write_text("")
                self.step("plan", **env)
                self.step("checks", **env)
                flags = dict(line.split("=", 1) for line in outputs.read_text().splitlines())
                on_host = count > 0 and not split
                self.assertEqual(flags["archive"], str(on_host).lower())
                self.assertEqual(flags["reports"], str(on_host).lower())
                self.assertEqual(flags["media"], str(bool(on_host or office or python)).lower())
                if split:
                    outputs.write_text("")
                    subprocess.run(["bash", "-eo", "pipefail", "-c", archive_plan["run"]],
                                   env={**os.environ, **env}, check=True, timeout=5)
                    self.assertEqual(outputs.read_text().strip(), f"media={str(count > 0).lower()}")

    def test_archive_inventory_rejects_missing_duplicate_or_unselected_files(self):
        runtime = self.root / ".runtime"
        runtime.mkdir()
        plan = runtime / "ci-plan.json"
        plan.write_text(json.dumps({"vitest": {"archive": ["a.test.ts", "b.test.ts"]}}))
        for names, code in ((["b", "a"], 0), (["a"], 5), (["a", "a"], 5), (["a", "b", "c"], 5)):
            (runtime / "vitest-report-archive.json").write_text(json.dumps({
                "testResults": [{"name": str(self.root / f"{name}.test.ts")} for name in names],
            }))
            self.step("inventory", code, SOP_PLUS_CI_PLAN=plan, GITHUB_WORKSPACE=self.root)

    def test_extended_hints_require_the_actual_runtime_and_archive_ownership(self):
        event = self.root / "event.json"
        plan = self.root / "plan.json"
        revision = {"source": "1" * 40, "base": "2" * 40, "head": "3" * 40}
        resources = {"lightweight": False, "hostPostgres": True, "browserPostgres": False}
        selected = {**resources, "parallelArchive": True,
                    "browser": {"mode": "selective", "runtime": "chromium", "activeSuites": ["stateless"]}}
        plan.write_text(json.dumps(selected))
        hints = {**revision, **resources, "browser": True, "parallelArchive": True, "runtime": "chromium"}
        for overrides in ({}, {"parallelArchive": False}, {"runtime": "none"}, {"parallelArchive": "true"}):
            event.write_text(json.dumps({"inputs": {"plan": json.dumps({**hints, **overrides})}}))
            self.step("selection", 5 if overrides else 0, SOP_PLUS_CI_PLAN=plan, GITHUB_EVENT_PATH=event,
                      SOURCE_SHA=revision["source"], CI_BASE_SHA=revision["base"], HEAD_SHA=revision["head"])

    def test_preserves_failed_results_when_performance_is_not_selected(self):
        runtime = self.root / ".runtime"
        runtime.mkdir()
        for name, status in [("unit", "failed"), ("postgres", "passed")]:
            report = runtime / f"vitest-report-{name}.json"
            report.write_text(json.dumps({"testResults": [{"name": name, "status": status}]}))
        self.step("reports")
        results = json.loads((runtime / "vitest-report.json").read_text())["testResults"]
        self.assertCountEqual(results, [
            {"name": "unit", "status": "failed"}, {"name": "postgres", "status": "passed"},
        ])

    def test_missing_test_list_cannot_be_mistaken_for_an_empty_selection(self):
        plan = self.root / "plan"
        plan.write_text(json.dumps({
            "checks": {"pythonDirs": []},
            "vitest": {"unit": [], "archive": [], "perf": []},
        }))
        result = self.step("checks", 5, SOP_PLUS_CI_PLAN=plan, GITHUB_OUTPUT=self.root / "out")
        self.assertIn("Incomplete Vitest project selection", result.stderr)
