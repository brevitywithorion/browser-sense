from __future__ import annotations

import contextlib
import importlib.util
import io
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/check_publication.py"
SPEC = importlib.util.spec_from_file_location("check_publication", SCRIPT)
assert SPEC and SPEC.loader
pub = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pub)


class PublicationCheckTests(unittest.TestCase):
    def test_detects_classic_and_fine_grained_github_tokens(self):
        classic = ("ghp" + "_" + "a" * 36).encode()
        fine_grained = ("github_" + "pat_" + "11ABCDEF0123456789_abcdef0123456789").encode()
        self.assertIn("GitHub credential", pub.content_issues(classic))
        self.assertIn("GitHub credential", pub.content_issues(fine_grained))
        self.assertEqual(pub.content_issues(b"github_pat_short"), [])

    def test_detects_unix_and_windows_home_paths(self):
        mac_path = ("/Users" + "/alice/project").encode()
        linux_path = ("/home" + "/alice/project").encode()
        win_path = ("C:\\" + "Users\\alice\\project").encode()
        win_json_path = ('{"dir": "C:\\\\' + 'Users\\\\alice\\\\project"}').encode()
        win_slash_path = ("C:/" + "Users/alice/project").encode()

        for sample in (mac_path, linux_path, win_path, win_json_path, win_slash_path):
            with self.subTest(sample=sample):
                self.assertIn("developer home path", pub.content_issues(sample))

        self.assertEqual(pub.content_issues(b"C:\\Program Files\\Chrome\\chrome.exe"), [])

    def test_main_reports_only_category_and_filename_never_secret_text(self):
        secret = "github_" + "pat_" + "11SECRETVALUE9876543210_abcdefghijklmnop"
        win_home = "C:\\\\" + "Users\\\\secretuser\\\\notes.txt"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "leak.json").write_text(f'{{"token": "{secret}", "path": "{win_home}"}}\n', encoding="utf-8")
            failures = pub.audit(root=root, names=["leak.json"])
            self.assertEqual(
                failures,
                [("leak.json", "GitHub credential"), ("leak.json", "developer home path")],
            )
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                original_audit = pub.audit
                pub.audit = lambda: failures
                try:
                    code = pub.main()
                finally:
                    pub.audit = original_audit
            self.assertEqual(code, 1)
            output = err.getvalue()
            self.assertIn("BLOCKED leak.json: GitHub credential", output)
            self.assertIn("BLOCKED leak.json: developer home path", output)
            self.assertNotIn(secret, output)
            self.assertNotIn("secretuser", output)

    def test_repository_passes_preflight(self):
        self.assertEqual(pub.audit(), [])


if __name__ == "__main__":
    unittest.main()
