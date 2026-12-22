"""What a brand-new user meets first: identity, browser choice, setup, pairing. No browser needed."""

import contextlib
import errno
import importlib.util
import io
import json
import os
import re
import stat
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from support import WINDOWS, Scratch, as_a_person, new_computer

SCRIPT = Path(__file__).resolve().parents[1] / "skills/browser-sense/scripts/pw.py"
SPEC = importlib.util.spec_from_file_location("pw_first_run", SCRIPT)
pw = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pw)
setup = pw.setup

TOKEN = "T" * 43


def executable(path: Path, text: str = "#!/bin/sh\nexit 0\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)
    return path


class EmptyHome(unittest.TestCase):
    """Each test gets an empty home folder and a PATH with nothing of the developer's on it."""

    def setUp(self):
        directory = Scratch()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name).resolve() / "home"
        self.home.mkdir()
        self.bin = self.home / ".local/bin"
        environment = mock.patch.dict(os.environ, new_computer(self.home), clear=True)
        environment.start()
        self.addCleanup(environment.stop)

    def run_pw(self, *args, **extra):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, extra), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = pw.main(list(args))
        return code, out.getvalue(), err.getvalue()


class IdentityTests(unittest.TestCase):
    def test_claude_code_conversations_get_their_own_session(self):
        first, _, explicit = pw.extract_session(["snapshot"], {"CLAUDE_CODE_SESSION_ID": "one"})
        again, _, _ = pw.extract_session(["snapshot"], {"CLAUDE_CODE_SESSION_ID": "one"})
        other, _, _ = pw.extract_session(["snapshot"], {"CLAUDE_CODE_SESSION_ID": "two"})
        self.assertRegex(first, r"^claude-[0-9a-f]{12}$")
        self.assertEqual(first, again)
        self.assertNotEqual(first, other)
        self.assertFalse(explicit)
        self.assertEqual(pw._owner({"CLAUDE_CODE_SESSION_ID": "one"}), "claude:one")

    def test_codex_started_from_claude_code_is_codex(self):
        env = {"CLAUDE_CODE_SESSION_ID": "outer", "CODEX_THREAD_ID": "inner"}
        self.assertEqual(pw.extract_session(["snapshot"], env)[0], "codex-inner")
        self.assertEqual(pw._owner(env), "codex:inner")

    def test_antigravity_conversations_get_their_own_session(self):
        first, _, explicit = pw.extract_session(["snapshot"], {"ANTIGRAVITY_CONVERSATION_ID": "one"})
        again, _, _ = pw.extract_session(["snapshot"], {"ANTIGRAVITY_CONVERSATION_ID": "one"})
        other, _, _ = pw.extract_session(["snapshot"], {"ANTIGRAVITY_CONVERSATION_ID": "two"})
        self.assertRegex(first, r"^agy-[0-9a-f]{12}$")
        self.assertEqual(first, again)
        self.assertNotEqual(first, other)
        self.assertFalse(explicit)

    def test_antigravity_started_from_claude_code_is_antigravity(self):
        env = {"CLAUDE_CODE_SESSION_ID": "outer", "ANTIGRAVITY_CONVERSATION_ID": "inner"}
        self.assertTrue(pw.extract_session(["snapshot"], env)[0].startswith("agy-"))
        self.assertEqual(pw._owner(env), "antigravity:inner")


