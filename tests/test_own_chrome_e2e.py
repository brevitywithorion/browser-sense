"""Opt-in: `pw` in the person's own Chrome, through a stand-in for Microsoft's Playwright Extension.

Run with `python3 scripts/e2e.py own_chrome`. The "own Chrome" is a headless one with a temporary
profile, and `own_chrome.cjs` lends it to Playwright the way the extension does. The real
extension, and the click that installs it, are not part of this.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import unittest
import urllib.request
from pathlib import Path

import support
from test_listen_e2e import E2E, LiveSession, last_json

HERE = Path(__file__).resolve().parent
CHROME = os.environ.get("PLAYWRIGHT_MCP_EXECUTABLE_PATH") or support.system.chrome(dict(os.environ))
PERSON = (HERE / "person.js").read_text(encoding="utf-8")


@unittest.skipUnless(E2E, "Opt-in browser E2E (BROWSER_SENSE_E2E=1)")
class OwnChromeE2E(unittest.TestCase):
    def setUp(self):
        self.live = LiveSession("bs-own-")
        self.addCleanup(self.live.close)
        profile = self.live.cwd / "profile"
        self.chrome = subprocess.Popen(
            [CHROME, "--headless=new", "--remote-debugging-port=0", f"--user-data-dir={profile}",
             "--no-first-run", "--no-default-browser-check", "--password-store=basic", "--use-mock-keychain", "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.stop_chrome)
        port = profile / "DevToolsActivePort"
        # A busy test machine that starts several browsers at once can need more than ten seconds for one.
        end = time.monotonic() + 60
        while not (port.is_file() and port.read_text().strip()):
            self.assertIsNone(self.chrome.poll(), "Chrome stopped while it was starting")
            self.assertLess(time.monotonic(), end, "Chrome did not start within a minute")
            time.sleep(0.1)
        self.port = port.read_text().split()[0]
        opener = self.live.cwd / ("opener.exe" if support.WINDOWS else "chrome")
        lend = ["node", str(HERE / "own_chrome.cjs"), "extension", self.port]
        if support.WINDOWS:
            opener.write_bytes(support.pw.setup.windows_program(f"import subprocess, sys\nsubprocess.run([*{lend}, sys.argv[1]])\n"))
        else:
            opener.write_text(f"#!{sys.executable}\nimport os, sys\nos.execvp('node', [*{lend}, sys.argv[1]])\n", encoding="utf-8")
            opener.chmod(0o755)
        self.live.env.update(PW_BROWSER_MODE="existing", PLAYWRIGHT_MCP_EXECUTABLE_PATH=str(opener),
                             PLAYWRIGHT_MCP_EXTENSION_TOKEN="t" * 43, PW_ACTION_VISUALS="1")

    def stop_chrome(self):
        self.chrome.terminate()
        self.chrome.wait(timeout=20)

    def ok(self, *args: str) -> str:
        result = self.live.run(*args)
        self.assertEqual(result.returncode, 0, f"{args[:2]}: {result.stdout[-300:]} {result.stderr[-800:]}")
        return result.stdout

    def person(self, steps: str):
        script = self.live.cwd / f"person-{time.time_ns()}.js"
        script.write_text(f"async page => {{\n{PERSON}\n{steps}\n}}", encoding="utf-8")
        result = subprocess.run(["node", str(HERE / "own_chrome.cjs"), "person", self.port, str(script)],
                                encoding="utf-8", capture_output=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stderr[-800:])
        return json.loads(result.stdout) if result.stdout.strip() else None

    def page(self) -> dict:
        """What the page itself has got: clicks, the name field, and the letters it has seen."""
        result = self.live.run("--raw", "eval", "() => ({clicks: window.clicks || 0, name: document.getElementById('name')?.value,"
                               " keys: (window.seen || []).filter(([type, target, key]) => type === 'keydown' && target !== 'X-PW-GUIDE')"
                               ".map(([, , key]) => key).join('')})")
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def while_the_agent(self, steps: str, *command: str) -> subprocess.CompletedProcess[str]:
        """Run one of the agent's commands, and let the person do something in the middle of it."""
        running = self.live.spawn(*command)
        self.person(steps)
        output, error = running.communicate(timeout=60)
        return subprocess.CompletedProcess(command, running.returncode, output, error)

    def test_the_person_and_the_agent_share_a_tab(self):
        self.ok("open", self.live.base + "/guide.html")
        self.live.opened = True
        self.assertIn("Pay now", self.ok("snapshot"))
        time.sleep(0.6)
        self.assertIn("intro", self.person("return look()")["is"], "the box did not introduce itself")

        self.person("await openBox(); await write('Do not pay yet'); await press('Enter')")
        refused = self.live.run("click", "#pay")
        self.assertEqual(refused.returncode, 4, refused.stderr)
        self.assertEqual(json.loads(self.ok("notes"))["notes"][0]["text"], "Do not pay yet")
        self.ok("say", "All right, I wait.")

        waiting = self.live.spawn("listen", "next", "--timeout", "40s")
        time.sleep(1.5)
        now = self.person("return look()")
        self.assertEqual((now["says"], now["talk"][-1]), ("Listening", ["agent", "All right, I wait."]))
        self.person("await openBox(); await write('Now'); await press('Enter')")
        output, error = waiting.communicate(timeout=20)
        self.assertEqual((waiting.returncode, last_json(output)["notes"][0]["text"]), (0, "Now"), error)
        self.ok("click", "#pay")
        self.assertIn('"paid"', self.ok("eval", "() => document.getElementById('paid').textContent"))

        # Their tab stays when the agent is done. The light does not.
        self.ok("close")
        self.live.opened = False
        after = self.person("return {box: await look(), title: await page.evaluate(() => document.title)}")
        self.assertEqual(after, {"box": None, "title": "Guide fixture"})

    def the_person_opens_another_tab(self):
        with urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{self.port}/json/new?about:blank", method="PUT")):
            pass

    def value(self, expression: str):
        return json.loads(self.ok("--raw", "eval", f"() => {expression}"))

    def quick(self, *args: str) -> str:
        """A command that hangs is stopped here, so that the test says which one it was."""
        started = time.monotonic()
        try:
            result = self.live.run(*args, timeout=30)
        except subprocess.TimeoutExpired:
            self.fail(f"{args[:2]} was still waiting after 30 seconds")
        self.assertEqual(result.returncode, 0, f"{args[:2]}: {result.stdout[-300:]} {result.stderr[-800:]}")
        self.assertLess(time.monotonic() - started, 10, f"{args[:2]} took too long")
        return result.stdout

    def test_the_agent_works_in_a_tab_that_nobody_looks_at(self):
        """The person is in another tab. There Chrome draws no pictures of the agent's page, holds
        mouse moves back, and lets a page that calculates a lot wait minutes for its own timers."""
        self.ok("open", self.live.base + "/busy.html")
        self.live.opened = True
        self.the_person_opens_another_tab()
        self.assertEqual(self.value("document.visibilityState"), "hidden")
        self.ok("eval", "() => { getBusy(); }")
        time.sleep(12)  # Chrome starts to save on a hidden page's timers after ten seconds

        self.assertNotIn("fallback", self.quick("click", "#post"))
        self.assertEqual(self.value("posts.textContent"), "1")
        self.quick("replace", "#name", "Maya")
        self.assertEqual(self.value("document.getElementById('name').value"), "Maya")
        self.quick("hover", "#menu")
        script = self.live.cwd / "look.js"
        script.write_text("async page => page.title()", encoding="utf-8")
        self.assertIn("Busy fixture", self.quick("run-code", f"--filename={script}"))

        # The page only counts as looked at while the agent acts. Otherwise a chat would keep its
        # notifications to itself for as long as the agent listens. And it is still behind their tab.
        time.sleep(2)
        self.assertEqual(self.value("[document.visibilityState, seen.at(-1), seen.includes('visible')]"), ["hidden", "hidden", True])

    def test_a_tab_that_the_person_looks_at_is_left_alone(self):
        self.ok("open", self.live.base + "/busy.html")
        self.live.opened = True
        self.quick("click", "#post")
        time.sleep(2)
        self.assertEqual(self.value("[document.visibilityState, posts.textContent, seen]"), ["visible", "1", []])

    def test_nothing_keeps_running_when_the_person_quits_chrome(self):
        self.ok("open", self.live.base + "/guide.html")
        self.assertIsNotNone(self.person("await wait(300); return look()"))
        mail = self.live.home / ".local/state/pw-adapter/notes" / self.live.session
        background = json.loads((mail / "browser.json").read_text())["pid"]
        waiting = self.live.spawn("listen", "next", "--timeout", "40s")
        time.sleep(1)
        self.assertTrue(support.system.running(background))
        self.stop_chrome()
        output, error = waiting.communicate(timeout=20)
        self.assertEqual((waiting.returncode, last_json(output)["reason"]), (3, "closed"), error)
        for _ in range(50):
            if not support.system.running(background):
                break
            time.sleep(0.2)
        self.assertFalse(support.system.running(background))

    def test_writing_stops_a_script_that_is_already_running(self):
        self.ok("open", self.live.base + "/guide.html")
        self.live.opened = True
        self.ok("eval", "() => { document.getElementById('name').addEventListener('click', () => { window.clicks = (window.clicks || 0) + 1; }); return 1; }")
        script = self.live.cwd / "script.js"
        script.write_text("async page => { for (let i = 0; i < 60; i++) { await page.click('#name');"
                          " await page.keyboard.press('x'); await page.waitForTimeout(50); } }", encoding="utf-8")
        done = self.while_the_agent(
            "for (let i = 0; i < 80 && !await page.evaluate(() => window.clicks > 2); i++) await wait(50);"
            "await openBox(); await write('Stop, take the back row', 40); await press('Enter')",
            "run-code", f"--filename={script}")
        self.assertEqual(done.returncode, 4, done.stdout + done.stderr)
        self.assertIn("Stopped halfway: `run-code`. The person wrote to you in the page. Read it: `pw notes`.", done.stderr)
        self.assertNotIn("Diagnostic", done.stderr)
        self.assertEqual(json.loads(self.ok("notes"))["notes"][0]["text"], "Stop, take the back row")
        page = self.page()
        self.assertTrue(2 < page["clicks"] < 60, page)
        self.assertEqual(set(page["name"] + page["keys"]), {"x"}, "a letter of the person went into the page")
        self.ok("click", "#pay")

    def test_the_agents_text_and_the_persons_text_do_not_mix(self):
        self.ok("open", self.live.base + "/guide.html")
        self.live.opened = True
        self.person("await openBox(); await press('Escape')")
        told = "Not those. The back row please"
        for delay in (0, 250, 450, 650, 850):
            with self.subTest(delay=delay):
                done = self.while_the_agent(f"await wait({delay}); await openBox(); await write('{told}', 30); await press('Enter')",
                                            "replace", "#name", "Maya")
                self.assertIn(done.returncode, (0, 4), done.stdout + done.stderr)
                self.assertEqual(json.loads(self.ok("notes"))["notes"][0]["text"], told)
                self.assertIn(self.page()["name"], ("", "Maya"))

    def test_the_person_writes_while_the_agent_types_a_long_text(self):
        """Both use the same keyboard, so for a second or more their letters arrive mixed.

        The person is twice as fast as the fastest typist. If they were as fast as the agent, nobody
        could say who pressed a letter that both press at the same moment."""
        self.ok("open", self.live.base + "/guide.html")
        self.live.opened = True
        self.person("await openBox(); await press('Escape')")
        text = "The quick brown fox jumps over the lazy dog. " * 40
        told = "No, a letter to my aunt in the North"
        self.live.run("eval", "() => { document.getElementById('name').value = 'old'; return 1; }")
        done = self.while_the_agent(
            "for (let i = 0; i < 400 && !await page.evaluate(() => /The quick/.test(document.getElementById('name').value)); i++) await wait(10);"
            f"await openBox(); await write('{told}', 30); await press('Enter')", "replace", "#name", text)
        self.assertIn(done.returncode, (0, 4), done.stdout + done.stderr)
        self.assertEqual(json.loads(self.ok("notes"))["notes"][0]["text"], told)
        self.assertEqual(self.page()["name"], text)

    def test_the_person_writes_the_same_letter_as_an_agent_that_types_slowly(self):
        self.ok("open", self.live.base + "/guide.html")
        self.live.opened = True
        script = self.live.cwd / "script.js"
        script.write_text("async page => { await page.focus('#name'); await page.keyboard.type('o'.repeat(40), {delay: 90}); }", encoding="utf-8")
        told = "No, no, so good"
        for chat in ("await press('Escape')", ""):  # it opens in the middle of the text, or was open before
            with self.subTest(chat):
                self.person(f"await openBox(); {chat}")
                self.ok("eval", "() => { document.getElementById('name').value = ''; return 1; }")
                done = self.while_the_agent(
                    "for (let i = 0; i < 400 && !await page.evaluate(() => document.getElementById('name').value.length > 3); i++) await wait(10);"
                    f"await openBox(); await write('{told}', 30); await press('Enter')", "run-code", f"--filename={script}")
                self.assertIn(done.returncode, (0, 4), done.stdout + done.stderr)
                self.assertEqual(json.loads(self.ok("notes"))["notes"][0]["text"], told)
                self.assertEqual(self.page()["name"], "o" * 40)

    def test_a_press_on_the_chat_never_lands_on_the_page(self):
        """The page has its Pay button right under the button of the chat."""
        self.ok("open", self.live.base + "/guide.html")
        self.live.opened = True
        script = {
            "it looks": ("interaction-slow.js", "await page.waitForTimeout(1500);", 0),
            "it clicks": ("click.js", "const at = await page.evaluate(() => [innerWidth - 57, innerHeight - 57]);"
                          " await page.mouse.click(...at, {delay: 1500});", 1),
        }
        for what, (name, steps, clicks) in script.items():
            with self.subTest(what):
                self.person("await openBox(); await press('Escape'); await wait(400)")
                self.ok("eval", "() => { window.pays = 0; document.getElementById('pay').onclick = () => { window.pays++; }; return 1; }")
                path = self.live.cwd / name
                path.write_text(f"async page => {{ {steps} }}", encoding="utf-8")
                running = self.live.spawn("run-code", f"--filename={path}")
                seen = self.person("await wait(900); await openBox(); await wait(300); return look()")
                running.communicate(timeout=60)
                self.assertIn("open", seen["is"], "the chat did not open")
                # They share one mouse, so their press can undo a click of the agent that takes this long.
                self.assertLessEqual(self.person("return page.evaluate(() => window.pays)"), clicks)

    def test_the_person_writes_on_while_a_new_page_comes(self):
        self.ok("open", self.live.base + "/guide.html")
        self.live.opened = True
        told = "One more thing, please take the window seat and not the aisle"
        # The new page comes once they are writing, however slow this machine is.
        self.person("await openBox(); await page.evaluate(() => { setTimeout(() => { location.href = '/guide.html?next'; }, 1200); });"
                    f" await write('{told}', 40); await press('Enter')")
        self.assertIn("?next", self.ok("eval", "() => location.href"))
        self.assertEqual(self.page()["keys"], "", "a letter of the person went into the new page")
        # The letter that is under way when the old page dies can be lost. The others cannot.
        written = json.loads(self.ok("notes"))["notes"][0]["text"]
        self.assertGreaterEqual(len(written), len(told) - 2)
        letters = iter(told)
        self.assertTrue(all(letter in letters for letter in written), written)


if __name__ == "__main__":
    unittest.main()
