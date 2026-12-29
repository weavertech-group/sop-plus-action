"""Exercise the hosted native browser commands with synthetic plans and executables."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml


WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/tests.yml"
WORKFLOW_DATA = yaml.safe_load(WORKFLOW.read_text())
PUBLISHERS = yaml.safe_load((WORKFLOW.parent / "tools.yml").read_text())["jobs"]
BROWSER = WORKFLOW_DATA["jobs"]["browser"]
STEPS = [step for group in BROWSER["steps"] for step in group.get("parallel", [group])]
COMMANDS = {step["id"]: step["run"] for step in STEPS if "id" in step and "run" in step}
COMMANDS["download"] = PUBLISHERS["archives"]["steps"][0]["run"]

CLI = r"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
name, args = Path(sys.argv[0]).name, sys.argv[1:]
with open("calls", "a") as log:
    print(json.dumps([name, *args]), file=log)
if name == os.getenv("FAIL") or (args and args[-1] == os.getenv("FAIL")):
    print("observed value")
    print("expected value", file=sys.stderr)
    sys.exit(42)
if name == "docker":
    print(os.getenv("PID", "421"))
if name == "dpkg-query":
    for package in args[2:]:
        print("installed" if os.getenv("INSTALLED") else "missing")
if name == "pnpm" and "--version" in args:
    print("Version " + os.getenv("CLI_VERSION", "1.23.4"))
if name == "git":
    if args[:2] == ["cat-file", "-e"]:
        sys.exit(0 if "STABLE_CONFIG" in os.environ else 1)
    if args[0] == "show":
        print(os.environ["STABLE_CONFIG"])
    if args[:2] == ["cat-file", "-t"]:
        if not (os.getenv("STABLE_PRESENT") or Path("stable-fetched").exists()):
            sys.exit(1)
        print("commit")
    if "fetch" in args:
        Path("stable-fetched").touch()
if name == "sudo" and "bash" in args:
    os.execvp("bash", args[args.index("bash"):])
if name == "sudo" and "--download-only" in args:
    folder = Path(next(arg.split("=", 1)[1] for arg in args if arg.startswith("Dir::Cache::archives=")))
    (folder / "lock").touch()
    (folder / "partial" / "unfinished.deb").touch()
    (folder / (os.environ["PROFILE"] + ".deb")).touch()
"""


