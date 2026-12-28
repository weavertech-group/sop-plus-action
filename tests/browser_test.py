"""Exercise browser workflow commands with synthetic Docker and Node CLIs."""

import hashlib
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
if "--config" in args:
    Path(args[args.index("--config") + 1], "config.json").write_text("test-only")
operation = args[2] if args[0] == "--config" else args[0]
if os.getenv("FAIL") in (operation, args[-1]):
    print("observed value")
    print("expected value", file=sys.stderr)
    sys.exit(42)
if args[:2] == ["image", "inspect"]:
    if not os.getenv("CACHE"):
        sys.exit(1)
    print(os.environ["CACHE"])
elif args[0] == "build":
    assert sys.stdin.read() == "FROM fixture\n"
    if "--iidfile" in args:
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
        cls.steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["browser"]["steps"]
        cls.commands = {
            step["id"]: step["run"]
            for group in cls.steps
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
                "GITHUB_ACTOR": "ci", "GHCR_TOKEN": "test-only", "GITHUB_OUTPUT": str(self.root / "outputs"),
                "CI_BASE_SHA": "", "RUNNER_TEMP": str(self.root), "PIN": PIN, "VERSION": "1.23.4",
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

    def test_prefetch_uses_verified_recipe_and_erases_ephemeral_credentials(self):
        def git(*args):
            return subprocess.check_output(["git", "-c", "user.name=CI", "-c", "user.email=ci@example.invalid",
                                            *args], cwd=self.root, text=True).strip()

        git("init", "-q")
        tools = self.root / "selfhost"
        tools.mkdir()
        recipe = (self.root / "Dockerfile").read_bytes()
        (tools / "Dockerfile.ci").write_bytes(recipe)
        pin = tools / "ci-runtime.json"
        pin.write_text(json.dumps({"digest": PIN, "recipeSha256": hashlib.sha256(recipe).hexdigest(),
                                   "playwright": "1.23.4"}))
        package = self.root / "package.json"
        package.write_text(json.dumps({"devDependencies": {"@playwright/test": "1.23.4"}}))
        git("add", "selfhost", "package.json")
        git("commit", "-qm", "fixture")
        base = git("rev-parse", "HEAD")
        for fail in ("", "login", "pull"):
            with self.subTest(failure=fail):
                outputs = self.root / "outputs"
                outputs.write_text("")
                login, *pulls = self.step("prefetch", CI_BASE_SHA=base, FAIL=fail)
                self.assertIn("login", login)
                self.assertNotIn("test-only", login)
                self.assertEqual([pull[-1] for pull in pulls], [] if fail == "login" else [
                    "ghcr.io/weavertech-group/sop-plus-ci-runtime@" + PIN,
                ])
                self.assertFalse(Path(login[1]).exists())
                self.assertEqual(outputs.read_text(), f"digest={PIN}\n" if fail else "")
        for changed in (package, tools / "Dockerfile.ci", pin):
            old = changed.read_text()
            changed.write_text(old.replace("1.23.4", "2.0.0") if changed == package else old + " ")
            git("commit", "-qam", "changed input")
            self.assertEqual(self.step("prefetch", CI_BASE_SHA=base), [])
            changed.write_text(old)
            git("commit", "-qam", "restore input")

    def test_cache_publisher_requires_the_matching_tools_and_a_real_smoke_step_before_save(self):
        publisher = yaml.safe_load((WORKFLOW.parent / "tools.yml").read_text())["jobs"]["tools"]
        steps = publisher["steps"]
        command = next(step["run"] for step in steps if "run" in step)
        recipe = b"FROM fixture\n"
        directory = self.root / "selfhost"
        directory.mkdir()
        (directory / "Dockerfile.ci").write_bytes(recipe)
        (directory / "ci-runtime.json").write_text(json.dumps({
            "digest": PIN, "recipeSha256": hashlib.sha256(recipe).hexdigest(), "playwright": "1.23.4",
        }))
        for version, failure, operations in (
            ("1.23.4", "", ["build", "run", "save"]),
            ("1.23.4", "run", ["build", "run"]),
            ("2.0.0", "", []),
        ):
            (self.root / "package.json").write_text(json.dumps({"devDependencies": {"@playwright/test": version}}))
            calls = self.root / "calls"
            calls.write_text("")
            result = subprocess.run(["bash", "-eo", "pipefail", "-c", command],
                                    cwd=self.root, timeout=5, capture_output=True, text=True,
                                    env={"PATH": f"{self.root}:{os.environ['PATH']}", "RUNNER_TEMP": directory,
                                         "FAIL": failure})
            self.assertEqual(result.returncode == 0, "save" in operations, result.stderr)
            args = [json.loads(line) for line in calls.read_text().splitlines()]
            self.assertEqual([call[0] for call in args], operations)
            if args:
                self.assertEqual(args[0][-1], "-")
                self.assertEqual(args[0][2], "sop-ci-tools:" + PIN.split(":")[1])

    def test_trusted_tool_setup_finishes_before_installing_candidate_dependencies(self):
        expected = ["prefetch", "restore", "tools", "Install locked dependencies"]
        serial = {
            step.get("id", step.get("name")): step
            for step in self.steps if not step.get("background")
        }
        self.assertEqual([name for name in serial if name in expected], expected)
        restore, tools = serial["restore"], serial["tools"]
        self.assertTrue(restore["uses"].startswith("actions/cache/restore@"))
        self.assertEqual(restore["if"], "steps.prefetch.outputs.digest != ''")
        self.assertNotIn("restore-keys", restore["with"])
        self.assertEqual(tools["if"], "steps.restore.outputs.cache-hit == 'true'")

    def test_candidate_jobs_cannot_write_the_tool_cache_and_only_reuse_matching_tools(self):
        workflow = yaml.safe_load(WORKFLOW.read_text())
        for job in workflow["jobs"].values():
            self.assertIn(job.get("cache-mode", workflow["cache-mode"]), ("read", "none"))
        load, inspect = self.step("tools", CACHE=CACHED)
        self.assertEqual(load[0], "load")
        self.assertEqual(inspect[-1], "sop-ci-tools:" + PIN.split(":")[1])
        self.assertIn("image=" + CACHED, (self.root / "outputs").read_text())
        self.step("image", PINNED=PIN, TOOL_PIN=PIN, TOOL_IMAGE=CACHED)
        self.assertEqual(self.image.read_text().strip(), CACHED)
        self.step("image", PINNED=PIN, TOOL_PIN="sha256:" + "e" * 64, TOOL_IMAGE=CACHED)
        self.assertEqual(self.image.read_text().strip(), BUILT)

    def test_cache_load_or_tag_lookup_failure_falls_back_to_a_local_build(self):
        for failure, operations in (("load", ["load"]), ("image", ["load", "image"])):
            with self.subTest(failure=failure):
                outputs = self.root / "outputs"
                outputs.write_text("")
                calls = self.step("tools", FAIL=failure, CACHE=CACHED)
                self.assertEqual([call[0] for call in calls], operations)
                self.assertEqual(outputs.read_text(), "")
                self.step("image", PINNED=PIN, TOOL_PIN=PIN)
                self.assertEqual(self.image.read_text().strip(), BUILT)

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
