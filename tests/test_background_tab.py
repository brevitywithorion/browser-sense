"""`pw-background-tab.cjs` with a stand-in for Playwright's page. The real thing: test_own_chrome_e2e.py."""

from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path

SCRIPT = Path(__file__).parents[1] / "skills/browser-sense/scripts/pw-background-tab.cjs"


@unittest.skipUnless(shutil.which("node"), "Node.js required")
class BackgroundTabTests(unittest.TestCase):
    HARNESS = r'''
const assert = require('node:assert/strict');
const {createWaker, instrument} = require(process.argv[1]);
const wait = ms => new Promise(done => setTimeout(done, ms));
let listener;
const browserContext = {instrumentation: {addListener: added => { assert.equal(listener, undefined, 'one listener is enough'); listener = added; }}};
const waker = createWaker(({method}) => method === 'click');
function tab(state) {
  const page = {browserContext}, told = [];
  const client = {send: async (method, params) => {
    if (method === 'Runtime.evaluate') return state === 'no answer' ? new Promise(() => {}) : {result: {value: state}};
    assert.equal(method, 'Emulation.setFocusEmulationEnabled');
    told.push(params.enabled);
  }};
  waker.install({_page: page, _client: client});
  return {told, starts: method => listener.onBeforeCall({metadata: {method}}, {attribution: {page}}),
    ends: method => listener.onAfterCall({metadata: {method}}, {attribution: {page}})};
}
(async () => {
%s
})().catch(error => { console.error(error); process.exitCode = 1; });
'''

    def node(self, code: str) -> None:
        result = subprocess.run(["node", "-e", self.HARNESS % code, str(SCRIPT)],
                                capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_hidden_page_is_awake_while_the_agent_acts_and_sleeps_again_after(self):
        self.node(r'''
const hidden = tab('hidden'), other = tab('hidden');
await hidden.starts('click');
assert.deepEqual(hidden.told, [true], 'awake before the click starts');
await hidden.ends('click');
await wait(1000);
await hidden.starts('click');
await wait(1000);
assert.deepEqual(hidden.told, [true], 'it does not blink between two clicks, or during a long one');
await hidden.ends('click');
await wait(1700);
assert.deepEqual(hidden.told, [true, false]);
assert.deepEqual(other.told, [], 'the other tabs sleep on');
''')

    def test_a_page_that_somebody_looks_at_and_a_command_that_only_looks_change_nothing(self):
        self.node(r'''
const visible = tab('visible'), hidden = tab('hidden');
await visible.starts('click');
await visible.ends('click');
await hidden.starts('evaluateExpression');
await hidden.ends('evaluateExpression');
await wait(1700);
assert.deepEqual([visible.told, hidden.told], [[], []]);
await listener.onBeforeCall({metadata: {method: 'click'}}, {attribution: {}});
''')

    def test_a_page_too_busy_to_answer_is_woken_and_holds_nobody_up(self):
        self.node(r'''
const busy = tab('no answer');
const started = Date.now();
await busy.starts('click');
assert.deepEqual(busy.told, [true]);
assert.ok(Date.now() - started < 2500);
''')

    def test_another_playwright_still_works(self):
        self.node(r'''
const events = [];
assert.equal(instrument('something else', {emit: name => events.push(name)}), 'something else');
assert.deepEqual(events, ['background_tab_unavailable']);
''')


if __name__ == "__main__":
    unittest.main()
