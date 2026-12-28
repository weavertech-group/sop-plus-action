"""Run the actual browser commands on a disposable hosted runner without private checkout."""
import os
from pathlib import Path
import subprocess
import tempfile

import yaml


WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/tests.yml"
steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["browser"]["steps"]
commands = {step["id"]: step["run"] for group in steps
            for step in group.get("parallel", [group]) if "id" in step and "run" in step}

PROBE = """
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { existsSync, writeFileSync } from "node:fs";
import { networkInterfaces } from "node:os";
import { chromium } from "@playwright/test";
assert.notEqual(process.getuid(), 0);
assert(!existsSync('/var/run/docker.sock'));
assert(!existsSync('/run/docker.sock'));
assert(!process.env.GITHUB_ACTIONS && !process.env.SYNTHETIC_PRIVATE_VALUE);
assert.equal(process.env.SOP_PLUS_CI_BROWSER_LANE, 'all');
assert(!existsSync('/tmp/ci-host-only'));
writeFileSync('/tmp/ci-service-only', '');
writeFileSync('.runtime/report', 'ok');
if (process.env.SOP_PLUS_OPERATIONS_DATABASE_URL) {
    const rows = execFileSync('psql', [process.env.SOP_PLUS_OPERATIONS_DATABASE_URL, '-Atc', 'select 42']);
    assert.equal(rows.toString().trim(), '42');
} else {
    assert.deepEqual(Object.keys(networkInterfaces()), ['lo']);
}
const browser = await chromium.launch();
try {
    const page = await browser.newPage();
    await page.setContent('<button>Open</button>');
    await page.getByRole('button', {name:'Open'}).click();
} finally { await browser.close(); }
"""

if __name__ == "__main__":
    with tempfile.TemporaryDirectory(dir=os.environ["GITHUB_WORKSPACE"]) as directory:
        root = Path(directory)
        (root / "scripts").mkdir()
        (root / ".runtime").mkdir()
        (root / "scripts/ci-browser-groups.mjs").write_text(PROBE)
        (root / "package.json").write_text('{"private":true}')
        version = "1.62.1"
        env = dict(os.environ, SOP_PLUS_CI_BROWSER_LANE="all", GROUPED="false",
                   MEDIA="full" if os.environ["DATABASE"] == "true" else "none",
                   PLAYWRIGHT_BROWSERS_PATH=os.environ["RUNNER_TEMP"] + "/pw-browsers",
                   VERSION=version, SYNTHETIC_PRIVATE_VALUE="test-only",
                   SOP_PLUS_CI_PLAN=str(root / ".runtime/ci-plan.json"))
        subprocess.run(["pnpm", "add", "--ignore-scripts", "@playwright/test@" + version], cwd=root, check=True)
        Path("/tmp/ci-host-only").touch()
        for step in ("packages", "chromium", "smoke", "suites"):
            print(f"::group::{step}", flush=True)
            subprocess.run(["bash", "-eo", "pipefail", "-c", commands[step]], cwd=root, env=env, check=True)
            print("::endgroup::", flush=True)
        assert not Path("/tmp/ci-service-only").exists()
        assert (root / ".runtime/report").read_text() == "ok"
