"""Live: what a person meets when Codex runs `pw` inside its own sandbox.

Run with `python3 scripts/e2e.py codex_sandbox`. Needs the `codex` command, but no account: `codex sandbox`
runs one command the way Codex would. It is skipped where Codex is not installed. On Windows,
CODEX_WINDOWS_SANDBOX=elevated tries the stronger one, which adds accounts to the computer: only for CI,
and with `--jobs 1`, because each test gives those accounts a new password.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

import support

E2E = os.environ.get("BROWSER_SENSE_E2E") == "1"
CODEX = shutil.which("codex")
STRONGER = os.environ.get("CODEX_WINDOWS_SANDBOX") == "elevated"


@unittest.skipUnless(E2E and CODEX, "Live browser test with Codex installed: python3 scripts/e2e.py codex_sandbox")
class CodexSandboxE2E(unittest.TestCase):
    def setUp(self):
        scratch = support.Scratch("bs-codex-", os.environ.get("BROWSER_SENSE_E2E_SCRATCH"))
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()  # the sandbox lets commands write here, and nowhere else
        for folder in ("home", "codex", "temp"):
            (self.root / folder).mkdir()
        # Installed for this person already: the sandbox cannot even read it anywhere else.
        installed = Path(support.playwright_cli()[1]).parents[3]
        shutil.copytree(installed, self.root / "home/.local/share/browser-sense" / installed.name, symlinks=True)
        self.env = {key: value for key, value in support.as_a_person(dict(os.environ)).items()
                    if not key.startswith(("PLAYWRIGHT_", "PW_", "CLAUDE", "CODEX_", "LOCAL_SYSTEM_"))}
        self.env.update(support.home(self.root / "home"), CODEX_HOME=str(self.root / "codex"),
                        TEMP=str(self.root / "temp"), TMP=str(self.root / "temp"), TMPDIR=str(self.root / "temp"),
                        CODEX_THREAD_ID="somebody-new", PYTHONDONTWRITEBYTECODE="1", DISABLE_TELEMETRY="1")

    def pw(self, *args: str) -> tuple[int, str]:
        options = ["-c", "sandbox_mode=workspace-write", "-c", "sandbox_workspace_write.network_access=true"]
        if support.WINDOWS:
            options += ["-c", f"windows.sandbox={'elevated' if STRONGER else 'unelevated'}"]
        result = subprocess.run([CODEX, "sandbox", *options, "--", sys.executable, str(support.ADAPTER), *args],
                                env=self.env, cwd=self.root, encoding="utf-8", errors="replace", capture_output=True, timeout=240)
        return result.returncode, result.stdout + result.stderr

    def check_that_the_agent_is_sent_out(self) -> str:
        code, said = self.pw("setup")
        self.assertNotEqual(code, 0, said)
        self.assertIn("outside the sandbox", said)
        self.assertNotIn("Traceback", said)
        code, doctor = self.pw("doctor")
        self.assertNotEqual(code, 0, doctor)
        self.assertNotIn("Setup is done", doctor)
        self.assertNotIn("It works", doctor)
        return said

    def test_a_sandbox_that_blocks_our_folders(self):
        self.check_that_the_agent_is_sent_out()

    @unittest.skipUnless(support.WINDOWS, "elsewhere the folders are open already")
    def test_a_sandbox_that_blocks_only_chrome(self):
        """The person allowed the folders one by one, and then Chrome could not start."""
        everyone = "*S-1-1-0:(OI)(CI)F"
        subprocess.run(["icacls", str(self.root), "/grant", everyone, "/T", "/Q"], check=True, capture_output=True)
        self.env["PLAYWRIGHT_BROWSERS_PATH"] = str(self.root / "browsers")
        said = self.check_that_the_agent_is_sent_out()
        if STRONGER:  # the other one keeps the folders closed whatever the person allows
            self.assertRegex(said, "✗ Browser")


if __name__ == "__main__":
    unittest.main()