class BrowserSteps(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "package.json").write_text(json.dumps({"devDependencies": {"@playwright/test": "1.23.4"}}))
        for name in ("node", "docker", "dpkg-query", "git", "pnpm", "sudo"):
            cli = self.root / name
            cli.write_text(CLI)
            cli.chmod(0o755)

    def step(self, name, status=0, **env):
        calls = self.root / "calls"
        calls.write_text("")
        result = subprocess.run(
            ["bash", "-eo", "pipefail", "-c", COMMANDS[name]], cwd=self.root,
            capture_output=True, text=True, timeout=10,
            env={
                "PATH": f"{self.root}:{os.environ['PATH']}",
                "RUNNER_TEMP": str(self.root),
                "GITHUB_OUTPUT": str(self.root / "outputs"), "SOP_PLUS_CI_PLAN": str(self.root / "plan"),
                "PLAYWRIGHT_BROWSERS_PATH": str(self.root / "pw"), "VERSION": "1.23.4",
                "SOP_PLUS_CI_BROWSER_LANE": "all", "DATABASE": "false", "GROUPED": "false",
                "SOURCE_SHA": "b" * 40, "SOURCE_READ_TOKEN": "synthetic-read-credential",
                "POSTGRES_ID": "a" * 64, **env,
            },
        )
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        if status == 42:
            self.assertIn("observed value", result.stdout)
            self.assertIn("expected value", result.stderr)
        return [json.loads(line) for line in calls.read_text().splitlines()]

    def test_selected_tools_and_split_ownership_are_checked_before_setup(self):
        for runtime, media in (("none", "none"), ("chromium", "none"), ("full", "pdf"), ("full", "full")):
            plan = {"mode": "selective", "browserPostgres": media == "full", "browser": {
                "runtime": runtime, "mode": "none" if runtime == "none" else "selective",
                "tools": {"media": media, "clientModes": "none", "lane": "all"},
            }}
            (self.root / "plan").write_text(json.dumps(plan))
            output = self.root / "outputs"
            output.write_text("")
            self.step("plan")
            values = dict(line.split("=", 1) for line in output.read_text().splitlines())
            self.assertEqual(values["media"], media)
            self.assertEqual(values["database"], str(media == "full").lower())
            self.step("plan", status=5, SOP_PLUS_CI_BROWSER_LANE="journeys")
        plan["mode"] = plan["browser"]["mode"] = "full"
        plan["browser"]["tools"]["lane"] = "workflows"
        (self.root / "plan").write_text(json.dumps(plan))
        self.step("plan", SOP_PLUS_CI_BROWSER_LANE="workflows")
        self.step("plan", status=5)
        plan["mode"] = "selective"
        (self.root / "plan").write_text(json.dumps(plan))
        self.step("plan", SOP_PLUS_CI_BROWSER_LANE="workflows")
        for invalid in ("selective", "none"):
            partial = {**plan, "browser": {**plan["browser"], "mode": invalid}}
            (self.root / "plan").write_text(json.dumps(partial))
            self.step("plan", status=5, SOP_PLUS_CI_BROWSER_LANE="workflows")
        for key, value in (("media", "none"), ("playwright", "2.0.0"), ("clientModes", "auth\ninjected=yes")):
            bad = json.loads(json.dumps(plan))
            bad["browser"]["tools"][key] = value
            (self.root / "plan").write_text(json.dumps(bad))
            self.step("plan", status=5, SOP_PLUS_CI_BROWSER_LANE="workflows")

    def test_matrix_has_no_partial_split_or_fail_fast(self):
        matrix = BROWSER["strategy"]
        self.assertFalse(matrix["fail-fast"])
        self.assertIn("""inputs.split_browser && '["workflows","journeys"]' || '["all"]'""", matrix["matrix"]["lane"])
        self.assertEqual(BROWSER["env"]["SOP_PLUS_CI_BROWSER_LANE"], "${{ matrix.lane }}")

    def test_stable_fetch_uses_only_the_pinned_sha_before_candidate_code_runs(self):
        self.assertEqual(self.step("stable-source"), [["git", "cat-file", "-e", "b" * 40 + ":config/stable-ui.json"]])
        revision = "9" * 40
        configured = json.dumps({"revision": revision})
        calls = self.step("stable-source", STABLE_CONFIG=configured, STABLE_PRESENT="1")
        self.assertEqual(calls[-1], ["git", "cat-file", "-t", revision])
        self.assertFalse(any("fetch" in call for call in calls))
        fetch, = [call for call in self.step("stable-source", STABLE_CONFIG=configured) if "fetch" in call]
        self.assertEqual(fetch[-3:], ["--no-recurse-submodules", "https://github.com/weavertech-group/sop-plus.git", revision])
        self.assertNotIn("synthetic-read-credential", " ".join(fetch))
        self.assertFalse(any("fetch" in call for call in self.step(
            "stable-source", status=4, STABLE_CONFIG=json.dumps({"revision": "refs/heads/main"}),
        )))
        fetch_index = next(i for i, step in enumerate(STEPS) if step.get("id") == "stable-source")
        candidate_index = next(i for i, step in enumerate(STEPS) if step.get("id") == "candidate")
        setup_index = next(i for i, step in enumerate(STEPS) if step.get("uses", "").startswith("actions/setup-node@"))
        self.assertLess(candidate_index, fetch_index)
        self.assertLess(fetch_index, setup_index)

    def test_dual_client_production_build_requires_its_own_database_suite(self):
        plan = {"mode": "full", "browserPostgres": True, "browser": {
            "mode": "full", "runtime": "full", "activeSuites": ["organization-ui"],
            "tools": {"media": "full", "clientModes": "none", "lane": "journeys", "organizationUi": True},
        }}
        (self.root / "plan").write_text(json.dumps(plan))
        self.step("plan", SOP_PLUS_CI_BROWSER_LANE="journeys")
        self.assertIn("organizationUi=true", (self.root / "outputs").read_text().splitlines())
        expected = ["node", "scripts/verify-organization-ui.mjs", "--build", ".runtime/organization-ui-build"]
        self.assertEqual(self.step("organization-ui"), [expected])
        self.step("organization-ui", status=42, FAIL="node")
        for database, organization_ui in ((False, True), (True, False), (True, "true")):
            plan["browserPostgres"] = database
            plan["browser"]["tools"]["organizationUi"] = organization_ui
            (self.root / "plan").write_text(json.dumps(plan))
            self.step("plan", status=5, SOP_PLUS_CI_BROWSER_LANE="journeys")

    def test_browser_cache_is_exact_read_only_and_contains_no_checkout(self):
        self.assertEqual(WORKFLOW_DATA["permissions"], {})
        self.assertEqual(BROWSER["cache-mode"], "read")
        self.assertNotIn("permissions", BROWSER)
        for job in WORKFLOW_DATA["jobs"].values():
            self.assertIn(job.get("cache-mode", WORKFLOW_DATA["cache-mode"]), ("read", "none"))
        restore, = [step for step in STEPS if step.get("with", {}).get("path", "").endswith("/pw-browsers")]
        self.assertTrue(restore["uses"].startswith("actions/cache/restore@"))
        self.assertNotIn("restore-keys", restore["with"])
        self.assertEqual(restore["with"]["path"], "${{ runner.temp }}/pw-browsers")
        publisher = PUBLISHERS["tools"]
        cache, = [step for step in publisher["steps"] if step.get("id") == "cache"]
        self.assertEqual(cache["with"]["path"], restore["with"]["path"])
        self.assertEqual(cache["with"]["key"], restore["with"]["key"].replace("steps.plan", "steps.version"))
        self.assertEqual(publisher["steps"][0]["with"]["sparse-checkout"], "/package.json")
        self.assertFalse(publisher["steps"][0]["with"]["persist-credentials"])

    def test_only_main_seeds_archives_and_each_job_restores_its_own_tools(self):
        writer = PUBLISHERS["archives"]
        self.assertEqual(writer["if"], "github.ref == 'refs/heads/main'")
        download, save = writer["steps"]
        self.assertNotIn("uses", download)
        self.assertTrue(save["uses"].startswith("actions/cache/save@"))
        self.assertEqual(save["with"]["path"], "${{ runner.temp }}/apt-archives/*.deb")
        for job, profiles in (("host", ["media"]), ("archive", ["media"]), ("browser", ["media", "fonts"])):
            consumer = WORKFLOW_DATA["jobs"][job]
            self.assertEqual(consumer["cache-mode"], "read")
            restores = [step for step in consumer["steps"] if "restore-keys" in step.get("with", {})]
            self.assertEqual(len(restores), len(profiles))
            for step, profile in zip(restores, profiles):
                self.assertTrue(step["uses"].startswith("actions/cache/restore@"))
                self.assertEqual(step["with"]["path"], save["with"]["path"])
                prefix = save["with"]["key"].replace("${{ matrix.profile }}", profile).split("${{ github.run_id }}")[0]
                self.assertEqual(step["with"]["restore-keys"], prefix)
                self.assertIn("steps.plan.outputs.", step["if"])
        for job in ("host", "archive"):
            install, = [step for step in WORKFLOW_DATA["jobs"][job]["steps"] if step.get("env", {}).get("MEDIA") == "host"]
            self.assertEqual(install["run"], COMMANDS["packages"])

    def test_cold_and_warm_installs_resolve_current_packages_and_exclude_partial_downloads(self):
        archives = self.root / "apt-archives"
        cold = self.step("packages", MEDIA="host")
        self.assertIn("libreoffice-impress", cold[-1])
        self.assertIn(f"Dir::Cache::archives={archives}", cold[-1])
        for profile in ("media", "fonts"):
            update, download = self.step("download", PROFILE=profile)
            self.assertIn("update", update)
            self.assertIn("--download-only", download)
            self.assertEqual("fonts-noto-cjk" in download, profile == "fonts")
            self.assertEqual("ffmpeg" in download, profile == "media")
        self.assertEqual(sorted(p.name for p in archives.iterdir()), ["fonts.deb", "media.deb", "partial"])
        self.assertEqual(self.step("packages", MEDIA="host"), cold)
        self.step("packages", MEDIA="host", FAIL="libreoffice-impress", status=42)

    def test_native_dependencies_and_install_failures(self):
        for media in ("none", "pdf", "full"):
            query, update, install = self.step("packages", MEDIA=media)
            self.assertIn("fonts-noto-cjk", install)
            self.assertEqual("poppler-data" in install, media != "none")
            for package in ("libreoffice-calc", "libreoffice-writer", "ffmpeg"):
                self.assertEqual(package in install, media == "full")
            self.assertIn("update", update)
            self.assertEqual(self.step("packages", MEDIA=media, INSTALLED="true"), [query])
        self.step("packages", MEDIA="full", FAIL="sudo", status=42)
        self.step("packages", MEDIA="unknown", status=2)
        self.assertEqual(self.step("chromium")[-1], ["pnpm", "exec", "playwright", "install", "chromium"])
        self.step("chromium", CLI_VERSION="1.23.5", status=1)
        self.step("chromium", FAIL="chromium", status=42)
        self.step("smoke", FAIL="node", MEDIA="full", status=42)

    def test_client_modes_and_failures(self):
        for modes in ("auth", "noauth", "auth,noauth"):
            flags = [] if modes == "auth,noauth" else [f"--{modes}-only"]
            self.assertEqual(self.step("clients", MODES=modes), [
                ["node", "scripts/build-e2e-client.mjs", "--force", *flags],
            ])
        self.step("clients", status=2, MODES="unknown")
        self.step("clients", status=42, MODES="auth", FAIL="node")

    def test_only_the_service_network_is_shared_and_failure_is_visible(self):
        offline, = self.step("suites")
        self.assertIn("--property=PrivateNetwork=yes", offline)
        self.assertNotIn("SOP_PLUS_OPERATIONS_DATABASE_URL", " ".join(offline))
        inspect, database = self.step("suites", DATABASE="true")
        self.assertEqual(inspect[-1], "a" * 64)
        self.assertIn("--property=NetworkNamespacePath=/proc/421/ns/net", database)
        self.assertNotIn("--property=PrivateNetwork=yes", database)
        for run in (offline, database):
            self.assertIn("--wait", run)
            self.assertIn("--property=PrivateTmp=yes", run)
            self.assertIn("--property=NoNewPrivileges=yes", run)
            self.assertIn("--property=ProtectHome=tmpfs", run)
            self.assertIn("-i", run)
            self.assertEqual(run[-2:], ["node", "scripts/ci-browser-groups.mjs"])
        self.step("suites", DATABASE="true", POSTGRES_ID="", status=1)
        self.step("suites", DATABASE="true", PID="0", status=1)
        self.step("suites", FAIL="sudo", status=42)

    def test_older_grouped_suites_run_both_groups_and_preserve_either_failure(self):
        for failed in ("a", "b"):
            _, *groups = self.step("suites", status=42, GROUPED="true", FAIL=failed)
            self.assertEqual(groups, [["node", "scripts/ci-browser-groups.mjs", g] for g in ("a", "b")])