class BrowserChoiceTests(EmptyHome):
    def test_a_new_user_gets_a_separate_browser(self):
        self.assertEqual(pw.browser_mode({}), "standalone")

    def test_pairing_switches_to_their_own_chrome_and_the_variable_wins(self):
        token_file = pw.chrome_token_file()
        token_file.parent.mkdir(parents=True)
        token_file.write_text(f"PLAYWRIGHT_MCP_EXTENSION_TOKEN={TOKEN}\n", encoding="utf-8")
        self.assertEqual(pw.browser_mode({}), "existing")
        self.assertEqual(pw.browser_mode({"PW_BROWSER_MODE": "standalone"}), "standalone")
        env = pw.prepared_environment({"PW_BROWSER_MODE": "standalone", "PWTEST_SOCKETS_DIR": str(self.home / "s")})
        self.assertNotIn("PLAYWRIGHT_MCP_EXTENSION_TOKEN", env)

    def test_a_profile_folder_that_is_open_elsewhere_is_named_plainly(self):
        folder = self.home / "profile"
        folder.mkdir()
        lock = folder / ("lockfile" if WINDOWS else "SingletonLock")
        lock.write_bytes(b"") if WINDOWS else lock.symlink_to(f"some-mac.local-{os.getpid()}")
        opened = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch.object(pw, "_session_is_open", return_value=False), \
                mock.patch.object(pw, "run_visible", return_value=opened) as run:
            for args in (["open", "--profile", str(folder)], ["open", f"--profile={folder}", "https://example.com"]):
                with self.assertRaisesRegex(pw.PwError, "already open"):
                    pw.managed_open(args, "one", {"PW_BROWSER_MODE": "standalone"})
            run.assert_not_called()
            lock.unlink()
            if not WINDOWS:
                dead = subprocess.Popen([sys.executable, "-c", ""])
                dead.wait()
                lock.symlink_to(f"some-mac.local-{dead.pid}")
            self.assertEqual(pw.managed_open(["open", "--profile", str(folder)], "one", {}), 0)
            run.assert_called_once()


class SandboxTests(EmptyHome):
    def test_each_agent_is_told_how_to_leave_its_sandbox(self):
        for variable, words in (
            ("CODEX_SANDBOX", "request escalated permissions"),
            ("CODEX_SANDBOX_NETWORK_DISABLED", "request escalated permissions"),
            ("SANDBOX_RUNTIME", "turn the sandbox off"),
        ):
            for command in (["setup"], ["doctor"], ["--session=x", "open", "https://example.com"]):
                with self.subTest(variable=variable, command=command), \
                        mock.patch.object(pw, "run_upstream", side_effect=AssertionError("must not start")):
                    code, _, err = self.run_pw(*command, **{variable: "1"})
                    self.assertEqual(code, 2)
                    self.assertIn("inside its sandbox", err)
                    self.assertIn(words, err)
                    self.assertNotIn("unknown_failure", err)

    def test_antigravity_is_told_only_when_macos_says_it_is_in_a_sandbox(self):
        env = {"ANTIGRAVITY_CONVERSATION_ID": "one"}
        for inside in (True, False):
            with self.subTest(inside=inside), mock.patch.object(pw.setup.system, "in_mac_sandbox", return_value=inside):
                problem = pw.setup.sandbox_problem(env)
                self.assertEqual(bool(problem), inside)
        self.assertIsNone(pw.setup.sandbox_problem({}))
        with mock.patch.object(pw.setup.system, "in_mac_sandbox", return_value=True):
            self.assertIn("BypassSandbox", pw.setup.sandbox_problem(env))

    @unittest.skipUnless(sys.platform == "darwin", "asks macOS")
    def test_macos_knows_whether_a_command_is_in_a_sandbox(self):
        ask = [sys.executable, "-c", "import pw_system; print(pw_system.in_mac_sandbox())"]
        env = {**os.environ, "PYTHONPATH": str(Path(pw.__file__).parent), "PYTHONDONTWRITEBYTECODE": "1"}
        inside = subprocess.run(["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)", *ask],
                                env=env, capture_output=True, text=True, check=True)
        self.assertEqual(inside.stdout.strip(), "True")

    def test_a_sandbox_that_does_not_say_it_is_there_is_recognized_by_what_it_blocks(self):
        folder = self.home / ".local/state/pw-adapter"
        for number in (errno.EPERM, errno.EACCES, errno.EROFS):
            problem = OSError(number, os.strerror(number), str(folder))
            for command in (["setup"], ["--session=x", "open", "https://example.com"]):
                with self.subTest(number=number, command=command), mock.patch.object(Path, "mkdir", side_effect=problem):
                    code, _, err = self.run_pw(*command)
                    self.assertEqual(code, 2)
                    self.assertIn(f"pw has no access to {folder}", err)
                    self.assertIn("outside the sandbox", err)
                    self.assertNotIn("Traceback", err)

    def test_other_problems_with_files_are_not_blamed_on_a_sandbox(self):
        inside = str(self.home / ".local/state/pw-adapter/x")
        self.assertTrue(setup.blocked_folder(PermissionError(errno.EACCES, "no", inside)))
        for problem in (PermissionError(errno.EACCES, "no", str(self.home / "Desktop/x.png")),
                        OSError(errno.ENOSPC, "disk is full", inside), PermissionError(errno.EACCES, "no")):
            with self.subTest(problem=problem):
                self.assertIsNone(setup.blocked_folder(problem))

    def test_help_works_anywhere(self):
        code, out, _ = self.run_pw("--help", CODEX_SANDBOX="seatbelt")
        self.assertEqual(code, 0)
        self.assertIn("pw setup", out)

    def test_own_commands_show_their_help_without_playwright(self):
        for command in ("observe", "replace"):
            for flag in ("--help", "-h"):
                with self.subTest(command=command, flag=flag), \
                        mock.patch.object(pw, "run_visible", side_effect=AssertionError("must not start")), \
                        mock.patch.object(pw, "run_upstream", side_effect=AssertionError("must not start")):
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                        with self.assertRaises(SystemExit) as stop:
                            pw.main([command, flag])
                    self.assertEqual(stop.exception.code, 0)
                    self.assertIn(f"pw {command}", out.getvalue())


