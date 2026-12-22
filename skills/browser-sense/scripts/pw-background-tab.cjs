// Lets the agent work in a tab while the person looks at another one.
//
// Chrome puts a tab that nobody looks at to sleep. It draws no pictures of the page, so Playwright
// waits in vain for an element to hold still. It holds every mouse move back for five seconds. And it
// slows the page's timers down, for a busy page by minutes. In browsers that Playwright starts itself,
// it tells Chrome to treat every page as looked at. In the person's own Chrome it does not.
//
// So this does, but only while the agent clicks or types. A page that counts as looked at for hours
// would mark messages as read and keep its notifications to itself. The tab never comes to the front.
const REST_MS = 1500;    // after the last click or key; menus and pages need a moment to react
const ANSWER_MS = 1000;  // a page that takes longer to say whether it is hidden is treated as if it were

const pause = ms => new Promise(done => setTimeout(done, ms).unref());

function createWaker(isInput, recorder) {
  const tabs = new WeakMap();  // Playwright's page: how to reach it, and whether it is kept awake
  const contexts = new WeakSet();

  const lookedAt = (tab, enabled) => Promise.race([
    tab.client.send('Emulation.setFocusEmulationEnabled', {enabled}).catch(() => recorder?.emit('background_tab_unavailable')),
    pause(ANSWER_MS),
  ]);
  async function wake(tab) {
    if (tab.awake) return;
    // It can take Chrome a moment to put a page back to sleep, and until then the page says it is visible.
    if (Date.now() - tab.restedAt > ANSWER_MS) {
      const state = await Promise.race([
        tab.client.send('Runtime.evaluate', {expression: 'document.visibilityState'}).then(answer => answer.result.value, () => {}),
        pause(ANSWER_MS),
      ]);
      if (state === 'visible') return;
    }
    tab.awake = true;
    await lookedAt(tab, true);
  }
  function rest(tab) {
    if (!tab.awake || tab.acting) return;
    tab.awake = false;
    tab.restedAt = Date.now();
    lookedAt(tab, false);
  }
  const listener = {
    async onBeforeCall({metadata}, {attribution: {page}}) {
      const tab = tabs.get(page);
      if (!tab || !isInput(metadata)) return;
      tab.acting++;
      clearTimeout(tab.timer);
      await wake(tab);
    },
    async onAfterCall({metadata}, {attribution: {page}}) {
      const tab = tabs.get(page);
      if (!tab || !isInput(metadata)) return;
      tab.acting--;
      clearTimeout(tab.timer);
      tab.timer = setTimeout(rest, REST_MS, tab).unref();
    },
  };

  return {
    // Playwright prepares a new page.
    install({_page: page, _client: client}) {
      tabs.set(page, {client, acting: 0, awake: false, restedAt: 0});
      const context = page.browserContext;
      if (contexts.has(context)) return;
      contexts.add(context);
      context.instrumentation.addListener(listener, context);
    },
  };
}

function instrument(source, recorder) {
  const patches = [
    ['promises2.push(this._client.send("Runtime.runIfWaitingForDebugger"));', anchor =>
      `if (this._isMainFrame() && !this._page.isStorageStatePage)
          (globalThis.__pwWaker ??= globalThis.__pwCreateWaker((metadata) => !!getMetainfo(metadata)?.input)).install(this);
        ${anchor}`],
    // After a command, Playwright gives the page half a second by the page's own clock. Look at ours too.
    ['await this.page.evaluate((ms) => new Promise((f) => setTimeout(f, ms)), time).catch(() => {\n        });',
      anchor => `await Promise.race([new Promise((f) => setTimeout(f, time + 500)), ${anchor.slice('await '.length, -1)}]);`],
  ];
  // Without this the browser still works, only not in a tab behind another one.
  if (!/^function getMetainfo\(/m.test(source) || patches.some(([anchor]) => source.split(anchor).length !== 2)) {
    recorder?.emit('background_tab_unavailable');
    return source;
  }
  globalThis.__pwCreateWaker = isInput => createWaker(isInput, recorder);
  return patches.reduce((text, [anchor, patch]) => text.replace(anchor, () => patch(anchor)), source);
}

module.exports = {createWaker, instrument};
