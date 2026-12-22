# Commands

`pw` is a thin layer over [Playwright CLI](https://github.com/microsoft/playwright-cli) from Microsoft. It picks the browser, gives each conversation its own session, keeps files private and adds the commands in the first table. Everything else goes to Playwright CLI unchanged: `pw upstream --help` lists it all, `pw upstream --help <command>` explains one.

## Added by this skill

| Command | What it does |
|---|---|
| `pw setup [--json]` | Installs what is missing, then tests everything. Safe to repeat. |
| `pw doctor [--json]` | Checks the installation without changing anything. Says whether setup is done, how to call `pw` here, and which browser is in use. |
| `pw replace <target> <text> [--submit]` | Clears a field, types, and checks the field really holds the text. `--submit` presses Enter. Better than `fill` for fields that format what you type. |
| `pw screenshot [target] [--full-page] [--output path]` | Saves a screenshot and prints its path. See [seeing.md](seeing.md). |
| `pw observe [target]` | Timed frames on one contact sheet. See [seeing.md](seeing.md). |
| `pw video start [file.webm]`, `pw video stop` | Records the page. See [seeing.md](seeing.md). |
| `pw listen start`, `next`, `list`, `stop` | Wakes you when the page changes. See [listening.md](listening.md). |
| `pw notes`, `pw say "<text>"` | Reads what the person wrote to you in the page, and answers there. See [Notes from the person](#notes-from-the-person). |
| `pw pair --install`, `pw unpair` | Connects or forgets the person's own Chrome. See [logins.md](logins.md). |
| `pw diagnose [--failures] [--limit 10] [--json]` | Your recent commands: how long each took and why it failed. |

## Used most from Playwright CLI

```bash
pw open <url> [--headed] [--mobile | --device "iPhone 15"]
pw goto <url>            pw go-back               pw reload
pw snapshot [target]     pw find "text"
pw click e12             pw hover e12             pw check e12
pw fill e7 "text"        pw press Enter           pw select e9 "Option"
pw upload /abs/file.pdf  pw drag e3 e8            pw resize 390 844
pw tab new <url>         pw tab list              pw tab close 1
pw console warning       pw requests              pw request 4
pw trace start           pw trace stop
pw eval "() => document.title"
pw eval "element => element.textContent" e12
```

A target is a ref from the latest snapshot (`e12`), a CSS selector or a Playwright selector.

`open` keeps the browser you have and goes to the page. It starts a new one when you ask for something different, and says so: `--headed` and `--profile` then last until `pw close`, `--mobile` and `--device` until the next `pw open` without them.

`eval` takes one expression or one function. For several statements, write a function: `pw eval "() => { const rows = document.querySelectorAll('tr'); return rows.length }"`.

`click` first tries the normal way. If the page never settles enough for that, it clicks the middle of the element, but only when the element is unique, enabled, visible and on top.

The person can look at another tab, or put another window on top, while you work. Chrome puts such a page to sleep, so `pw` wakes it for each click and key and lets it sleep again 1.5 seconds later. Your tab stays where it is. Meanwhile the page counts as visible, so a chat that is open in it may mark messages as read. Commands that only look, such as `snapshot` and `eval`, do not wake it: what the page only does while somebody watches, such as an animation, stands still.

## Sessions

- One conversation has one browser session, and `pw` runs its commands one at a time.
- Claude Code, Codex and Antigravity tell `pw` which conversation is calling. Elsewhere, add the same `--session=<name>` to every command.
- Another conversation cannot use your session, and you cannot use theirs. If `pw` says a session belongs to someone else, pick your own name. Do not work around it. `pw close` frees the name.
- Use tabs in your session for separate pages. Use a second `--session=<name>` when two things must happen at the same time.

`close-all`, `kill-all`, `tray` and `attach` are switched off because they reach into other sessions. `tab select` is switched off because it pulls Chrome in front of whatever the person is doing; work in another tab through `page.context().pages()` in `pw run-code`.

## Notes from the person

In a window the person can see, every page has a gold light around it and a small button in the bottom right corner. The button opens a chat where they write to you and see your answers. The light goes out when you run `pw close`.

```json
{"status": "note", "notes": [{"text": "Not that one, take the window seat", "at": "2026-12-22T08:01:57Z", "tab": 1}]}
```

- `pw notes` prints all new notes at once and marks them as read, which the person sees as two ticks. Without any it prints `"status": "none"`, and under `earlier` the last few you have already been given, in case you missed what a wait in the background printed. `tab` is only there when several tabs are open, and says where they wrote it.
- **The person goes first.** A command that acts on the page (a click, typing, another address, `run-code`) does not start while a note is unread. If it is already running when they start to write, it stops before its next click or key. Both end with exit code 4, and the message says whether the command was not done or stopped halfway. While they are still writing, the command waits for them, at most a minute. Commands that only look, such as `snapshot`, still run and remind you of the note.
- `pw listen next` returns as soon as they write, with the same JSON and exit code 0. It also works without any listener, when you only wait for the person.
- `pw say` shows up to 400 characters of plain text in the page. If it ends with exit code 1, nobody can see the page: say it where you two usually talk.
- Screenshots, contact sheets, videos and snapshots never show the light or the chat.
- `PW_GUIDE=0` in front of `pw open` leaves both out until the browser closes.

## Settings

Set these as environment variables when the default does not fit.

| Variable | Effect |
|---|---|
| `PW_BROWSER_MODE=standalone` or `existing` | Forces the separate browser or the person's own Chrome. |
| `PW_ACTION_VISUALS=0` | Hides the cursor. |
| `PW_GUIDE=0` or `1` | Leaves out the light and the chat, or shows them in a browser without a window too. Set it on `pw open`. |
| `PW_OUTPUT_DIR` | Folder for screenshots, contact sheets and page snapshots. |
| `PW_ATTACH_TIMEOUT` | Seconds to wait for the person's own Chrome to connect. Default 60. |
| `PW_PLAYWRIGHT_CLI` | Another Playwright CLI command. This skill is tested with `@playwright/cli@0.1.19`. |

## In PowerShell

Put code and texts in single quotes, and write a single quote inside them twice. Use no double quotes inside: older versions of PowerShell lose them on the way. For longer code, use `pw run-code --filename=<file.js>`.

## When something fails

1. Read the message. Most of them say what to do.
2. Take a new `pw snapshot`: the page may have moved on, and old refs go stale.
3. Run `pw diagnose --failures`. It keeps the last 200 commands of this conversation on this computer: times, exit codes and kinds of error. It never stores addresses, page text, what you typed, or credentials.
4. Run `pw doctor`. If it does not say "Ready", run `pw setup`.

Known: opening an `.svg` file by itself makes Playwright CLI 0.1.19 time out after 30 seconds. Open a page that shows it instead.