class CommandTests(EmptyHome):
    def typed(self, name: str) -> str:
        return f"~/.local/bin/{name}" if WINDOWS else str(self.bin / name)

    def somebody_elses(self, name: str, folder: Path = None) -> Path:
        return executable((folder or self.bin) / (name + (".exe" if WINDOWS else "")), "#!/bin/sh\necho theirs\n")

    def test_a_new_home_gets_the_pw_command_once(self):
        self.assertIsNone(setup.linked_command())
        self.assertEqual(setup.ensure_command(), (self.typed("pw"), "installed"))
        self.assertTrue(setup.is_ours(self.bin / "pw"))
        self.assertEqual(setup.ensure_command()[1], "already there")
        self.assertEqual(setup.linked_command(), self.typed("pw"))
        with mock.patch.object(setup, "ADAPTER", self.home / "browser-sense/scripts/pw.py"):
            self.assertFalse(setup.is_ours(self.bin / "pw"), "it starts another copy of this skill")

    def test_the_short_name_is_used_when_the_folder_is_on_path(self):
        with mock.patch.dict(os.environ, {"PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}"}):
            self.assertEqual(setup.ensure_command()[0], "pw")

    def test_someone_elses_pw_is_never_touched(self):
        theirs = self.somebody_elses("pw")
        self.assertEqual(setup.ensure_command(), (self.typed("browser-sense"), "installed"))
        self.assertEqual(theirs.read_text(encoding="utf-8"), "#!/bin/sh\necho theirs\n")

    def test_a_pw_elsewhere_on_path_also_counts_as_taken(self):
        elsewhere = self.home / "tools"
        self.somebody_elses("pw", elsewhere)
        with mock.patch.dict(os.environ, {"PATH": f"{elsewhere}{os.pathsep}{os.environ['PATH']}"}):
            self.assertEqual(setup.ensure_command()[0], self.typed("browser-sense"))
        self.assertFalse((self.bin / "pw").exists())

    def test_both_names_taken_still_leaves_a_command_to_use(self):
        self.somebody_elses("pw")
        self.somebody_elses("browser-sense")
        command, detail = setup.ensure_command()
        self.assertEqual(command, f'python "{setup.ADAPTER.as_posix()}"' if WINDOWS else f"python3 {setup.ADAPTER}")
        self.assertIn("not installed", detail)

    def test_a_newer_version_of_the_plugin_takes_the_command_over_and_another_copy_does_not(self):
        def copy(folder):
            return executable(self.home / folder / "browser-sense/scripts/pw.py")
        old, new = (copy(f".claude/plugins/cache/shop/browser-sense/{v}/skills") for v in ("1.0.0", "1.0.1"))
        for adapter, name, detail in ((old, "pw", "installed"), (new, "pw", "installed"), (new, "pw", "already there"),
                                      (copy(".agents/skills"), "browser-sense", "installed")):
            with self.subTest(adapter=adapter), mock.patch.object(setup, "ADAPTER", adapter):
                self.assertEqual(setup.ensure_command(), (self.typed(name), detail))
                self.assertTrue(setup.is_ours(self.bin / name))

    @unittest.skipUnless(WINDOWS, "a link everywhere else")
    def test_a_command_from_an_older_copy_is_replaced(self):
        with mock.patch.object(setup, "ADAPTER", self.home / "old/browser-sense/scripts/pw.py"):
            setup._install_command(self.bin / "pw")
        self.assertFalse(setup.is_ours(self.bin / "pw"))
        self.assertEqual(setup.ensure_command(), ("~/.local/bin/pw", "installed"))
        self.assertTrue(setup.is_ours(self.bin / "pw"))

    @unittest.skipIf(WINDOWS, "Windows has programs instead of links")
    def test_a_dead_link_from_an_older_copy_is_replaced_and_others_are_not(self):
        self.bin.mkdir(parents=True)
        (self.bin / "pw").symlink_to(self.home / "old/browser-sense/scripts/pw.py")
        self.assertEqual(setup.ensure_command()[1], "installed")
        self.assertEqual((self.bin / "pw").resolve(), setup.ADAPTER)
        (self.bin / "pw").unlink()
        (self.bin / "pw").symlink_to(self.home / "someone/else.py")
        self.assertEqual(setup.ensure_command()[0], str(self.bin / "browser-sense"))
        self.assertTrue((self.bin / "pw").is_symlink())


