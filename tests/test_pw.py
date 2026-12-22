from __future__ import annotations

import argparse
import contextlib
import importlib.util
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from support import WINDOWS, home, new_computer

SCRIPT = Path(__file__).parents[1] / "skills/browser-sense/scripts/pw.py"
SPEC = importlib.util.spec_from_file_location("pw_adapter", SCRIPT)
assert SPEC and SPEC.loader
pw = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pw)


class SessionTests(unittest.TestCase):
    def test_thread_session_is_default(self):
        session, args, explicit = pw.extract_session(
            ["snapshot"], {"CODEX_THREAD_ID": "abc-123"}
        )
        self.assertEqual(session, "codex-abc-123")
        self.assertEqual(args, ["snapshot"])
        self.assertFalse(explicit)

    def test_all_session_spellings_are_normalized(self):
        for args in (["-s=one", "snapshot"], ["--session", "one", "snapshot"]):
            with self.subTest(args=args):
                session, cleaned, explicit = pw.extract_session(list(args), {})
                self.assertEqual(session, "one")
                self.assertEqual(cleaned, ["snapshot"])
                self.assertTrue(explicit)

    def test_conflicting_sessions_fail(self):
        with self.assertRaises(pw.PwError):
            pw.extract_session(["-s=one", "--session=two", "snapshot"], {})


