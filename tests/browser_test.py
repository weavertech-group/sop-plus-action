"""Exercise browser workflow commands with synthetic Docker and Node CLIs."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml


WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/tests.yml"
CONTAINER = "sop-plus-ci-browser-19-42-1"
PIN = "sha256:" + "d" * 64
BUILT = "sha256:" + "b" * 64
CACHED = "sha256:" + "a" * 64

CLI = r"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
if Path(sys.argv[0]).name == "node":
    args.insert(0, "node")
with open("calls", "a") as log:
    print(json.dumps(args), file=log)
if os.getenv("FAIL") in (args[0], args[-1]):
    print("observed value")
    print("expected value", file=sys.stderr)
    sys.exit(42)
if args[:2] == ["image", "inspect"]:
    if not os.getenv("CACHE"):
        sys.exit(1)
    print(os.environ["CACHE"])
elif args[0] == "build":
    assert sys.stdin.read() == "FROM fixture\n"
    Path(args[args.index("--iidfile") + 1]).write_text("sha256:" + "b" * 64)
elif args[0] == "ps" and os.getenv("LEFTOVER"):
    print(os.environ["LEFTOVER"])
elif args[0] == "run" and os.getenv("GROUPED") == "true":
    command = args[args.index(Path(".runtime/browser-image").read_text().strip()) + 1:]
    os.execvp(command[0], command)
"""