class PrerequisiteTests(EmptyHome):
    def node(self, version: str) -> dict:
        folder = self.home / "node"
        executable(folder / "node", f"#!/bin/sh\necho {version}\n")
        executable(folder / "npm")
        return {"PATH": f"{folder}:/usr/bin:/bin"}

    @unittest.skipIf(WINDOWS, "its stand-ins are shell scripts")
    def test_node_must_be_there_and_new_enough(self):
        self.assertEqual(setup.check_node(self.node("v22.3.0")), "v22.3.0")
        with self.assertRaisesRegex(setup.SetupProblem, "too old .*v18"):
            setup.check_node(self.node("v18.20.8"))
        with self.assertRaisesRegex(setup.SetupProblem, "Node.js is missing"):
            setup.check_node({"PATH": str(self.home)})

    def test_chrome_must_be_there(self):
        with self.assertRaisesRegex(setup.SetupProblem, "google.com/chrome"):
            setup.check_chrome({})
        self.assertEqual(setup.check_chrome({"PLAYWRIGHT_MCP_EXECUTABLE_PATH": sys.executable}), "found")

    def test_missing_prerequisites_are_all_reported_before_anything_is_downloaded(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
                mock.patch.object(setup, "fetch_cli", side_effect=AssertionError("must not download")):
            code = setup.setup(
                ["--json"], {}, lambda env: {"PATH": str(self.home), "PW_BROWSER_MODE": "standalone"},
                lambda env: ["playwright-cli"],
            )
        report = json.loads(out.getvalue())
        self.assertEqual((code, report["status"]), (1, "needs_you"))
        self.assertEqual([step["name"] for step in report["steps"]], ["Node.js", "Google Chrome"])
        self.assertEqual({step["status"] for step in report["steps"]}, {"problem"})
        self.assertFalse(self.bin.exists())


class ReportTests(EmptyHome):
    def test_only_a_slow_step_says_what_it_is_doing(self):
        for seconds, as_json, expected in ((0.2, False, True), (0, False, False), (0.2, True, False)):
            out = io.StringIO()
            real = setup.threading.Timer
            with self.subTest(seconds=seconds, as_json=as_json), contextlib.redirect_stdout(out), \
                    mock.patch.object(setup.threading, "Timer", side_effect=lambda _, say: real(0.05, say)):
                with setup.Report(as_json).patience("downloading"):
                    time.sleep(seconds)
            self.assertEqual("downloading..." in out.getvalue(), expected)

    def test_it_ends_with_what_to_do_next_with_the_person(self):
        def last_lines(mode):
            out = io.StringIO()
            test = mock.Mock(hands=mock.Mock(return_value="h"), ears=mock.Mock(return_value="e"),
                             eyes=mock.Mock(return_value="y"))
            with contextlib.redirect_stdout(out), mock.patch.multiple(
                    setup, check_node=mock.Mock(return_value="v22"), check_chrome=mock.Mock(return_value="found"),
                    fetch_cli=mock.Mock(return_value="0.1.19"), ensure_pillow=mock.Mock(return_value="ready"),
                    fetch_video_encoder=mock.Mock(return_value="ready"), SelfTest=mock.Mock(return_value=test)):
                self.assertEqual(setup.setup([], {}, lambda _: {"PW_BROWSER_MODE": mode}, lambda _: ["x"]), 0)
            return out.getvalue().split("Next, together with the person")[1]
        command = "~/.local/bin/pw" if WINDOWS else str(self.bin / "pw")
        fresh = last_lines("standalone")
        self.assertRegex(fresh, rf"1\. Connect their Chrome: +{command} pair --install\n")
        self.assertRegex(fresh, rf"2\. Say hello: +{command} open --headed {re.escape(setup.HELLO_URL)}\n")
        self.assertRegex(fresh, rf"3\. Finish: +{command} close\n")
        self.assertNotIn("Connect", last_lines("existing"), "their Chrome is already paired")


# What `pw open` printed on a Windows computer where Codex's sandbox stopped Chrome, shortened.
CRASH = """C:\\cli\\node_modules\\playwright-core\\lib\\tools\\cli-client\\session.js:170
    const rejectWithPid = (reject, message) => reject(new Error(message));
                                                      ^

Error: Daemon pid=5: Daemon process exited with code 1
[TargetClosedError2: Target page, context or browser has been closed
Browser logs:

<launching> chrome.exe --headless
<launched> pid=7
[pid=7][err] [1222/190000.000:ERROR:registration_protocol_win.cc:108] TransactNamedPipe: The pipe has been ended. (0x6D)
[pid=7][err] [1222/190000.001:FATAL:crashpad_client_win.cc:702] crash server failed to launch, self-terminating
Call log:
  - [pid=7][err] [1222/190000.001:FATAL:crashpad_client_win.cc:702] crash server failed to launch, self-terminating
"""


class BrowserTestTests(EmptyHome):
    """Everything can be installed while the browser still does not start. Setup, doctor and diagnose have to say so."""

    def setUp(self):
        super().setUp()
        self.really_fetch_cli = setup.fetch_cli
        ready = {"PW_BROWSER_MODE": "standalone", "PLAYWRIGHT_MCP_EXECUTABLE_PATH": sys.executable}
        for target, values in (
            (setup, dict(check_node=mock.Mock(return_value="v22"), fetch_cli=mock.Mock(return_value="0.1.19"),
                         ensure_pillow=mock.Mock(return_value="ready"), fetch_video_encoder=mock.Mock(return_value="ready"))),
            (pw, dict(prepared_environment=mock.Mock(return_value=ready), _load_pillow=mock.Mock(return_value=(mock.Mock(), 1, 1, 1)),
                      _cli_base=mock.Mock(return_value=[sys.executable]))),
        ):
            patch = mock.patch.multiple(target, **values)
            patch.start()
            self.addCleanup(patch.stop)

    def setup_with(self, code: int, stderr: str = ""):
        result = subprocess.CompletedProcess([], code, "", stderr)
        with mock.patch.object(setup.subprocess, "run", return_value=result), \
                mock.patch.object(setup.SelfTest, "ears", return_value="woke up"), \
                mock.patch.object(setup.SelfTest, "eyes", return_value="saw"), \
                contextlib.nullcontext() if code else mock.patch.object(setup.SelfTest, "hands", return_value="clicked"):
            return self.run_pw("setup")

    def test_setup_says_what_chrome_said_and_what_to_do(self):
        code, out, _ = self.setup_with(1, CRASH)
        self.assertEqual(code, 1)
        self.assertIn("Chrome said: TransactNamedPipe: The pipe has been ended. (0x6D) / crash server failed to launch", out)
        self.assertIn("outside the sandbox", out)
        self.assertIn("the person has to change its permissions", out)
        self.assertNotIn("session.js:170", out)

    def test_doctor_is_not_ready_until_the_browser_test_passes(self):
        self.assertIn("Ready", self.setup_and_doctor(0)[1])
        code, out, err = self.setup_and_doctor(1, CRASH)
        self.assertEqual(code, 1)
        self.assertTrue(out.startswith("Not ready."), out)
        self.assertIn("The browser test of `pw setup` failed on 20", err)
        self.assertIn("crash server failed to launch", err)
        report = json.loads(self.run_pw("doctor", "--json")[1])
        self.assertEqual((report["status"], report["setupDone"]), ("error", False))
        code, out, _ = self.setup_and_doctor(0)
        self.assertEqual((code, out.splitlines()[0]), (0, "Ready. Setup is done."))

    def setup_and_doctor(self, *how):
        self.setup_with(*how)
        return self.run_pw("doctor")

    def test_diagnose_names_the_browser_that_did_not_start(self):
        self.setup_with(1, CRASH)
        _, out, _ = self.run_pw("diagnose", "--failures")
        self.assertIn("failed setup", out)
        self.assertIn("open: browser_did_not_start", out)
        self.assertIn("outside the sandbox", out)
        self.assertNotIn("TransactNamedPipe", out, "the diary keeps kinds of errors, not their words")

    def test_a_browser_that_takes_playwright_down_with_it_is_recognized(self):
        """What Codex's stronger sandbox on Windows leaves of the crash."""
        _, out, _ = self.setup_with(1, "C:\\cli\\session.js:252\n      ^\n\nError: Session closed\n\nNode.js v22.24.0\n")
        self.assertIn("`pw open` failed. Error: Session closed\n", out)
        self.assertIn("outside the sandbox", out)
        self.assertIn("open: browser_did_not_start", self.run_pw("diagnose", "--failures")[1])
        self.assertEqual(pw.diagnostics.category("Error: Session closed", "click"), "unknown_failure")

    def test_a_folder_that_exists_but_is_closed_to_us_stops_setup_and_doctor(self):
        self.setup_with(0)
        lock = self.home / ".local/state/pw-adapter/global.lock"
        real = Path.open

        def closed(path, *args, **options):
            if path == lock:
                raise PermissionError(errno.EACCES, "no", str(path))
            return real(path, *args, **options)
        with mock.patch.object(Path, "open", closed):
            for command, code in (("setup", 2), ("doctor", 1)):
                with self.subTest(command=command):
                    result, out, err = self.run_pw(command)
                    self.assertEqual(result, code)
                    self.assertIn(f"pw has no access to {lock}", err)
                    self.assertNotIn("Ready", out)
                    self.assertNotIn("Hands", out)

    def test_a_playwright_that_does_not_start_is_explained_too(self):
        crash = "node:internal/modules/cjs/loader:1433\n  throw err;\n  ^\n\nError: Cannot find module 'x.js'\n    at a (b:1)\n"
        with mock.patch.object(pw.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", crash)):
            _, _, err = self.run_pw("doctor")
            with self.assertRaisesRegex(setup.SetupProblem, "Cannot find module 'x.js'$"):
                self.really_fetch_cli(lambda env: ["playwright-cli"], {})
        self.assertIn("Error: Playwright CLI does not start. Error: Cannot find module 'x.js'\n", err)
        self.assertNotIn("throw err", err)

    def test_not_permitted_means_leave_the_sandbox(self):
        crash = (
            "node:fs:1\n  throw err;\n\nError: EPERM: operation not permitted, lstat 'C:\\"
            "Users\\somebody\\AppData'\n"
        )
        with mock.patch.object(pw.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", crash)):
            self.assertIn("outside the sandbox", self.run_pw("doctor")[2])
            with self.assertRaisesRegex(setup.SetupProblem, "EPERM.*\n.*outside the sandbox"):
                self.really_fetch_cli(lambda env: ["playwright-cli"], {})
        with self.assertRaisesRegex(setup.SetupProblem, "EACCES\n.*outside the sandbox"):
            self.really_fetch_cli(mock.Mock(side_effect=RuntimeError("could not be downloaded: npm error code EACCES")), {})
        self.assertEqual(setup.with_advice("npm error code ECONNREFUSED"), "npm error code ECONNREFUSED")

    def test_the_reason_is_found_in_other_errors_too(self):
        for output, reason in (
            ("/a/b/session.js:170\n  code\n   ^\n\nError: Daemon process exited with code 1\n", "Error: Daemon process exited with code 1"),
            ("Error: Google Chrome is missing.\nDiagnostic: 1\n", "Error: Google Chrome is missing."),
            ("something else\n", "something else"),
            ("", "no output"),
        ):
            with self.subTest(output=output):
                self.assertEqual(setup.why(output), reason)


class PrivatePythonTests(EmptyHome):
    def test_observe_moves_to_the_private_python_only_when_needed(self):
        python = executable(setup.private_python())
        with mock.patch.object(setup.os, "execve") as execve, mock.patch.object(setup.system, "WINDOWS", False), \
                mock.patch.object(setup, "private_python", return_value=python):
            with mock.patch.object(setup, "has_pillow", return_value=True):
                setup.use_private_python(["observe"])
            with mock.patch.object(setup, "has_pillow", return_value=False), \
                    mock.patch.dict(os.environ, {"PW_PRIVATE_PYTHON": "1"}):
                setup.use_private_python(["observe"])
            execve.assert_not_called()
            with mock.patch.object(setup, "has_pillow", return_value=False):
                setup.use_private_python(["observe", "--fps", "2"])
        path, argv, env = execve.call_args.args
        self.assertEqual(path, str(python))
        self.assertEqual(argv, [str(python), str(setup.ADAPTER), "observe", "--fps", "2"])
        self.assertEqual(env["PW_PRIVATE_PYTHON"], "1")

    def test_windows_waits_for_it_and_passes_the_exit_code_on(self):
        python = executable(setup.private_python())
        with mock.patch.object(setup, "has_pillow", return_value=False), mock.patch.object(setup.system, "WINDOWS", True), \
                mock.patch.object(setup, "private_python", return_value=python), \
                mock.patch.object(setup.subprocess, "run", return_value=subprocess.CompletedProcess([], 7)), \
                self.assertRaises(SystemExit) as ended:
            setup.use_private_python(["observe"])
        self.assertEqual(ended.exception.code, 7)


class PairingTests(EmptyHome):
    def pair(self, text: str):
        return subprocess.run(
            [sys.executable, str(SCRIPT), "pair", "--stdin"], input=text, text=True, capture_output=True,
            env=as_a_person(dict(os.environ)), check=False,
        )

    def test_pairing_saves_the_token_privately_and_never_prints_it(self):
        result = self.pair(TOKEN)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(TOKEN, result.stdout + result.stderr)
        token_file = pw.chrome_token_file()
        if not WINDOWS:
            self.assertEqual(stat.S_IMODE(token_file.stat().st_mode), 0o600)
        self.assertEqual(pw._read_token(token_file), TOKEN)
        code, out, _ = self.run_pw("unpair")
        self.assertEqual(code, 0)
        self.assertIn("deleted", out)
        self.assertFalse(token_file.exists())
        self.assertIn("Nothing to forget", self.run_pw("unpair")[1])

    def test_a_clipboard_that_is_busy_for_a_moment_does_not_end_the_waiting(self):
        with mock.patch.object(setup.system, "clipboard", side_effect=OSError("busy")):
            self.assertFalse(setup._token_is_copied(self.home / "chrome.env"))

    def test_anything_else_on_the_clipboard_is_refused_without_repeating_it(self):
        result = self.pair("my private shopping list")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("shopping", result.stdout + result.stderr)
        self.assertFalse(pw.chrome_token_file().exists())


class InstallExtensionTests(EmptyHome):
    """`pw pair --install`: the person clicks and copies, and the command notices it by itself."""

    def pair(self, changes, tokens, *args):
        """`changes` is how the clipboard's counter moves; `tokens` says which copies hold a token."""
        counts, copies, opened, out = iter(changes), iter(tokens), [], io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.multiple(
                setup.system, clipboard_change=mock.Mock(side_effect=lambda seen, seconds: next(counts)),
                clipboard=mock.Mock(side_effect=lambda: TOKEN if next(copies) else "something private"),
                open_in_chrome=mock.Mock(side_effect=lambda url: opened.append(url) or True)):
            code = setup.pair(["--install", *args], pw.chrome_token_file())
        self.assertRaises(StopIteration, next, copies)
        return code, out.getvalue(), opened

    def test_it_waits_through_other_copies_until_the_token_comes(self):
        code, out, opened = self.pair(["7", "8", "9"], [False, False, True])
        self.assertEqual(code, 0)
        self.assertEqual(opened, [setup.CONNECT_URL])
        self.assertEqual(pw._read_token(pw.chrome_token_file()), TOKEN)
        self.assertNotIn("something private", out)
        self.assertLess(out.index("Add to Chrome"), out.index("Copy the token"))
        self.assertIn("From now on `pw open` uses your own Chrome", out)

    def test_the_page_with_the_token_opens_once_the_extension_is_there(self):
        copied, opened = threading.Event(), []
        extension = setup.system.chrome_data() / "Profile 2/Extensions" / setup.EXTENSION

        def add_to_chrome():
            for version, page in (("0.4.0_0", "status.html"), ("0.7.0_0", "manage.html")):
                (extension / version).mkdir(parents=True)
                (extension / version / page).write_text("")
            os.utime(extension / "0.4.0_0/status.html", (1, 1))  # Chrome keeps the old version for a while

        waits = iter([lambda: None, add_to_chrome])  # nothing yet, and then the person adds it
        with mock.patch.object(setup.system, "open_in_chrome", side_effect=lambda url: opened.append(url) or True), \
                mock.patch.object(copied, "wait", side_effect=lambda pause: next(waits)()):
            setup._show_token_page(copied)
        self.assertEqual(opened, [f"chrome-extension://{setup.EXTENSION}/manage.html"])

    def test_the_steps_stay_in_front_when_the_extension_was_there_before(self):
        (setup.system.chrome_data() / "Default/Extensions" / setup.EXTENSION / "0.7.0_0").mkdir(parents=True)
        (setup.system.chrome_data() / "Default/Extensions" / setup.EXTENSION / "0.7.0_0/manage.html").write_text("")
        copied, pauses, opened = threading.Event(), [], []
        with mock.patch.object(setup.system, "open_in_chrome", side_effect=opened.append), \
                mock.patch.object(copied, "wait", side_effect=lambda pause: pauses.append(pause) or True):
            setup._show_token_page(copied)
        self.assertEqual((pauses, opened), ([setup.READING_SECONDS], []), "nothing opens after the token was copied")

    def test_a_token_that_is_already_copied_is_enough(self):
        code, out, opened = self.pair(["7"], [True])
        self.assertEqual((code, opened), (0, []))
        self.assertNotIn("Add to Chrome", out)

    def test_no_copy_in_time_is_an_answer_and_can_be_continued(self):
        code, out, _ = self.pair(["7", "7"], [False], "--timeout", "1s")
        self.assertEqual(code, 124)
        self.assertIn("again", out)
        self.assertNotIn("uses your own Chrome", out)
        with mock.patch.object(pw, "_main", return_value=124), contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(pw.main(["pair", "--install"]), 124)
        self.assertEqual(err.getvalue(), "", "a wait that runs out is not a failure to diagnose")


class VideoTests(EmptyHome):
    def stop(self, stdout: str):
        result = subprocess.CompletedProcess([], 0, stdout, "")
        out = io.StringIO()
        with mock.patch.object(pw, "run_upstream", return_value=result), contextlib.redirect_stdout(out):
            code = pw.stop_video(["video-stop"], "one", {})
        return code, out.getvalue()

    def test_stop_prints_the_real_path(self):
        video = self.home / "demo.webm"
        video.write_bytes(b"video")
        self.assertEqual(self.stop(f"### Result\n- [Video]({video})\n"), (0, f"Video: {video}\n"))

    def test_stop_preserves_parentheses_and_separates_recordings(self):
        folder = self.home / "Program Files (x86)"
        folder.mkdir()
        videos = [folder / "Demo (1).webm", self.home / "Take (edit (2)).webm", self.home / "only one (.webm"]
        for video in videos:
            video.write_bytes(b"video")
        output = "### Result\n" + "".join(f"- [Video]({video})\n" for video in videos)
        self.assertEqual(self.stop(output), (0, "".join(f"Video: {video}\n" for video in videos)))

    def test_a_link_to_a_file_that_was_never_written_is_an_error(self):
        with self.assertRaisesRegex(pw.PwError, "Nothing was recorded.*pw setup"):
            self.stop(f"- [Video]({self.home / 'absent.webm'})\n")

    def test_other_commands_are_left_alone(self):
        self.assertIsNone(pw.stop_video(["video-start"], "one", {}))


if __name__ == "__main__":
    unittest.main()