class PrivateState(unittest.TestCase):
    """The adapter's own state goes to a temporary folder, never to the home of whoever runs the tests."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        patch = mock.patch.object(pw, "_lock_root", return_value=self.root)
        patch.start()
        self.addCleanup(patch.stop)


class OpenTests(PrivateState):
    """`pw open` means: this page, in a browser like I describe."""

    def open(self, *args, running=True, mode="standalone", listening=()):
        done = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch.object(pw, "_session_is_open", return_value=running), \
                mock.patch.object(pw, "run_visible", return_value=done) as visible, \
                mock.patch.object(pw, "run_upstream", return_value=done) as attach, \
                mock.patch.object(pw, "_save_sign_in"), \
                mock.patch.object(pw.listen, "live_listeners", return_value=list(listening)), \
                contextlib.redirect_stderr(io.StringIO()) as errors, contextlib.redirect_stdout(io.StringIO()):
            code = pw.managed_open(["open", *args], "one", {"PW_BROWSER_MODE": mode})
        self.said = errors.getvalue()
        self.attached = attach.called
        return code if code is None else (visible.call_args.args[0] if visible.called else [])

    def test_a_phone_sized_screen_lasts_for_one_open(self):
        self.assertEqual(self.open("u", "--mobile", running=False), ["open", "u", "--mobile"])
        self.assertEqual(self.said, "")
        self.assertEqual(self.open("u2", "--mobile"), ["goto", "u2"])
        self.assertEqual(self.open("u3"), ["open", "u3"])
        self.assertIn("new browser window", self.said)
        self.assertEqual(self.open("u4"), ["goto", "u4"])
        self.assertEqual(self.open("u5", "--device", "iPhone 15"), ["open", "u5", "--device=iPhone 15"])

    def test_a_visible_window_and_a_profile_last_until_the_browser_closes(self):
        folder = str(self.root / "profile")
        self.open("u", "--profile", folder, running=False)
        self.assertEqual(self.open("u", "--headed"), ["open", "u", f"--profile={folder}", "--headed"])
        self.assertEqual(self.open("u2"), ["goto", "u2"])
        self.assertEqual(self.open("u3", "--profile", folder), ["goto", "u3"])
        self.assertEqual(self.open("u4", running=False), ["open", "u4"], "a closed browser is forgotten")

    def test_the_persons_own_chrome_comes_back_after_a_phone_sized_screen(self):
        self.assertEqual(self.open("u", running=False, mode="existing"), ["goto", "u"])
        self.assertTrue(self.attached)
        self.assertEqual(self.open("u", "--headed", mode="existing"), ["goto", "u"])
        self.assertFalse(self.attached)
        self.assertEqual(self.open("u", "--mobile", mode="existing"), ["open", "u", "--mobile"])
        self.assertEqual(self.open("u", mode="existing"), ["goto", "u"])
        self.assertTrue(self.attached)

    def test_options_this_adapter_does_not_know_are_left_to_playwright(self):
        for args in (("u", "--new-option"), ("u", "--headed=false"), ("u", "--device")):
            with self.subTest(args=args):
                self.assertIsNone(self.open(*args))

    def test_a_page_someone_listens_to_is_not_replaced(self):
        self.open("chat", running=False)
        for args in (("site",), ("site", "--mobile")):
            with self.subTest(args=args), self.assertRaisesRegex(pw.PwError, "listening to this page .inbox."):
                self.open(*args, listening=["inbox"])
        self.assertEqual(self.open(listening=["inbox"]), [], "asking whether the browser is ready harms nothing")

    def test_closing_forgets_the_session(self):
        env = {"PW_BROWSER_MODE": "standalone", "CLAUDE_CODE_SESSION_ID": "first"}
        done = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(pw, "prepared_environment", side_effect=dict), \
                mock.patch.object(pw, "_session_is_open", return_value=False), \
                mock.patch.object(pw, "run_visible", return_value=done):
            pw.main(["--session=work", "open", "u", "--mobile"])
            pw.listen.save_registry(self.root, "work", {"inbox": {"state": "active"}})
            self.assertTrue((self.root / "work.owner.json").exists())
            self.assertEqual(pw.main(["--session=work", "close"]), 0)
            self.assertEqual(pw.listen.load_registry(self.root, "work"), {})
            self.assertFalse(list(self.root.glob("work.*.json")))
            os.environ["CLAUDE_CODE_SESSION_ID"] = "second"
            self.assertEqual(pw.main(["--session=work", "open", "u"]), 0, "the name is free again")


    def test_a_sign_in_is_written_down_only_for_a_browser_with_its_own_folder(self):
        for options, saved in (({"--profile": "p"}, True), ({"--persistent": None}, True), ({"--headed": None}, False), (None, False)):
            with self.subTest(options=options), \
                    mock.patch.object(pw, "_opened_with", return_value=None if options is None else {"options": options}), \
                    mock.patch.object(pw, "_run_generated_code", return_value=subprocess.CompletedProcess([], 1)) as run:
                pw._save_sign_in("work", {})
                self.assertEqual(run.called, saved)

    def test_asking_for_our_browsers_does_not_watch_everybody_elses(self):
        for args, own in ((["list", "--json"], True), (["list", "--all"], False), (["snapshot"], False)):
            with self.subTest(args=args), mock.patch.object(pw.subprocess, "run") as run:
                pw.run_upstream(args, "work", {"PW_PLAYWRIGHT_CLI": shlex.quote(sys.executable)}, capture=True)
                self.assertEqual("PWTEST_SERVER_REGISTRY" in run.call_args.kwargs["env"], own)

    def test_closing_waits_until_chrome_has_written_the_sign_in_down(self):
        place = self.root / "profile/Default" / ("Network" if pw.system.WINDOWS else "")
        place.mkdir(parents=True)
        cookies, journal = place / "Cookies", place / "Cookies-journal"
        cookies.write_text("old")
        journal.write_text("")
        os.utime(cookies, (1, 1))
        steps = [lambda: journal.write_text("writing"), lambda: cookies.write_text("new"), lambda: journal.write_text("")]
        done = subprocess.CompletedProcess([], 0)
        with mock.patch.object(pw, "_opened_with", return_value={"options": {"--profile": str(self.root / "profile")}}), \
                mock.patch.object(pw, "_run_generated_code", return_value=done), \
                mock.patch.object(pw.time, "sleep", side_effect=lambda _: steps.pop(0)()):
            pw._save_sign_in("work", {})
        self.assertEqual(steps, [], "it went on before Chrome was done")

    def test_a_sign_in_is_written_down_before_the_browser_closes_or_is_replaced(self):
        env = {"PW_BROWSER_MODE": "standalone", "CLAUDE_CODE_SESSION_ID": "first"}
        folder = str(self.root / "profile")
        for again, saved in ((("close",), True), (("open", "u", "--headed"), True), (("open", "u2"), False)):
            order = []
            done = subprocess.CompletedProcess([], 0, "", "")
            with self.subTest(again=again), mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(pw, "prepared_environment", side_effect=dict), \
                    mock.patch.object(pw.listen, "live_listeners", return_value=[]), \
                    mock.patch.object(pw, "_session_is_open", side_effect=lambda *a, **k: bool(pw._opened_with("work"))), \
                    mock.patch.object(pw, "_save_sign_in", side_effect=lambda *a: order.append("saved")), \
                    mock.patch.object(pw, "run_visible", side_effect=lambda args, *a: order.append(args[0]) or done), \
                    contextlib.redirect_stderr(io.StringIO()):
                pw.main(["--session=work", "open", "u", "--profile", folder])
                order.clear()
                self.assertEqual(pw.main(["--session=work", *again]), 0)
                pw._forget_session("work")
            self.assertEqual(order[0] == "saved", saved, order)


class ArgumentTests(PrivateState):
    def test_missing_node_cli_error_has_recovery_instructions(self):
        with mock.patch.object(pw.shutil, "which", return_value=None):
            with self.assertRaises(pw.PwError) as caught:
                pw._cli_base({})
        self.assertIn("Node.js", str(caught.exception))
        self.assertIn("pw setup", str(caught.exception))

    def test_the_tested_playwright_cli_is_installed_once_and_started_without_npx(self):
        program = self.root / "cli/playwright-cli.js"

        def install(_env):
            program.parent.mkdir()
            program.write_text("")

        with mock.patch.object(pw.setup, "cli_program", return_value=program), \
                mock.patch.object(pw.shutil, "which", side_effect=lambda name, **_: f"/bin/{name}"), \
                mock.patch.object(pw.setup, "install_cli", side_effect=install) as installing:
            with self.assertRaisesRegex(pw.PwError, "not installed yet"):
                pw._cli_base({}, install=False)
            installing.assert_not_called()
            for _ in range(2):
                self.assertEqual(pw._cli_base({}), ["/bin/node", str(program)])
            installing.assert_called_once()

    def test_grouped_aliases(self):
        self.assertEqual(pw.translate_alias(["tab", "list"]), ["tab-list"])
        self.assertEqual(
            pw.translate_alias(["--json", "trace", "start"]),
            ["--json", "tracing-start"],
        )

    def test_unknown_command_passes_through(self):
        self.assertEqual(
            pw.translate_alias(["mousewheel", "0", "800"]), ["mousewheel", "0", "800"]
        )

    def test_screenshot_gets_unique_absolute_output(self):
        with tempfile.TemporaryDirectory() as directory:
            prepared, path = pw.prepared_screenshot(
                ["screenshot", "e12"], "test", {"PW_OUTPUT_DIR": directory}
            )
            self.assertTrue(path.is_absolute())
            self.assertEqual(path.parent, Path(directory).resolve())
            self.assertIn(f"--filename={path}", prepared)

    def test_upstream_output_goes_to_a_private_folder_not_the_working_one(self):
        with tempfile.TemporaryDirectory() as directory:
            env = {"PW_OUTPUT_DIR": directory}
            with mock.patch.object(pw, "_cli_base", return_value=["node"]), \
                    mock.patch.object(pw.subprocess, "run") as run:
                pw.run_upstream(["snapshot"], "test", env)
            output = Path(run.call_args.kwargs["env"]["PLAYWRIGHT_MCP_OUTPUT_DIR"])
            self.assertEqual(output, Path(directory).resolve() / "cli")
            if not WINDOWS:
                self.assertEqual(output.stat().st_mode & 0o777, 0o700)
            self.assertNotIn("PLAYWRIGHT_MCP_OUTPUT_DIR", env)
            chosen = {"PW_OUTPUT_DIR": directory, "PLAYWRIGHT_MCP_OUTPUT_DIR": "/elsewhere"}
            with mock.patch.object(pw, "_cli_base", return_value=["node"]), \
                    mock.patch.object(pw.subprocess, "run") as run:
                pw.run_upstream(["snapshot"], "test", chosen)
            self.assertEqual(run.call_args.kwargs["env"]["PLAYWRIGHT_MCP_OUTPUT_DIR"], "/elsewhere")

    def test_attach_that_never_connects_stops_with_install_help(self):
        with (
            mock.patch.object(pw, "_session_is_open", return_value=False),
            mock.patch.object(pw, "run_upstream",
                              side_effect=subprocess.TimeoutExpired(["attach"], 60)) as run,
            contextlib.redirect_stderr(io.StringIO()) as errors,
        ):
            code = pw.managed_open(["open"], "test", {})
        self.assertEqual(code, 1)
        self.assertEqual(run.call_args.kwargs["timeout"], pw.ATTACH_TIMEOUT_SECONDS)
        self.assertIn("did not connect within 60s", errors.getvalue())
        self.assertIn(pw.EXTENSION_INSTALL_URL, errors.getvalue())

    def test_failed_attach_points_to_the_extension_and_profile(self):
        failed = subprocess.CompletedProcess([], 1, "", "upstream detail")
        with (
            mock.patch.object(pw, "_session_is_open", return_value=False),
            mock.patch.object(pw, "run_upstream", return_value=failed),
            contextlib.redirect_stderr(io.StringIO()) as errors,
        ):
            code = pw.managed_open(["open"], "test", {})
        self.assertEqual(code, 1)
        message = errors.getvalue()
        self.assertIn(pw.EXTENSION_INSTALL_URL, message)
        self.assertIn("profile you used last", message)
        self.assertNotIn("upstream detail", message)

    def test_attach_timeout_is_configurable(self):
        self.assertEqual(pw._attach_timeout({"PW_ATTACH_TIMEOUT": "5"}), 5.0)
        for bad in ("0", "-3", "soon", "nan"):
            self.assertEqual(pw._attach_timeout({"PW_ATTACH_TIMEOUT": bad}), pw.ATTACH_TIMEOUT_SECONDS)

    def test_timed_out_command_stops_every_process_it_started(self):
        with tempfile.TemporaryDirectory() as directory:
            pid_file = Path(directory) / "child.pid"
            script = ("import subprocess, sys, time; sleeper = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                      f"open({str(pid_file)!r}, 'w').write(str(sleeper.pid)); time.sleep(60)")
            env = {**new_computer(Path(directory)), "PW_OUTPUT_DIR": directory}
            with (
                mock.patch.object(pw, "_cli_base", return_value=[sys.executable, "-c", script]),
                mock.patch.object(pw, "_lock_root", return_value=Path(directory)),
                self.assertRaises(subprocess.TimeoutExpired),
            ):
                pw.run_upstream(["snapshot"], "test", env, capture=True, timeout=3 if WINDOWS else 1)
            child = int(pid_file.read_text())
            for _ in range(50):
                if not pw.system.running(child):
                    break
                time.sleep(0.1)
            else:
                os.kill(child, 9)
                self.fail("the timed-out command left its child process running")

    def test_managed_attach_suppresses_upstream_output(self):
        attached = subprocess.CompletedProcess([], 0, "sensitive upstream output", "")
        with (
            mock.patch.object(pw, "_session_is_open", return_value=False),
            mock.patch.object(pw, "run_upstream", return_value=attached) as run,
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            code = pw.managed_open(["open"], "test", {})
        self.assertEqual(code, 0)
        self.assertEqual(output.getvalue(), "Attached session: test\n")
        self.assertTrue(run.call_args.kwargs["capture"])

    def test_standalone_open_does_not_attempt_extension_attach(self):
        opened = subprocess.CompletedProcess([], 0, "Own browser launched", "")
        env = {"PW_BROWSER_MODE": "standalone"}
        with (
            mock.patch.object(pw, "_session_is_open", return_value=False),
            mock.patch.object(pw, "run_upstream") as attach,
            mock.patch.object(pw, "run_visible", return_value=opened) as run,
        ):
            code = pw.managed_open(["open", "https://example.com"], "fresh-skill", env)
        self.assertEqual(code, 0)
        attach.assert_not_called()
        run.assert_called_once_with(["open", "https://example.com"], "fresh-skill", env)

    def test_standalone_environment_drops_chrome_pairing(self):
        with tempfile.TemporaryDirectory() as directory:
            env = pw.prepared_environment({
                "PW_BROWSER_MODE": "standalone",
                "PWTEST_SOCKETS_DIR": directory,
                "PLAYWRIGHT_MCP_EXTENSION_TOKEN": "not-a-real-token",
                "PLAYWRIGHT_MCP_EXTENSION_TOKEN_FILE": "/do/not/read.env",
            })
            self.assertNotIn("PLAYWRIGHT_MCP_EXTENSION_TOKEN", env)
            self.assertNotIn("PLAYWRIGHT_MCP_EXTENSION_TOKEN_FILE", env)

    def test_standalone_doctor_does_not_request_chrome_extension_token(self):
        with tempfile.TemporaryDirectory() as directory:
            source = {
                "PW_BROWSER_MODE": "standalone",
                "PWTEST_SOCKETS_DIR": directory,
            }
            with (
                mock.patch.object(pw, "_cli_base", return_value=["playwright-cli"]),
                mock.patch.object(pw.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "0.1.19", "")),
                mock.patch.object(pw, "_load_pillow", side_effect=pw.PwError("Pillow not installed")),
                contextlib.redirect_stdout(io.StringIO()) as out,
            ):
                pw.doctor(["--json"], "isolated", source)
            parsed = json.loads(out.getvalue())
            self.assertEqual(parsed["browserMode"], "standalone")
            self.assertEqual(parsed["extensionToken"], "not-required")
            self.assertFalse(any("extension token" in item.lower() for item in parsed["warnings"]))

    def test_doctor_says_first_whether_setup_is_done(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory) / ".local/bin"
            folder.mkdir(parents=True)
            source = {"PW_BROWSER_MODE": "standalone", "PWTEST_SOCKETS_DIR": directory, "PLAYWRIGHT_MCP_EXECUTABLE_PATH": sys.executable}

            def said() -> tuple[int, list[str], str]:
                with (
                    mock.patch.object(pw, "_cli_base", return_value=["playwright-cli"]),
                    mock.patch.object(pw.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "0.1.19", "")),
                    mock.patch.object(pw, "_load_pillow", return_value=(mock.Mock(__version__="11"), None, None, None)),
                    mock.patch.object(pw.setup.Path, "home", return_value=Path(directory)),
                    mock.patch.dict(os.environ, new_computer(Path(directory))),
                    contextlib.redirect_stdout(io.StringIO()) as out,
                    contextlib.redirect_stderr(io.StringIO()) as err,
                ):
                    code = pw.doctor([], "ready", source)
                return code, out.getvalue().splitlines(), err.getvalue()

            code, lines, problems = said()
            self.assertEqual((code, lines[0]), (0, "It works, but setup is not finished. Run `pw setup`."))
            self.assertIn("not linked", problems)
            pw.setup._install_command(folder / "pw")
            code, lines, problems = said()
            typed = "~/.local/bin/pw" if WINDOWS else folder / "pw"
            self.assertEqual((code, lines[:2], problems), (0, ["Ready. Setup is done.", f"Command: {typed}"], ""))
            source["PLAYWRIGHT_MCP_EXECUTABLE_PATH"] = "/absent/test-browser"
            code, lines, problems = said()
            self.assertEqual((code, lines[0], "Google Chrome is missing" in problems), (1, "Not ready. Run `pw setup`.", True))

    def test_doctor_missing_cli_and_browser_report_recoverable_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            source = {"PW_BROWSER_MODE": "standalone", "PWTEST_SOCKETS_DIR": directory}
            with (
                mock.patch.object(pw, "_cli_base", side_effect=pw.PwError("Playwright CLI is not installed yet.")),
                mock.patch.object(pw, "_load_pillow", side_effect=pw.PwError("Pillow not installed")),
                contextlib.redirect_stdout(io.StringIO()) as out,
            ):
                code = pw.doctor(["--json"], "recover", source)
            report = json.loads(out.getvalue())
            self.assertEqual(code, 1)
            self.assertEqual(report["status"], "error")
            self.assertIn("Playwright CLI is not installed yet.", report["errors"])
            self.assertEqual(report["extensionToken"], "not-required")

            source["PLAYWRIGHT_MCP_EXECUTABLE_PATH"] = "/absent/test-browser"
            with (
                mock.patch.object(pw, "_cli_base", return_value=["playwright-cli"]),
                mock.patch.object(pw.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "0.1.19", "")),
                mock.patch.object(pw, "_load_pillow", side_effect=pw.PwError("Pillow not installed")),
                contextlib.redirect_stdout(io.StringIO()) as out,
            ):
                code = pw.doctor(["--json"], "recover", source)
            report = json.loads(out.getvalue())
            self.assertEqual(code, 1)
            self.assertTrue(any("Google Chrome is missing" in error for error in report["errors"]))

            source["PLAYWRIGHT_MCP_EXECUTABLE_PATH"] = sys.executable
            with (
                mock.patch.object(pw, "_cli_base", return_value=["playwright-cli"]),
                mock.patch.object(pw.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "0.1.19", "")),
                mock.patch.object(pw, "_load_pillow", side_effect=pw.PwError("Pillow not installed")),
                contextlib.redirect_stdout(io.StringIO()) as out,
            ):
                code = pw.doctor(["--json"], "recover", source)
            report = json.loads(out.getvalue())
            self.assertEqual(code, 0)
            self.assertEqual(report["status"], "ready")
            self.assertIsNone(report["pillowVersion"])

    def test_invalid_browser_mode_fails_closed(self):
        with self.assertRaisesRegex(pw.PwError, "PW_BROWSER_MODE"):
            pw.prepared_environment({"PW_BROWSER_MODE": "unclear"})

    def test_custom_global_flags_are_preserved(self):
        self.assertEqual(
            pw._custom_args(["--json", "observe", "--duration", "1s"], 1),
            ["--json", "--duration", "1s"],
        )


class ConfigurationTests(unittest.TestCase):
    def test_token_file_is_data_not_shell(self):
        with tempfile.TemporaryDirectory() as directory:
            valid = Path(directory) / "valid.env"
            valid.write_text(
                "PLAYWRIGHT_MCP_EXTENSION_TOKEN=" + "a" * 43 + "\n", encoding="utf-8"
            )
            self.assertEqual(pw._read_token(valid), "a" * 43)

            invalid = Path(directory) / "invalid.env"
            invalid.write_text("touch /tmp/should-not-run\n", encoding="utf-8")
            with self.assertRaises(pw.PwError):
                pw._read_token(invalid)

    def test_output_redacts_extension_tokens(self):
        token = "a" * 43
        text = f"https://example.test/connect?token={token}&client=x"
        redacted = pw._redact(text, {"PLAYWRIGHT_MCP_EXTENSION_TOKEN": token})
        self.assertNotIn(token, redacted)
        self.assertIn("token=<redacted>", redacted)


class InteractionTests(unittest.TestCase):
    def test_only_actionability_timeouts_are_fallback_candidates(self):
        actionable = subprocess.CompletedProcess(
            [],
            1,
            "",
            "TimeoutError: waiting for element to be visible, enabled and stable",
        )
        missing = subprocess.CompletedProcess(
            [], 1, "", "TimeoutError: waiting for locator('aria-ref=e1')"
        )
        self.assertTrue(pw._actionability_timeout(actionable))
        self.assertFalse(pw._actionability_timeout(missing))

    def test_guarded_click_falls_back_after_actionability_timeout(self):
        initial = subprocess.CompletedProcess(
            [],
            1,
            "",
            "TimeoutError: waiting for element to be visible, enabled and stable",
        )
        fallback = subprocess.CompletedProcess(
            [],
            0,
            '{"status":"clicked","method":"center-point-fallback","point":{"x":10,"y":20}}',
            "",
        )
        with (
            mock.patch.object(pw, "run_upstream", return_value=initial),
            mock.patch.object(pw, "_run_generated_code", return_value=fallback) as run,
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            code = pw.guarded_click(["click", "f2e71"], "test", {})
        self.assertEqual(code, 0)
        self.assertEqual(output.getvalue(), "Click: center-point fallback (10.0, 20.0)\n")
        generated = run.call_args.args[0]
        self.assertIn("aria-ref=", generated)
        self.assertIn("elementsFromPoint", generated)
        self.assertIn("target center is not hittable", generated)
        self.assertIn("page.mouse.move", generated)
        self.assertIn("page.mouse.down", generated)
        self.assertIn("page.mouse.up", generated)
        self.assertIn("element.boundingBox()", generated)
        self.assertIn("handle.ownerFrame()", generated)
        self.assertIn("frame.frameElement()", generated)
        self.assertIn("target frame is covered", generated)

    def test_guarded_click_does_not_fallback_for_other_failures(self):
        failure = subprocess.CompletedProcess([], 1, "", "target not found")
        with (
            mock.patch.object(pw, "run_upstream", return_value=failure),
            mock.patch.object(pw, "_run_generated_code") as run,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            code = pw.guarded_click(["click", "e1"], "test", {})
        self.assertEqual(code, 1)
        run.assert_not_called()

    def test_replace_uses_keyboard_replacement_and_optional_submit(self):
        result = subprocess.CompletedProcess(
            [], 0, '{"status":"replaced","submitted":true}', ""
        )
        with (
            mock.patch.object(pw, "_run_generated_code", return_value=result) as run,
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            code = pw.replace(["f1e3", "0", "--submit"], "test", {})
        self.assertEqual(code, 0)
        self.assertEqual(output.getvalue(), "Replaced text and submitted.\n")
        generated = run.call_args.args[0]
        self.assertIn("element.clear()", generated)
        self.assertIn("target did not clear before replacement; try `pw fill`", generated)
        self.assertIn("keyboard.type", generated)
        self.assertIn("keyboard.press('Enter')", generated)
        self.assertIn("target is not text-editable", generated)
        self.assertIn("root.activeElement", generated)
        self.assertIn("target did not retain focus", generated)
        self.assertIn("aria-readonly", generated)
        self.assertLess(
            generated.index("element.clear()"),
            generated.index("keyboard.type"),
        )

    def test_generated_code_file_is_private_and_removed(self):
        observed = {}

        def inspect_file(args, _session, _env, *, capture):
            self.assertTrue(capture)
            path = Path(next(arg.split("=", 1)[1] for arg in args if arg.startswith("--filename=")))
            observed["path"] = path
            observed["mode"] = 0o600 if WINDOWS else pw.stat.S_IMODE(path.stat().st_mode)
            observed["content"] = path.read_text(encoding="utf-8")
            return subprocess.CompletedProcess([], 0, "{}", "")

        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.object(pw, "run_upstream", side_effect=inspect_file):
                pw._run_generated_code("secret", "test", {"PW_OUTPUT_DIR": directory})
            self.assertEqual(observed["mode"], 0o600)
            self.assertEqual(observed["content"], "secret")
            self.assertFalse(observed["path"].exists())


class ObservationTests(unittest.TestCase):
    def test_missing_pillow_points_to_setup_and_not_to_the_persons_python(self):
        original_import = __import__

        def deny_pillow(name, *args, **kwargs):
            if name == "PIL":
                raise ModuleNotFoundError("No module named 'PIL'")
            return original_import(name, *args, **kwargs)

        with mock.patch("builtins.__import__", side_effect=deny_pillow):
            with self.assertRaises(pw.PwError) as caught:
                pw._load_pillow()
        message = str(caught.exception)
        self.assertIn("pw setup", message)
        self.assertIn("Every other command works without it", message)
        self.assertNotIn("pip install", message)

    def _options(self, **overrides):
        values = {
            "duration": 10.0,
            "every": None,
            "fps": None,
            "max_frames": 120,
            "frames_per_sheet": 24,
            "columns": 4,
        }
        values.update(overrides)
        return argparse.Namespace(**values)

    def test_schedule_includes_zero_and_excludes_duration(self):
        interval, count = pw._observe_schedule(self._options(duration=1.0, every=0.25))
        self.assertEqual(interval, 0.25)
        self.assertEqual(count, 4)

    def test_schedule_fails_before_exceeding_cap(self):
        with self.assertRaises(pw.PwError):
            pw._observe_schedule(self._options(duration=10.0, fps=30.0, max_frames=120))

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "needs Pillow: python3 -m pip install Pillow")
    def test_frames_get_equal_area_whatever_the_shape_of_the_page(self):
        from PIL import Image

        def tile(width, height):
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "frame.png"
                Image.new("RGB", (width, height), "white").save(path)
                sheet = pw._contact_sheets([{"filename": str(path), "startedMs": 0}], Path(directory), 24, 4)[0]
                with Image.open(sheet) as image:
                    return image.width, image.height - 28

        wide, phone = tile(1280, 720), tile(1080, 2200)
        self.assertAlmostEqual(wide[0] * wide[1], pw.TILE_AREA, delta=600)
        self.assertAlmostEqual(phone[0] * phone[1], pw.TILE_AREA, delta=600)
        self.assertEqual(tile(200, 100), (200, 100))
        self.assertLessEqual(max(tile(4000, 40)), pw.TILE_SIDE)

    def test_observe_can_click_what_it_watches(self):
        options = pw._observe_parser().parse_args(["--click", "e12", "--duration", "2s"])
        self.assertEqual((options.click, options.target), ("e12", None))
        self.assertIsNone(pw._observe_parser().parse_args(["e12"]).click)

    def test_capture_code_preserves_ref_targeting(self):
        code = pw._capture_code(
            {
                "target": "e12",
                "durationMs": 1000,
                "intervalMs": 250,
                "frameCount": 4,
                "framesDir": "/tmp/x",
            }
        )
        self.assertIn("aria-ref=", code)
        self.assertIn("page.screenshot", code)
        self.assertIn("clip: bounds", code)

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "needs Pillow: python3 -m pip install Pillow")
    def test_contact_sheet_maps_every_frame(self):
        Image, _, _, _ = pw._load_pillow()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            frames = []
            for index, size in enumerate(((160, 90), (90, 160), (120, 120))):
                path = root / f"frame-{index}.png"
                Image.new("RGB", size, (index * 40, 20, 100)).save(path)
                frames.append({"filename": str(path), "startedMs": index * 500})
            sheets = pw._contact_sheets(frames, root, per_sheet=2, columns=2)
            self.assertEqual(len(sheets), 2)
            self.assertTrue(all(path.is_file() for path in sheets))
            self.assertEqual(
                [(frame["sheet"], frame["cell"]) for frame in frames],
                [(1, 1), (1, 2), (2, 1)],
            )


class ConcurrencyTests(unittest.TestCase):
    def _run_pair(self, sessions):
        with tempfile.TemporaryDirectory() as directory:
            fake = Path(directory) / "fake_cli.py"
            fake.write_text(
                "import sys, time\nif 'list' in sys.argv:\n    print('{\"browsers\": []}')\nelse:\n    time.sleep(0.3)\n",
                encoding="utf-8",
            )
            env = dict(pw.os.environ)
            env.update(home(Path(directory)))
            env["PW_PLAYWRIGHT_CLI"] = f"{pw.sys.executable} {fake}"
            started = time.monotonic()
            processes = [
                subprocess.Popen(
                    [pw.sys.executable, str(SCRIPT), f"-s={session}", "snapshot"],
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                for session in sessions
            ]
            results = [process.communicate(timeout=30) for process in processes]
            self.assertTrue(
                all(process.returncode == 0 for process in processes), results
            )
            return time.monotonic() - started

    def test_same_session_serializes_and_separate_sessions_overlap(self):
        serialized = self._run_pair(["same", "same"])
        concurrent = self._run_pair(["one", "two"])
        self.assertGreater(serialized, 0.5)
        self.assertGreater(serialized - concurrent, 0.15)


if __name__ == "__main__":
    unittest.main()