class BrowserSteps(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["browser"]["steps"]
        cls.commands = {
            step["id"]: step["run"]
            for group in steps
            for step in group.get("parallel", [group])
            if "id" in step and "run" in step
        }

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / ".runtime").mkdir()
        self.image = self.root / ".runtime/browser-image"
        (self.root / "Dockerfile").write_text("FROM fixture\n")
        docker = self.root / "docker"
        docker.write_text(CLI)
        docker.chmod(0o755)
        (self.root / "node").symlink_to(docker)

    def step(self, name, status=0, **env):
        calls = self.root / "calls"
        calls.write_text("")
        result = subprocess.run(
            ["bash", "-eo", "pipefail", "-c", self.commands[name]], cwd=self.root,
            capture_output=True, text=True, timeout=5,
            env={
                "PATH": f"{self.root}:{os.environ['PATH']}",
                "GITHUB_STEP_SUMMARY": str(self.root / "summary"),
                "RECIPE": "Dockerfile", "PLAYWRIGHT_VERSION": "1.23.4", "PINNED": "",
                "BROWSER_CONTAINER": CONTAINER, "SERVICE_NETWORK": "fixture-network",
                "GROUPED": "false", "RUNTIME": "full",
                "SOP_PLUS_OPERATIONS_DATABASE_URL": "postgresql://fixture@postgres/fixture",
                **env,
            },
        )
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        if status == 42:
            self.assertIn("observed value", result.stdout)
            self.assertIn("expected value", result.stderr)
        return [json.loads(line) for line in calls.read_text().splitlines()]

    def test_pinned_image_hit_miss_and_local_build(self):
        for digest, cache, expected in [(PIN, CACHED, CACHED), (PIN, "", BUILT), ("", CACHED, BUILT)]:
            with self.subTest(pin=digest, cache=cache):
                self.image.unlink(missing_ok=True)
                calls = self.step("image", PINNED=digest, CACHE=cache)
                if digest:
                    inspect = calls.pop(0)
                    self.assertEqual(inspect[:2], ["image", "inspect"])
                    self.assertIn("@" + PIN, " ".join(inspect))
                if expected == BUILT:
                    build = calls.pop(0)
                    self.assertEqual(build[0], "build")
                    self.assertIn("PLAYWRIGHT_VERSION=1.23.4", build)
                self.assertEqual(calls, [])
                self.assertEqual(self.image.read_text().strip(), expected)
                smoke, = self.step("smoke")
                self.assertIn(expected, smoke)
                self.assertIn("/tmp/verify-ci-runtime.sh", smoke)

    def test_invalid_cached_id_fails_closed(self):
        self.step("image", status=1, PINNED=PIN, CACHE="mutable:latest")

    def test_client_modes_and_failures(self):
        for modes in ("auth", "noauth", "auth,noauth"):
            flags = [] if modes == "auth,noauth" else [f"--{modes}-only"]
            self.assertEqual(self.step("clients", MODES=modes), [
                ["node", "scripts/build-e2e-client.mjs", "--force", *flags],
            ])
        self.assertEqual(self.step("clients", status=2, MODES="unknown"), [])
        self.step("clients", status=42, MODES="auth", FAIL="node")

    def test_chromium_proof_uses_its_own_image_offline(self):
        self.image.write_text(CACHED)
        (self.root / "selfhost").mkdir()
        (self.root / "selfhost/Dockerfile.ci-chromium").write_text("FROM fixture\n")
        build, proof = self.step("chromium")
        self.assertEqual(build[0], "build")
        self.assertIn(BUILT, proof)
        self.assertEqual(proof[proof.index("--network") + 1], "none")
        self.assertIn(f"{self.root}:/workspace:ro", proof)
        self.assertEqual(self.image.read_text(), CACHED)
        self.step("chromium", status=42, FAIL="run")

    def test_build_smoke_and_suite_failures_retain_diagnostics(self):
        self.step("image", status=42, FAIL="build")
        self.image.write_text(BUILT)
        for name in ("smoke", "volume", "suites"):
            with self.subTest(step=name):
                self.step(name, status=42, FAIL="run")

    def test_suite_isolation_and_volume(self):
        self.image.write_text(BUILT)
        volume = CONTAINER + "-runtime"
        create, initialize = self.step("volume")
        self.assertEqual(create, ["volume", "create", volume])
        self.assertIn(f"type=volume,source={volume},target=/runtime", initialize)
        self.assertIn(BUILT, initialize)
        self.assertEqual(initialize[-3:], ["chown", f"{os.getuid()}:{os.getgid()}", "/runtime"])
        for runtime in ("full", "chromium"):
            with self.subTest(runtime=runtime):
                run, = self.step("suites", RUNTIME=runtime)
                self.assertIn(BUILT, run)
                self.assertEqual(run[run.index("--name") + 1], CONTAINER)
                self.assertEqual(run[run.index("--network") + 1], "fixture-network")
                self.assertEqual(run[run.index("--user") + 1], f"{os.getuid()}:{os.getgid()}")
                self.assertIn(f"type=volume,source={volume},target=/runtime", run)
                self.assertIn("SOP_PLUS_CI_RUNTIME_ROOT=/runtime", run)
                command = " ".join(run)
                self.assertEqual(command.count("ci-browser-groups.mjs"), 1)
                self.assertEqual("SOP_PLUS_OPERATIONS_DATABASE_URL" in command, runtime == "full")
                self.assertNotRegex(command, r"docker\.sock|GHCR_TOKEN|GITHUB_TOKEN|--network[= ]host")

    def test_older_grouped_suites_run_both_groups_and_preserve_either_failure(self):
        self.image.write_text(BUILT)
        for failed in ("", "a", "b"):
            with self.subTest(failed=failed):
                run, *groups = self.step("suites", status=42 if failed else 0, GROUPED="true", FAIL=failed)
                self.assertIn(BUILT, run)
                self.assertEqual(groups, [["node", "scripts/ci-browser-groups.mjs", g] for g in ("a", "b")])

    def test_full_image_without_a_database_stays_offline(self):
        self.image.write_text(BUILT)
        run, = self.step("suites", RUNTIME="full", SERVICE_NETWORK="none")
        self.assertEqual(run[run.index("--network") + 1], "none")
        self.assertNotIn("SOP_PLUS_OPERATIONS_DATABASE_URL", run)

    def test_cleanup_removes_only_the_current_container_by_id_and_its_volume(self):
        for leftover in ("", "c" * 64):
            with self.subTest(leftover=leftover):
                query, *removals = self.step("cleanup", LEFTOVER=leftover)
                self.assertIn(f"name=^/{CONTAINER}$", query)
                self.assertIn("--no-trunc", query)
                if leftover:
                    self.assertEqual(removals.pop(0), ["rm", "-f", leftover])
                self.assertEqual(removals, [["volume", "rm", CONTAINER + "-runtime"]])

    def test_cleanup_rejects_unsafe_identities(self):
        self.assertEqual(self.step("cleanup", status=1, BROWSER_CONTAINER=".*"), [])
        calls = self.step("cleanup", status=1, LEFTOVER="unrelated")
        self.assertFalse(any(call[0] == "rm" for call in calls))


if __name__ == "__main__":
    unittest.main()
