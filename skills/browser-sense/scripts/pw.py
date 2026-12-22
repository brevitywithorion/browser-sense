#!/usr/bin/env python3
"""Thin, session-aware adapter for Microsoft's Playwright CLI."""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pw_diagnostics as diagnostics
import pw_listen as listen
import pw_notes as notes
import pw_setup as setup
import pw_system as system

UPSTREAM_REPOSITORY = "https://github.com/microsoft/playwright-cli"
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
EXTENSION_INSTALL_URL = (
    "https://chromewebstore.google.com/detail/playwright-extension/mmlmfjhmonkocbjadbfplnigmagldckm"
)
# Upstream waits for the extension without a limit; one that never answers would hang `pw open`.
ATTACH_TIMEOUT_SECONDS = 60.0
TILE_AREA = 320 * 240  # contact-sheet cell, in pixels
TILE_SIDE = 640
SESSION_RE = re.compile(r"^[A-Za-z0-9._-]+$")
GLOBAL_COMMANDS = {
    "close-all",
    "install",
    "install-browser",
    "kill-all",
    "list",
    "tray",
}
GLOBAL_MUTATIONS = {"close-all", "install", "install-browser", "kill-all"}
ALIASES = {
    ("tab", "list"): "tab-list",
    ("tab", "--list"): "tab-list",
    ("tab", "new"): "tab-new",
    ("tab", "--new"): "tab-new",
    ("tab", "select"): "tab-select",
    ("tab", "--select"): "tab-select",
    ("tab", "close"): "tab-close",
    ("tab", "--close"): "tab-close",
    ("trace", "start"): "tracing-start",
    ("trace", "stop"): "tracing-stop",
    ("video", "start"): "video-start",
    ("video", "stop"): "video-stop",
    ("video", "chapter"): "video-chapter",
}


class PwError(RuntimeError):
    pass


def _eprint(message: str) -> None:
    print(message, file=sys.stderr)


def _owner(env: dict[str, str]) -> str | None:
    local_id = env.get("LOCAL_SYSTEM_CONVERSATION_ID", "").strip()
    if local_id:
        return "local-system:" + local_id
    codex_id = (env.get("CODEX_THREAD_ID") or env.get("CODEX_SESSION_ID") or "").strip()
    if codex_id:
        return "codex:" + codex_id
    antigravity_id = env.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
    if antigravity_id:
        return "antigravity:" + antigravity_id
    claude_id = env.get("CLAUDE_CODE_SESSION_ID", "").strip()
    return "claude:" + claude_id if claude_id else None


def _session_default(env: dict[str, str]) -> str | None:
    configured = env.get("PLAYWRIGHT_CLI_SESSION")
    if configured:
        return _validate_session(configured)
    local_id = env.get("LOCAL_SYSTEM_CONVERSATION_ID", "").strip()
    if local_id:
        return "local-system-" + hashlib.sha256(local_id.encode()).hexdigest()[:32]
    thread_id = env.get("CODEX_THREAD_ID") or env.get("CODEX_SESSION_ID")
    if thread_id:
        normalized = re.sub(r"[^A-Za-z0-9._-]", "-", thread_id)
        return _validate_session(f"codex-{normalized}")
    # Short, because Chrome shows it as the tab group's name.
    antigravity_id = env.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
    if antigravity_id:
        return "agy-" + hashlib.sha256(antigravity_id.encode()).hexdigest()[:12]
    claude_id = env.get("CLAUDE_CODE_SESSION_ID", "").strip()
    if claude_id:
        return "claude-" + hashlib.sha256(claude_id.encode()).hexdigest()[:12]
    return None


def _validate_session(value: str) -> str:
    if not value or not SESSION_RE.fullmatch(value):
        raise PwError(
            "Session names may contain only letters, digits, '.', '_' and '-'."
        )
    return value


def extract_session(
    args: list[str], env: dict[str, str], *, required: bool = True
) -> tuple[str | None, list[str], bool]:
    """Remove supported session flags and return the selected session."""
    cleaned: list[str] = []
    explicit: list[str] = []
    index = 0
    while index < len(args):
        arg = args[index]
        if arg in {"-s", "--session"}:
            if index + 1 >= len(args):
                raise PwError(f"{arg} requires a session name.")
            explicit.append(args[index + 1])
            index += 2
            continue
        if arg.startswith(("-s=", "--session=")):
            explicit.append(arg.split("=", 1)[1])
            index += 1
            continue
        cleaned.append(arg)
        index += 1
    if len(set(explicit)) > 1:
        raise PwError("Conflicting session names were provided.")
    session = _validate_session(explicit[0]) if explicit else _session_default(env)
    if required and session is None:
        raise PwError("No browser session identity. Retry with --session=<unique-name> and pass "
                      "the same name on every subsequent command for this work. Use tabs within "
                      "that session for separate pages or tests.")
    return session, cleaned, bool(explicit)


def command_index(args: list[str]) -> int | None:
    for index, arg in enumerate(args):
        if not arg.startswith("-"):
            return index
    return None


def translate_alias(args: list[str]) -> list[str]:
    result = list(args)
    index = command_index(result)
    if index is None or index + 1 >= len(result):
        return result
    replacement = ALIASES.get((result[index], result[index + 1]))
    if replacement:
        result[index : index + 2] = [replacement]
    return result


def _cli_base(env: dict[str, str], install: bool = True) -> list[str]:
    """How to start Playwright CLI: the tested version, in a folder of our own."""
    override = env.get("PW_PLAYWRIGHT_CLI")
    if override:
        command = shlex.split(override.replace("\\", "/") if system.WINDOWS else override)
        if not command:
            raise PwError("PW_PLAYWRIGHT_CLI is empty.")
        if not shutil.which(command[0]) and not Path(command[0]).is_file():
            raise PwError(f"Configured Playwright CLI was not found: {command[0]}")
        return command
    node = shutil.which("node", path=env.get("PATH"))
    if not node:
        raise PwError("Node.js is missing. Install version 20 or newer (https://nodejs.org), then run `pw setup`.")
    # Without npx, which takes longer than the command itself, and which Windows runs through a shell.
    program = setup.cli_program()
    if not program.is_file():
        if not install:
            raise PwError("Playwright CLI is not installed yet.")
        with system.locked(_lock_root() / "install.lock"):
            if not program.is_file():
                try:
                    setup.install_cli(env)
                except setup.SetupProblem as exc:
                    raise PwError(str(exc)) from exc
    return [node, str(program)]


def _read_token(path: Path) -> str:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise PwError(
            f"Cannot read Playwright extension token file: {path}: {exc}"
        ) from exc
    values: list[str] = []
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, separator, value = line.partition("=")
        if separator != "=" or key != "PLAYWRIGHT_MCP_EXTENSION_TOKEN":
            raise PwError(
                f"Unexpected content in Playwright extension token file: {path}"
            )
        values.append(value.strip().strip("'\""))
    if len(values) != 1 or not TOKEN_RE.fullmatch(values[0]):
        raise PwError(f"Invalid Playwright extension token file: {path}")
    return values[0]


def chrome_token_file() -> Path:
    return Path.home() / ".config/playwright-extension/chrome.env"


def browser_mode(env: dict[str, str]) -> str:
    """The person's own Chrome is used only once they paired it; until then, a separate one."""
    configured = env.get("PW_BROWSER_MODE")
    if configured:
        if configured not in {"existing", "standalone"}:
            raise PwError("PW_BROWSER_MODE must be 'standalone' or 'existing'.")
        return configured
    paired = (
        env.get("PLAYWRIGHT_MCP_EXTENSION_TOKEN")
        or env.get("PLAYWRIGHT_MCP_EXTENSION_TOKEN_FILE")
        or chrome_token_file().is_file()
    )
    return "existing" if paired else "standalone"


def prepared_environment(source: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(source or os.environ)
    mode = env["PW_BROWSER_MODE"] = browser_mode(env)
    if mode == "standalone":
        # Own-browser mode must never depend on or pass personal Chrome pairing.
        env.pop("PLAYWRIGHT_MCP_EXTENSION_TOKEN", None)
        env.pop("PLAYWRIGHT_MCP_EXTENSION_TOKEN_FILE", None)
    if not system.WINDOWS:  # which has pipes with a name instead
        # The name of a socket must stay short, and the usual temporary folder of a Mac is not.
        env.setdefault("PWTEST_SOCKETS_DIR", f"/tmp/playwright-cli-{os.getuid()}")
        sockets = Path(env["PWTEST_SOCKETS_DIR"])
        sockets.mkdir(mode=0o700, parents=True, exist_ok=True)
        if sockets.stat().st_uid != os.getuid():
            raise PwError(f"{sockets} belongs to somebody else on this computer. "
                          "Set PWTEST_SOCKETS_DIR to a folder of your own.")

    direct_token = env.get("PLAYWRIGHT_MCP_EXTENSION_TOKEN")
    if direct_token and not TOKEN_RE.fullmatch(direct_token):
        raise PwError("PLAYWRIGHT_MCP_EXTENSION_TOKEN is invalid.")
    if not direct_token and mode != "standalone":
        token_file_value = env.get("PLAYWRIGHT_MCP_EXTENSION_TOKEN_FILE")
        if not token_file_value:
            default_file = chrome_token_file()
            if default_file.is_file():
                token_file_value = str(default_file)
                env["PLAYWRIGHT_MCP_EXTENSION_TOKEN_FILE"] = token_file_value
        if token_file_value:
            env["PLAYWRIGHT_MCP_EXTENSION_TOKEN"] = _read_token(
                Path(token_file_value).expanduser()
            )

    if not env.get("PLAYWRIGHT_MCP_EXECUTABLE_PATH"):
        chrome = system.chrome(env)
        if chrome:
            env["PLAYWRIGHT_MCP_EXECUTABLE_PATH"] = chrome
    env.setdefault("NO_UPDATE_NOTIFIER", "1")
    return env


def _lock_root() -> Path:
    root = Path.home() / ".local/state/pw-adapter"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


@contextlib.contextmanager
def command_lock(session: str, command: str, env: dict[str, str]):
    root = _lock_root()
    with system.locked(root / "global.lock", shared=command not in GLOBAL_MUTATIONS):
        if command in GLOBAL_COMMANDS:
            yield
            return
        started = time.monotonic()
        with system.locked(root / f"{session}.lock"):
            diagnostics.step("session_lock", time.monotonic() - started)
            _claim_session(root, session, env)
            yield


def _claim_session(root: Path, session: str, env: dict[str, str]) -> None:
    """Called under the session lock; ownership survives separate CLI invocations."""
    owner = _owner(env)
    fingerprint = hashlib.sha256(owner.encode()).hexdigest() if owner else None
    owner_file = root / f"{session}.owner.json"
    if owner_file.exists():
        try:
            record = json.loads(owner_file.read_text())
            if record.get("version") != 1 or "owner" not in record:
                raise ValueError("invalid ownership record")
        except (ValueError, AttributeError) as exc:
            raise PwError(f"Session {session!r} has invalid ownership data; refusing access.") from exc
        if record["owner"] != fingerprint:
            raise PwError(f"Session {session!r} belongs to another conversation or explicit-only caller. "
                          "Use your own session; selecting its name does not transfer ownership.")
        return
    if _session_is_open(session, env):
        raise PwError(f"Session {session!r} is already running without ownership data. "
                      "Ownership must be verified before reuse; report this conflict instead of "
                      "creating a replacement session.")
    system.write_private(owner_file, json.dumps({"version": 1, "owner": fingerprint}))


def _command(args: list[str]) -> str:
    index = command_index(args)
    return args[index] if index is not None else ""


def _with_session(args: list[str], session: str) -> list[str]:
    command = _command(args)
    if not command or command in GLOBAL_COMMANDS or session is None:
        return list(args)
    return [f"--session={session}", *args]


def run_upstream(
    args: list[str],
    session: str,
    env: dict[str, str],
    *,
    capture: bool = False,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    command = [*_cli_base(env), *_with_session(args, session)]
    if _command(args) == "list" and "--all" not in args:
        # Upstream also watches a folder with every browser of every program, and on Linux it sometimes
        # waits there forever. Only `--all` prints those browsers, so show it an empty folder.
        env = {**env, "PWTEST_SERVER_REGISTRY": str(_lock_root() / "no-servers")}
    if session is not None:
        env = dict(env)
        env["PW_SESSION_LABEL"] = session
        env["PW_BROWSER_COMPATIBILITY"] = "1"
        env.setdefault("PW_ACTION_VISUALS", "1")
        env["PW_NOTES_DIR"] = str(_mail(session).folder)
        if not env.get("PLAYWRIGHT_MCP_OUTPUT_DIR"):
            # Upstream otherwise writes snapshots and console logs, page text included,
            # to .playwright-cli/ in whatever folder the agent runs from.
            try:
                env["PLAYWRIGHT_MCP_OUTPUT_DIR"] = str(_cli_output_dir(session, env))
            except OSError:
                _eprint("Private output folder unavailable; Playwright CLI keeps its default output folder.")
        call = diagnostics.ACTIVE.get()
        if call:
            env["PW_LIFECYCLE_DIR"] = str(diagnostics.lifecycle_directory(call.directory, session))
            env["PW_DIAGNOSTIC_CALL_ID"] = call.record['id']
        preload = Path(__file__).resolve().with_name("session-label.cjs")
        label_option = "--require=" + json.dumps(str(preload))
        env["NODE_OPTIONS"] = " ".join(filter(None, [env.get("NODE_OPTIONS"), label_option]))
    started = time.monotonic()
    try:
        if timeout is None:
            result = subprocess.run(
                command, env=env, **system.TEXT, capture_output=capture, check=False
            )
        else:
            result = _run_bounded(command, env, capture, timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        diagnostics.step(_command(args), time.monotonic() - started, error=exc)
        raise
    diagnostics.step(_command(args), time.monotonic() - started, result=result)
    return result


def _run_bounded(
    command: list[str], env: dict[str, str], capture: bool, timeout: float
) -> subprocess.CompletedProcess[str]:
    """subprocess.run with a timeout that also stops everything the command started.

    subprocess.run would SIGKILL only Playwright CLI and leave the background process
    it is starting (for example, one waiting for the Chrome extension) running.
    The command stays in pw's process group, so an agent harness that stops pw's
    group still reaches it.
    """
    pipe = subprocess.PIPE if capture else None
    process = subprocess.Popen(command, env=env, **system.TEXT, stdout=pipe, stderr=pipe)
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except BaseException:
        _stop_process_tree(process)
        raise
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def _stop_process_tree(process: subprocess.Popen[str]) -> None:
    """SIGTERM the command and its descendants (Playwright CLI forwards it), then SIGKILL."""
    others = system.descendants(process.pid)
    for sig in (signal.SIGTERM, getattr(signal, "SIGKILL", signal.SIGTERM)):  # on Windows both simply end it
        for pid in [process.pid, *others]:
            with contextlib.suppress(OSError):
                os.kill(pid, sig)
        try:
            process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            continue
        deadline = time.monotonic() + 5
        while others and time.monotonic() < deadline:
            others = [pid for pid in others if system.running(pid)]
            if others:
                time.sleep(0.1)
        if not others:
            return


def _attach_timeout(env: dict[str, str]) -> float:
    try:
        value = float(env.get("PW_ATTACH_TIMEOUT", ATTACH_TIMEOUT_SECONDS))
    except ValueError:
        return ATTACH_TIMEOUT_SECONDS
    return value if math.isfinite(value) and value > 0 else ATTACH_TIMEOUT_SECONDS


def _attach_failure_message(timed_out: bool, seconds: float) -> str:
    first = (
        f"Chrome did not connect within {seconds:g}s: the Playwright Extension never answered."
        if timed_out
        else "Chrome attachment failed."
    )
    return (
        f"{first} Check that \"Playwright Extension\" is installed ({EXTENSION_INSTALL_URL}) "
        "in the Chrome profile you used last; Chrome opens the connection page there. "
        "If Chrome shows a connection request, approve it, or save the extension's token "
        "once with `pw pair` so later connections need no approval. "
        "Then run `pw open` again."
    )


def _redact(text: str, env: dict[str, str]) -> str:
    token = env.get("PLAYWRIGHT_MCP_EXTENSION_TOKEN")
    if token:
        text = text.replace(token, "<redacted>")
    return re.sub(r"(?i)([?&]token=)[^&\s]+", r"\1<redacted>", text)


def run_visible(
    args: list[str], session: str, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    result = run_upstream(args, session, env, capture=True)
    if result.stdout:
        sys.stdout.write(_redact(result.stdout, env))
    if result.stderr:
        sys.stderr.write(_redact(result.stderr, env))
    return result


def _emit_result(
    result: subprocess.CompletedProcess[str], env: dict[str, str]
) -> None:
    if result.stdout:
        sys.stdout.write(_redact(result.stdout, env))
    if result.stderr:
        sys.stderr.write(_redact(result.stderr, env))


def _run_generated_code(
    code: str, session: str, env: dict[str, str], *, name: str = "interaction", timeout: float | None = None
) -> subprocess.CompletedProcess[str]:
    path = _unique_path(_output_root(session, env), name, ".js")
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as script:
            script.write(code)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    try:
        return run_upstream(
            ["--raw", "run-code", f"--filename={path}"],
            session,
            env,
            capture=True,
            **({"timeout": timeout} if timeout is not None else {}),
        )
    finally:
        path.unlink(missing_ok=True)


def _actionability_timeout(result: subprocess.CompletedProcess[str]) -> bool:
    output = f"{result.stdout}\n{result.stderr}"
    return (
        "TimeoutError" in output
        and "waiting for element to be visible, enabled and stable" in output
    )


def _interaction_target_js() -> str:
    # X-PW-GUIDE is the chat with the person. It lets the agent's clicks through, so it covers nothing.
    return r"""
  const selector = /^(?:f\d+)?e\d+$/.test(config.target)
    ? `aria-ref=${config.target}`
    : config.target;
  const locator = page.locator(selector);
  const count = await locator.count();
  if (count !== 1) {
    throw new Error(count === 0 ? 'target detached or not found' : `target is ambiguous (${count} matches)`);
  }
  const element = locator.first();
  await element.evaluate(node => node.scrollIntoView({ block: 'center', inline: 'center' }));
  await element.evaluate(node => {
    if (!(node instanceof Element) || !node.isConnected) throw new Error('target is detached');
    if (node.matches(':disabled') || node.closest('[aria-disabled="true"]')) throw new Error('target is disabled');
    if (node.closest('[inert]')) throw new Error('target is inert');
    for (let current = node; current instanceof Element; current = current.parentElement) {
      const style = getComputedStyle(current);
      if (style.display === 'none' || style.visibility === 'hidden' || style.visibility === 'collapse') {
        throw new Error('target is not visible');
      }
      if (Number.parseFloat(style.opacity || '1') <= 0) throw new Error('target is transparent');
    }
    const rect = node.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) throw new Error('target has no visible bounds');
    const x = rect.left + rect.width / 2;
    const y = rect.top + rect.height / 2;
    const hit = document.elementsFromPoint(x, y).find(seen => seen.nodeName !== 'X-PW-GUIDE');
    if (!hit || (hit !== node && !node.contains(hit))) throw new Error('target center is not hittable');
  });
  const bounds = await element.boundingBox();
  if (!bounds || bounds.width <= 0 || bounds.height <= 0) throw new Error('target has no visible bounds');
  const point = { x: bounds.x + bounds.width / 2, y: bounds.y + bounds.height / 2 };
  const viewport = page.viewportSize();
  if (viewport && (point.x < 0 || point.y < 0 || point.x >= viewport.width || point.y >= viewport.height)) {
    throw new Error('target center is outside the viewport');
  }
  const handle = await element.elementHandle();
  if (!handle) throw new Error('target is detached');
  const ownerFrame = await handle.ownerFrame();
  let outerFrameElement = null;
  for (let frame = ownerFrame; frame && frame !== page.mainFrame(); frame = frame.parentFrame()) {
    const frameElement = await frame.frameElement();
    if (!frameElement) throw new Error('target frame is detached');
    outerFrameElement = frameElement;
  }
"""


def _click_fallback_code(config: dict[str, object]) -> str:
    encoded = json.dumps(config, separators=(",", ":"))
    target = _interaction_target_js()
    return f"""async page => {{
  const config = {encoded};
{target}
  await page.mouse.move(point.x, point.y);
  if (outerFrameElement) {{
    const frameHittable = await outerFrameElement.evaluate((frameNode, current) => {{
      const hit = document.elementsFromPoint(current.x, current.y).find(seen => seen.nodeName !== 'X-PW-GUIDE');
      return Boolean(hit && (hit === frameNode || frameNode.contains(hit)));
    }}, point);
    if (!frameHittable) throw new Error('target frame is covered at fallback point');
  }}
  const currentBounds = await element.boundingBox();
  if (!currentBounds || point.x < currentBounds.x || point.y < currentBounds.y ||
      point.x >= currentBounds.x + currentBounds.width || point.y >= currentBounds.y + currentBounds.height) {{
    throw new Error('target moved away from fallback point');
  }}
  const offset = {{ x: point.x - currentBounds.x, y: point.y - currentBounds.y }};
  const confirmed = await element.evaluate((node, current) => {{
    const rect = node.getBoundingClientRect();
    const hit = document.elementsFromPoint(rect.left + current.x, rect.top + current.y)
      .find(seen => seen.nodeName !== 'X-PW-GUIDE');
    return Boolean(hit && (hit === node || node.contains(hit)));
  }}, offset);
  if (!confirmed) throw new Error('target moved away from fallback point');
  for (const modifier of config.modifiers) await page.keyboard.down(modifier);
  try {{
    await page.mouse.down({{ button: config.button }});
    await page.mouse.up({{ button: config.button }});
  }} finally {{
    for (const modifier of [...config.modifiers].reverse()) await page.keyboard.up(modifier);
  }}
  return {{ status: 'clicked', method: 'center-point-fallback', point }};
}}"""


def guarded_click(
    args: list[str], session: str, env: dict[str, str]
) -> int | None:
    index = command_index(args)
    if index is None or args[index] != "click" or "--help" in args or "-h" in args:
        return None
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("target")
    parser.add_argument("button", nargs="?", choices=("left", "right", "middle"))
    parser.add_argument("--modifiers", action="append", default=[])
    try:
        options = parser.parse_args(args[index + 1 :])
    except SystemExit:
        return None

    initial = run_upstream(args, session, env, capture=True)
    if initial.returncode == 0 or not _actionability_timeout(initial):
        _emit_result(initial, env)
        return initial.returncode

    fallback = _run_generated_code(
        _click_fallback_code(
            {
                "target": options.target,
                "button": options.button or "left",
                "modifiers": options.modifiers,
            }
        ),
        session,
        env,
    )
    if fallback.returncode != 0:
        _emit_result(initial, env)
        _eprint("Guarded click fallback was rejected:")
        _emit_result(fallback, env)
        return fallback.returncode
    try:
        payload = json.loads(fallback.stdout.strip())
    except json.JSONDecodeError:
        _emit_result(fallback, env)
        return fallback.returncode
    if "--json" in args[:index]:
        print(json.dumps(payload))
    else:
        point = payload.get("point", {})
        print(
            "Click: center-point fallback "
            f"({float(point.get('x', 0)):.1f}, {float(point.get('y', 0)):.1f})"
        )
    return 0


def _replace_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pw replace",
        description="Replace text through verified clear and keyboard input.",
    )
    parser.add_argument("target", help="snapshot ref or unique selector")
    parser.add_argument("text")
    parser.add_argument("--submit", action="store_true")
    parser.add_argument("--json", action="store_true")
    return parser


def _replace_code(config: dict[str, object]) -> str:
    encoded = json.dumps(config, separators=(",", ":"))
    target = _interaction_target_js()
    return f"""async page => {{
  const config = {encoded};
{target}
  const editable = await element.evaluate(node => {{
    const tag = node.tagName.toLowerCase();
    const type = tag === 'input' ? (node.getAttribute('type') || 'text').toLowerCase() : null;
    const textInput = tag === 'textarea' || (tag === 'input' && !['button', 'checkbox', 'color', 'file', 'hidden', 'image', 'radio', 'range', 'reset', 'submit'].includes(type));
    if (!textInput && !node.isContentEditable) return false;
    if ('readOnly' in node && node.readOnly) throw new Error('target is read-only');
    if (node.closest('[aria-readonly="true"]')) throw new Error('target is read-only');
    node.focus({{ preventScroll: true }});
    return true;
  }});
  if (!editable) throw new Error('target is not text-editable');
  const focused = await element.evaluate(node => {{
    const root = node.getRootNode();
    let active = root.activeElement;
    while (active && active.shadowRoot && active.shadowRoot.activeElement) {{
      active = active.shadowRoot.activeElement;
    }}
    return active === node || Boolean(active && node.contains(active));
  }});
  if (!focused) throw new Error('target did not retain focus');
  const currentText = () => element.evaluate(node => {{
    const tag = node.tagName.toLowerCase();
    if (tag === 'input' || tag === 'textarea') return node.value;
    return node.textContent || '';
  }});
  await element.clear();
  await page.waitForTimeout(50);
  // A page can put the old text back for a moment, and accept the empty field a little later.
  for (let left = 40; await currentText() !== ''; left--) {{
    if (!left) throw new Error('target did not clear before replacement; try `pw fill`, which sets the text in one step');
    await page.waitForTimeout(50);
  }}
  if (config.text) await page.keyboard.type(config.text);
  if (config.submit) await page.keyboard.press('Enter');
  return {{ status: 'replaced', submitted: config.submit }};
}}"""


def replace(raw_args: list[str], session: str, env: dict[str, str]) -> int:
    options = _replace_parser().parse_args(raw_args)
    result = _run_generated_code(
        _replace_code(
            {
                "target": options.target,
                "text": options.text,
                "submit": options.submit,
            }
        ),
        session,
        env,
    )
    if result.returncode != 0:
        _emit_result(result, env)
        return result.returncode
    try:
        payload = json.loads(result.stdout.strip())
    except json.JSONDecodeError:
        _emit_result(result, env)
        return result.returncode
    if options.json:
        print(json.dumps(payload))
    else:
        suffix = " and submitted" if options.submit else ""
        print(f"Replaced text{suffix}.")
    return 0


def _session_is_open(session: str, env: dict[str, str], *, timeout: float | None = None) -> bool:
    result = run_upstream(["list", "--json"], session, env, capture=True,
                          **({"timeout": timeout} if timeout is not None else {}))
    if result.returncode != 0:
        raise PwError(result.stderr.strip() or "Unable to list Playwright sessions.")
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise PwError("Playwright CLI returned invalid session data.") from exc
    return any(
        browser.get("name") == session for browser in payload.get("browsers", [])
    )


def _option_name(arg: str) -> str:
    return arg.split("=", 1)[0]


# `pw open` options. A screen lasts for one `pw open`; the others until the browser closes.
SCREEN_OPTIONS = {"--mobile", "--device"}
OPEN_FLAGS = {"--headed", "--persistent", "--mobile"}
OPEN_VALUES = {"--browser", "--config", "--device", "--profile"}


def _split_open(tail: list[str]) -> tuple[list[str], dict[str, str | None]] | None:
    """The addresses and options of `pw open`, or None when Playwright CLI should judge them."""
    urls: list[str] = []
    options: dict[str, str | None] = {}
    rest = list(tail)
    while rest:
        arg = rest.pop(0)
        name, separator, value = arg.partition("=")
        if not arg.startswith("-"):
            urls.append(arg)
        elif name in OPEN_FLAGS and not separator:
            options[name] = None
        elif name in OPEN_VALUES and (separator or rest):
            options[name] = value if separator else rest.pop(0)
        else:
            return None
    return urls, options


def _browser_file(session: str) -> Path:
    return _lock_root() / f"{session}.browser.json"


def _opened_with(session: str) -> dict[str, object] | None:
    try:
        known = json.loads(_browser_file(session).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return known if isinstance(known, dict) and isinstance(known.get("options"), dict) else None


def _remember_browser(session: str, own_chrome: bool, options: dict[str, str | None]) -> None:
    _browser_file(session).write_text(
        json.dumps({"version": 1, "own_chrome": own_chrome, "options": options}), encoding="utf-8")


def _forget_session(session: str) -> None:
    """After `pw close` nothing is left to protect, so the name is free and its listeners are gone."""
    root = _lock_root()
    listen.forget(root, session)
    _mail(session).forget()
    for path in (_browser_file(session), root / f"{session}.owner.json"):
        path.unlink(missing_ok=True)


# Chrome writes cookies down every 30 seconds, or at once when more than 512 changes wait. These
# belong to an address that cannot exist, and expire within a minute.
SAVE_COOKIES = """async page => {
  const expires = Date.now() / 1000 + 60;
  await page.context().addCookies(Array.from({ length: 520 }, (_, n) =>
    ({ name: `n${n}`, value: '1', domain: `d${n % 4}.browser-sense.invalid`, path: '/', expires })));
}"""


def _cookies_written(folder: str | None) -> int | None:
    """When Chrome last finished writing its cookies, or None while it is writing."""
    place = Path(folder or "", "Default", "Network" if system.WINDOWS else "")
    try:
        return None if (place / "Cookies-journal").stat().st_size else (place / "Cookies").stat().st_mtime_ns
    except OSError:
        return None


def _save_sign_in(session: str, env: dict[str, str]) -> None:
    """Call it before a browser with a folder of its own closes. Chrome can quit without writing its
    last cookies down, on Windows often, so somebody who has just signed in would have to do it again."""
    options = (_opened_with(session) or {}).get("options") or {}
    if not {"--profile", "--persistent"} & set(options):
        return
    folder = options.get("--profile")
    before = _cookies_written(folder)
    try:
        if _run_generated_code(SAVE_COOKIES, session, env, name="close", timeout=15).returncode:
            return
    except subprocess.TimeoutExpired:
        return
    end = time.monotonic() + (5 if folder else 1)  # without `--profile` nobody told us where the folder is
    while _cookies_written(folder) in (None, before) and time.monotonic() < end:
        time.sleep(0.05)


def _mail(session: str) -> notes.Mail:
    return notes.Mail(_lock_root(), session)


def _refuse_busy_profile(folder: Path) -> None:
    """Chrome opens a profile folder once at a time; upstream would only print a crash."""
    if system.profile_in_use(folder):
        raise PwError(
            f"The browser folder {folder} is already open, probably in another conversation. "
            "Close it there with `pw close`, or open a different folder."
        )


def managed_open(args: list[str], session: str, env: dict[str, str]) -> int | None:
    """Go to a page, starting or restarting the browser only when that is needed.

    Upstream `open` always starts a new browser, and `goto` keeps the old one with
    whatever screen it had. An agent means: this page, in a browser like I describe.
    """
    index = command_index(args)
    if index is None or args[index] != "open" or "--help" in args or "-h" in args:
        return None
    prefix = args[:index]
    split = _split_open(args[index + 1 :])
    if split is None:
        _browser_file(session).unlink(missing_ok=True)
        return None
    urls, asked = split
    if len(urls) > 1:
        raise PwError("pw open accepts at most one URL.")
    if asked.get("--profile"):
        asked["--profile"] = os.path.abspath(os.path.expanduser(asked["--profile"]))
    is_open = _session_is_open(session, env)
    known = _opened_with(session) if is_open else None
    if known:
        kept = {name: value for name, value in known["options"].items() if name not in SCREEN_OPTIONS}
        wanted = {**kept, **asked}
    else:
        wanted = dict(asked)
    own_chrome = env.get("PW_BROWSER_MODE") != "standalone" and not set(wanted) - {"--headed"}
    if own_chrome or "--headed" in wanted:
        env = {"PW_GUIDE": "1", **env}  # someone can see this window: show the light and the chat in it
    if own_chrome:
        wanted = {}  # their window is always visible
    as_wanted = (known["options"] == wanted and known["own_chrome"] == own_chrome) if known else not wanted
    if is_open and as_wanted:
        if not urls:
            if "--json" in prefix:
                print(json.dumps({"session": session, "status": "ready"}))
            else:
                print(f"Session ready: {session}")
            return 0
        _keep_listening(session, env)
        return run_visible([*prefix, "goto", *urls], session, env).returncode

    if is_open:
        _keep_listening(session, env, any_tab=True)
    if own_chrome:
        seconds = _attach_timeout(env)
        try:
            attach = run_upstream(
                ["--raw", "attach", "--extension=chrome"], session, env,
                capture=True, timeout=seconds,
            )
        except subprocess.TimeoutExpired:
            _eprint(_attach_failure_message(True, seconds))
            return 1
        if attach.returncode != 0:
            _eprint(_attach_failure_message(False, seconds))
            return attach.returncode
        _remember_browser(session, True, wanted)
        if urls:
            return run_visible([*prefix, "goto", *urls], session, env).returncode
        if "--json" in prefix:
            print(json.dumps({"session": session, "status": "attached"}))
        else:
            print(f"Attached session: {session}")
        return 0

    folder = wanted.get("--profile")
    if folder and not (known and known["options"].get("--profile") == folder):
        _refuse_busy_profile(Path(folder))
    options = [name if value is None else f"{name}={value}" for name, value in wanted.items()]
    if is_open:
        _save_sign_in(session, env)
    result = run_visible([*prefix, "open", *urls, *options], session, env)
    if result.returncode == 0:
        _remember_browser(session, False, wanted)
        if is_open:
            _eprint("Note: this is a new browser window with the options you asked for. The page before it is gone.")
    return result.returncode


def _output_root(session: str, env: dict[str, str]) -> Path:
    configured = env.get("PW_OUTPUT_DIR")
    root = (
        Path(configured).expanduser()
        if configured
        else Path(tempfile.gettempdir()) / "pw" / session
    )
    root.mkdir(parents=True, exist_ok=True)
    return root.resolve()


def _cli_output_dir(session: str, env: dict[str, str]) -> Path:
    """Playwright CLI's own files (snapshots, console logs) hold page content: owner-only."""
    path = _output_root(session, env) / "cli"
    path.mkdir(mode=0o700, exist_ok=True)
    path.chmod(0o700)
    return path


def _unique_path(parent: Path, prefix: str, suffix: str) -> Path:
    timestamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    return parent / f"{prefix}-{timestamp}-{uuid.uuid4().hex[:6]}{suffix}"


def prepared_screenshot(
    args: list[str], session: str, env: dict[str, str]
) -> tuple[list[str], Path] | None:
    index = command_index(args)
    if index is None or args[index] != "screenshot":
        return None
    result = list(args)
    filename: str | None = None
    cursor = index + 1
    while cursor < len(result):
        arg = result[cursor]
        if arg in {"--output", "--filename"}:
            if cursor + 1 >= len(result):
                raise PwError(f"{arg} requires a path.")
            filename = result[cursor + 1]
            result[cursor : cursor + 2] = [f"--filename={filename}"]
            cursor += 1
            continue
        if arg.startswith(("--output=", "--filename=")):
            filename = arg.split("=", 1)[1]
            result[cursor] = f"--filename={filename}"
        cursor += 1
    if not filename:
        path = _unique_path(_output_root(session, env), "screenshot", ".png")
        result.append(f"--filename={path}")
    else:
        path = Path(filename).expanduser()
        if not path.is_absolute():
            path = Path.cwd() / path
        path = path.resolve()
    if path.exists():
        raise PwError(f"Refusing to overwrite existing screenshot: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    return result, path


def stop_video(args: list[str], session: str, env: dict[str, str]) -> int | None:
    """Upstream links a relative path, even when it recorded nothing; report the real file."""
    index = command_index(args)
    if index is None or args[index] != "video-stop" or "--json" in args or "--raw" in args:
        return None
    result = run_upstream(args, session, env, capture=True)
    links = re.findall(r"^- \[Video\]\((.+)\)$", result.stdout, re.M)  # one per line; a name may hold brackets
    if result.returncode or not links:
        _emit_result(result, env)
        return result.returncode
    paths = [Path(link).expanduser().resolve() for link in links]
    missing = [path for path in paths if not path.is_file()]
    if missing:
        raise PwError("Nothing was recorded. If `pw video start` reported a missing executable, "
                      "run `pw setup` once: it installs the video encoder.")
    for path in paths:
        print(f"Video: {path}")
    return 0


def _seconds(value: str) -> float:
    raw = value.strip().lower()
    multiplier = 1.0
    if raw.endswith("ms"):
        multiplier = 0.001
        raw = raw[:-2]
    elif raw.endswith("s"):
        raw = raw[:-1]
    try:
        result = float(raw) * multiplier
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid duration: {value}") from exc
    if not math.isfinite(result) or result <= 0:
        raise argparse.ArgumentTypeError("duration must be greater than zero")
    return result


def _observe_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pw observe", description="Capture timed screenshots and contact sheets."
    )
    parser.add_argument(
        "target", nargs="?", help="snapshot ref or unique selector; omit for viewport"
    )
    parser.add_argument("--duration", type=_seconds, default=10.0, metavar="TIME")
    parser.add_argument(
        "--click", metavar="TARGET",
        help="click this right after the first frame, so the frames show what it causes",
    )
    rate = parser.add_mutually_exclusive_group()
    rate.add_argument("--every", type=_seconds, default=None, metavar="TIME")
    rate.add_argument("--fps", type=float)
    parser.add_argument("--max-frames", type=int, default=120)
    parser.add_argument("--frames-per-sheet", type=int, default=24)
    parser.add_argument("--columns", type=int, default=4)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--json", action="store_true")
    return parser


def _observe_schedule(options: argparse.Namespace) -> tuple[float, int]:
    if options.fps is not None:
        if not math.isfinite(options.fps) or options.fps <= 0:
            raise PwError("--fps must be greater than zero.")
        interval = 1.0 / options.fps
    else:
        interval = options.every if options.every is not None else 1.0
    frame_count = max(1, math.ceil((options.duration / interval) - 1e-12))
    if options.max_frames <= 0:
        raise PwError("--max-frames must be greater than zero.")
    if frame_count > options.max_frames:
        raise PwError(
            f"Requested schedule needs {frame_count} frames, exceeding --max-frames={options.max_frames}."
        )
    if options.frames_per_sheet <= 0 or options.columns <= 0:
        raise PwError("--frames-per-sheet and --columns must be greater than zero.")
    return interval, frame_count


def _capture_code(config: dict[str, object]) -> str:
    encoded = json.dumps(config, separators=(",", ":"))
    return f"""async page => {{
  const config = {encoded};
  const deadlines = Array.from({{ length: config.frameCount }}, (_, i) => i * config.intervalMs);
  const find = target => page.locator(/^(?:f\\d+)?e\\d+$/.test(target) ? `aria-ref=${{target}}` : target);
  const locator = config.target ? find(config.target) : null;
  const button = config.click ? find(config.click) : null;
  let clicking = null;
  const frames = [];
  const skipped = [];
  const monotonic = () => page.evaluate(() => performance.now());
  const start = await monotonic();
  let next = 0;
  let error = null;
  try {{
    if (button) {{
      const count = await button.count();
      if (count !== 1) throw new Error(count === 0 ? 'nothing to click was found' : `the click target is ambiguous (${{count}} matches)`);
    }}
    while (next < deadlines.length) {{
      let elapsed = (await monotonic()) - start;
      if (elapsed >= config.durationMs) {{
        while (next < deadlines.length) skipped.push({{ index: next++, scheduledMs: deadlines[next - 1] }});
        break;
      }}
      if (elapsed < deadlines[next]) {{
        await page.waitForTimeout(deadlines[next] - elapsed);
        elapsed = (await monotonic()) - start;
      }}
      while (next + 1 < deadlines.length && elapsed >= deadlines[next + 1]) {{
        skipped.push({{ index: next, scheduledMs: deadlines[next] }});
        next += 1;
      }}
      const scheduledMs = deadlines[next];
      const startedMs = (await monotonic()) - start;
      let bounds = null;
      if (locator) {{
        const count = await locator.count();
        if (count !== 1) throw new Error(count === 0 ? 'target detached or not found' : `target is ambiguous (${{count}} matches)`);
        bounds = await locator.boundingBox();
        if (!bounds) throw new Error('target is not visible');
      }}
      const filename = `${{config.framesDir}}/frame-${{String(frames.length + 1).padStart(4, '0')}}.png`;
      if (bounds) await page.screenshot({{ path: filename, clip: bounds }});
      else await page.screenshot({{ path: filename }});
      const endedMs = (await monotonic()) - start;
      frames.push({{
        index: next,
        filename,
        scheduledMs,
        startedMs,
        endedMs,
        latenessMs: Math.max(0, startedMs - scheduledMs),
        bounds
      }});
      next += 1;
      // Not awaited: the frames that follow are the point.
      if (button && !clicking) clicking = button.click({{ timeout: 5000 }}).then(() => null, reason => reason);
    }}
    const missed = await clicking;
    if (missed) throw new Error('the click failed: ' + missed.message);
  }} catch (caught) {{
    error = caught instanceof Error ? caught.message : String(caught);
  }}
  const finishedMs = (await monotonic()) - start;
  return {{
    status: error ? (frames.length ? 'partial' : 'failed') : 'complete',
    error,
    url: page.url(),
    viewport: page.viewportSize(),
    finishedMs,
    frames,
    skipped
  }};
}}"""


def _load_pillow():
    try:
        from PIL import Image, ImageChops, ImageDraw, ImageStat
    except ImportError as exc:
        raise PwError(
            "`pw observe` needs Pillow, a Python image library. Run `pw setup` once: it installs "
            "Pillow in a private folder and leaves your own Python alone. Every other command "
            "works without it."
        ) from exc
    return Image, ImageChops, ImageDraw, ImageStat


def _contact_sheets(
    frames: list[dict[str, object]], output: Path, per_sheet: int, columns: int
) -> list[Path]:
    Image, _, ImageDraw, _ = _load_pillow()
    if not frames:
        return []
    opened = [Image.open(str(frame["filename"])).convert("RGB") for frame in frames]
    try:
        maximum_width = max(image.width for image in opened)
        maximum_height = max(image.height for image in opened)
        # Equal area, not equal width: a phone-shaped page stays as readable as a wide one.
        scale = min(
            math.sqrt(TILE_AREA / (maximum_width * maximum_height)),
            TILE_SIDE / maximum_width, TILE_SIDE / maximum_height, 1.0,
        )
        tile_width = max(1, math.ceil(maximum_width * scale))
        image_height = max(1, math.ceil(maximum_height * scale))
        label_height = 28
        tile_height = image_height + label_height
        sheets: list[Path] = []
        resampling = getattr(Image, "Resampling", Image).LANCZOS
        for sheet_offset in range(0, len(opened), per_sheet):
            batch = opened[sheet_offset : sheet_offset + per_sheet]
            sheet_columns = min(columns, len(batch))
            rows = math.ceil(len(batch) / sheet_columns)
            sheet = Image.new(
                "RGB", (sheet_columns * tile_width, rows * tile_height), "white"
            )
            draw = ImageDraw.Draw(sheet)
            sheet_number = len(sheets) + 1
            for cell, image in enumerate(batch):
                ratio = min(tile_width / image.width, image_height / image.height)
                resized = image.resize(
                    (
                        max(1, round(image.width * ratio)),
                        max(1, round(image.height * ratio)),
                    ),
                    resampling,
                )
                left = (cell % sheet_columns) * tile_width + (
                    tile_width - resized.width
                ) // 2
                top = (cell // sheet_columns) * tile_height + (
                    image_height - resized.height
                ) // 2
                sheet.paste(resized, (left, top))
                frame = frames[sheet_offset + cell]
                elapsed = float(frame["startedMs"]) / 1000
                label = f"#{sheet_offset + cell + 1}  +{elapsed:.3f}s"
                draw.text(
                    (
                        (cell % sheet_columns) * tile_width + 6,
                        (cell // sheet_columns) * tile_height + image_height + 6,
                    ),
                    label,
                    fill="black",
                )
                frame["sheet"] = sheet_number
                frame["cell"] = cell + 1
            path = output / f"contact-sheet-{sheet_number:03d}.png"
            sheet.save(path)
            sheets.append(path)
        return sheets
    finally:
        for image in opened:
            image.close()


def _visual_warnings(frames: list[dict[str, object]]) -> list[str]:
    Image, ImageChops, _, ImageStat = _load_pillow()
    if not frames:
        return []
    samples = []
    for frame in frames:
        with Image.open(str(frame["filename"])) as image:
            samples.append(image.convert("L").resize((64, 64)))
    warnings: list[str] = []
    means = [ImageStat.Stat(image).mean[0] for image in samples]
    if max(means) < 2:
        warnings.append(
            "Captured frames are nearly black; visible video may not be represented in screenshots."
        )
    if len(samples) > 1:
        differences = [
            ImageStat.Stat(
                ImageChops.difference(samples[index - 1], samples[index])
            ).rms[0]
            for index in range(1, len(samples))
        ]
        if max(differences) < 1:
            warnings.append(
                "Captured frames are nearly unchanged; the sampled interval may have missed visible activity."
            )
    return warnings


def observe(raw_args: list[str], session: str, env: dict[str, str]) -> int:
    options = _observe_parser().parse_args(raw_args)
    interval, frame_count = _observe_schedule(options)
    _load_pillow()
    output = (
        options.output.expanduser()
        if options.output
        else _unique_path(_output_root(session, env), "capture", "")
    )
    output = output.resolve()
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        raise PwError(f"Observation output must be a new or empty directory: {output}")
    output.mkdir(parents=True, exist_ok=True)
    frames_dir = output / "frames"
    frames_dir.mkdir()

    config: dict[str, object] = {
        "target": options.target,
        "click": options.click,
        "durationMs": options.duration * 1000,
        "intervalMs": interval * 1000,
        "frameCount": frame_count,
        "framesDir": str(frames_dir),
    }
    code_path = output / ".capture.js"
    code_path.write_text(_capture_code(config), encoding="utf-8")
    try:
        result = run_upstream(
            ["--raw", "run-code", f"--filename={code_path}"], session, env, capture=True
        )
    finally:
        code_path.unlink(missing_ok=True)

    if result.returncode != 0:
        payload: dict[str, object] = {
            "version": 1,
            "status": "failed",
            "session": session,
            "target": options.target,
            "click": options.click,
            "request": {
                "durationSeconds": options.duration,
                "intervalSeconds": interval,
                "requestedFps": 1 / interval,
                "frames": frame_count,
                "maxFrames": options.max_frames,
            },
            "frames": [],
            "skipped": [],
            "contactSheets": [],
            "warnings": [],
            "error": result.stderr.strip()
            or result.stdout.strip()
            or "Playwright capture failed.",
        }
        manifest_path = output / "manifest.json"
        manifest_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        _eprint(str(payload["error"]))
        _eprint(f"Manifest: {manifest_path}")
        return result.returncode

    try:
        capture = json.loads(result.stdout.strip())
    except json.JSONDecodeError as exc:
        raise PwError(
            f"Playwright returned invalid observation data: {result.stdout.strip()}"
        ) from exc
    frames = capture.get("frames", [])
    sheets = _contact_sheets(frames, output, options.frames_per_sheet, options.columns)
    warnings = _visual_warnings(frames)
    if capture.get("error"):
        warnings.append(str(capture["error"]))
    achieved = None
    if len(frames) >= 2:
        elapsed = (
            float(frames[-1]["startedMs"]) - float(frames[0]["startedMs"])
        ) / 1000
        if elapsed > 0:
            achieved = (len(frames) - 1) / elapsed
    manifest = {
        "version": 1,
        "status": capture.get("status", "failed"),
        "session": session,
        "url": capture.get("url"),
        "target": options.target,
        "click": options.click,
        "viewport": capture.get("viewport"),
        "request": {
            "durationSeconds": options.duration,
            "intervalSeconds": interval,
            "requestedFps": 1 / interval,
            "frames": frame_count,
            "maxFrames": options.max_frames,
        },
        "result": {
            "durationSeconds": float(capture.get("finishedMs", 0)) / 1000,
            "captured": len(frames),
            "onTime": sum(
                float(frame["latenessMs"]) < interval * 1000 for frame in frames
            ),
            "skipped": len(capture.get("skipped", [])),
            "achievedFps": achieved,
        },
        "frames": frames,
        "skipped": capture.get("skipped", []),
        "contactSheets": [str(path) for path in sheets],
        "warnings": warnings,
        "error": capture.get("error"),
    }
    manifest_path = output / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    if options.json:
        print(
            json.dumps(
                {
                    "manifest": str(manifest_path),
                    "contactSheets": [str(path) for path in sheets],
                    "status": manifest["status"],
                }
            )
        )
    else:
        for sheet in sheets:
            print(f"Contact sheet: {sheet}")
        print(f"Manifest: {manifest_path}")
        for warning in warnings:
            _eprint(f"Warning: {warning}")
    return 0 if manifest["status"] == "complete" else 1


def doctor(raw_args: list[str], session: str, source_env: dict[str, str]) -> int:
    parser = argparse.ArgumentParser(
        prog="pw doctor", description="Check the local Playwright adapter environment."
    )
    parser.add_argument("--json", action="store_true")
    options = parser.parse_args(raw_args)
    checks: dict[str, object] = {
        "session": session,
        "upstreamRepository": UPSTREAM_REPOSITORY,
    }
    errors: list[str] = []
    warnings: list[str] = []
    try:
        env = prepared_environment(source_env)
    except PwError as exc:
        env = dict(source_env)
        errors.append(str(exc))

    try:
        cli = _cli_base(env, install=False)
        checks["command"] = cli
        version = subprocess.run(
            [*cli, "--version"], env=env, **system.TEXT, capture_output=True, check=False
        )
        if version.returncode:
            errors.append(setup.with_advice(f"Playwright CLI does not start. {setup.why(version.stderr)}"))
        else:
            checks["playwrightCliVersion"] = version.stdout.strip()
    except PwError as exc:
        errors.append(str(exc))

    executable = env.get("PLAYWRIGHT_MCP_EXECUTABLE_PATH")
    checks["browserExecutable"] = executable
    if not executable or not os.access(executable, os.X_OK):
        errors.append("Google Chrome is missing, or the configured browser cannot be started.")

    checks["browserMode"] = env.get("PW_BROWSER_MODE", "standalone")
    if checks["browserMode"] != "standalone":
        # Presence cannot be checked reliably: macOS may block reading Chrome's profile.
        checks["extensionInstallUrl"] = EXTENSION_INSTALL_URL
    if checks["browserMode"] == "standalone":
        checks["extensionToken"] = "not-required"
    elif env.get("PLAYWRIGHT_MCP_EXTENSION_TOKEN"):
        checks["extensionToken"] = "configured"
    else:
        checks["extensionToken"] = "missing"
        warnings.append(
            "No trusted extension token is configured; Chrome may require interactive approval. "
            f"The Playwright Extension installs from {EXTENSION_INSTALL_URL}."
        )
    token_file_value = env.get("PLAYWRIGHT_MCP_EXTENSION_TOKEN_FILE")
    if token_file_value:
        token_file = Path(token_file_value).expanduser()
        checks["extensionTokenFile"] = str(token_file)
        if token_file.is_file():
            mode = stat.S_IMODE(token_file.stat().st_mode)
            checks["extensionTokenFileMode"] = f"{mode:04o}"
            if mode & 0o077 and not system.WINDOWS:  # there the folder protects it
                warnings.append(
                    "The extension token file is readable by other users or groups."
                )

    try:
        Image, _, _, _ = _load_pillow()
        checks["pillowVersion"] = getattr(Image, "__version__", "available")
    except PwError as exc:
        private = setup.has_pillow(setup.private_python())
        checks["pillowVersion"] = "private" if private else None
        if not private:
            warnings.append(str(exc))
    checks["pythonExecutable"] = sys.executable

    try:
        setup.check_folder()
    except OSError as exc:
        errors.append(setup.blocked_folder(exc) or str(exc))
    failed = setup.failed_test()
    if failed:
        errors.append(failed)

    launcher = shutil.which("pw")
    checks["launcher"] = launcher
    checks["launcherMatchesSkill"] = bool(launcher) and setup.is_ours(Path(launcher))
    checks["callItAs"] = "pw" if checks["launcherMatchesSkill"] else setup.linked_command()
    if not checks["callItAs"]:
        warnings.append("The command `pw` is not linked to this skill yet.")
    checks["status"] = "error" if errors else "ready"
    checks["setupDone"] = not errors and bool(checks["callItAs"] and checks["pillowVersion"])
    checks["errors"] = errors
    checks["warnings"] = warnings
    if options.json:
        print(json.dumps(checks, indent=2))
    else:
        print("Ready. Setup is done." if checks["setupDone"] else "Not ready. Run `pw setup`." if errors
              else "It works, but setup is not finished. Run `pw setup`.")
        print(f"Command: {checks['callItAs'] or 'not linked yet'}")
        print(f"Playwright CLI: {checks.get('playwrightCliVersion', 'unavailable')}")
        print(f"Session: {session}")
        own = checks["browserMode"] != "standalone"
        print(f"Browser: {'your own Chrome (paired)' if own else 'a separate browser'}")
        print(f"Executable: {checks.get('browserExecutable') or 'unconfigured'}")
        print(f"Extension token: {checks.get('extensionToken')}")
        pillow = checks.get("pillowVersion") or "missing"
        print(f"Pillow: {'installed for this skill only' if pillow == 'private' else pillow}")
        for warning in warnings:
            _eprint(f"Warning: {warning}")
        for error in errors:
            _eprint(f"Error: {error}")
    return 1 if errors else 0


def _help() -> str:
    return """pw - a browser your agent can act in, watch and listen to

Start here:
  pw setup               install what is missing, then test hands, eyes and ears
  pw open <url>          open a page (add --headed to show the window)
  pw snapshot            read the page and get refs such as e12
  pw doctor [--json]     check the setup without changing anything

Hands:
  pw click <target>      pw replace <target> <text> [--submit]      pw press <key>
  pw tab list|new|close

Eyes:
  pw screenshot [target] [--output path]
  pw observe [target] [--click <target>] [--duration 10s] [--every 1s | --fps N]
                         motion, or what a click causes, as one contact sheet
  pw video start <file.webm> | pw video stop

Ears:
  pw listen start [target] [--name N] [--on added,text] [--match TEXT] [--debounce 500ms]
  pw listen next [name] [--timeout 10m]      wait for the next batch of changes (JSON)
  pw listen list | stop <name|--all>

The person, in the page (when the window is visible):
  pw notes               read what they wrote to you there
  pw say "text"          answer them there

Your own Chrome:
  pw pair --install      add the Playwright Extension; notices the token once you copy it
  pw pair                save a token that is already on the clipboard
  pw unpair              go back to a separate browser

When something fails:
  pw diagnose [--json] [--failures] [--limit 10]
  pw trace start|stop

Everything else goes to Microsoft's Playwright CLI: `pw upstream --help`.
"""


def _listen_bridge(session: str, env: dict[str, str]) -> listen.Bridge:
    # Every upstream call is bounded so a hung CLI cannot stall `listen next` forever.
    def run_code(code: str) -> subprocess.CompletedProcess[str]:
        try:
            return _run_generated_code(code, session, env, name="listen", timeout=listen.CALL_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess([], 124, "", "Playwright run-code timed out.")

    def is_open() -> bool:
        try:
            return _session_is_open(session, env, timeout=listen.CALL_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            return False

    return listen.Bridge(
        session=session,
        root=_lock_root(),
        lock=lambda: command_lock(session, "listen", env),
        run_code=run_code,
        is_open=is_open,
        redact=lambda text: _redact(text, env),
        mail=_mail(session),
    )


def _keep_listening(session: str, env: dict[str, str], *, any_tab: bool = False) -> None:
    """Opening a page over the one being listened to would end the listening without a word."""
    names = listen.live_listeners(_listen_bridge(session, env), any_tab)
    if names:
        raise PwError(
            f"You are listening to this page ({', '.join(names)}), and opening another one here would end that. "
            "Use a second browser for it: `pw --session=<another-name> open <url>`. "
            "If you are done listening, run `pw listen stop --all` first."
        )


class NoteFirst(Exception):
    """The person has something to say, so the agent's next step has to wait."""


@contextlib.contextmanager
def _turn(session: str | None, command: str, env: dict[str, str], effect: str | None = None):
    """The session is ours, the person has nothing to say first, and `pw listen` knows it was us."""
    effect = effect or command
    with command_lock(session, command, env):
        mail = _mail(session) if session is not None and notes.acts(effect, listen.INTERACTION_COMMANDS) else None
        if mail:
            reason = mail.person_first()
            if reason:
                raise NoteFirst(f"Not done: `{command}`. {reason} Then decide again what to do.")
            mail.stopped()
        with _action_window(session, effect):
            yield
        steps = mail.stopped() if mail else None
        if steps is not None:  # they started to write while it ran
            reason = mail.person_first() or "The person started to write to you, and then sent nothing."
            state = "Stopped halfway" if steps else "Not done"
            raise NoteFirst(f"{state}: `{command}`. {reason} Then look at the page and decide again what to do.")


@contextlib.contextmanager
def _action_window(session: str | None, command: str):
    """Record when an interaction ran, so `pw listen next` skips its own echo."""
    silent = command in listen.SILENT_COMMANDS
    if session is None or not (silent or command in listen.INTERACTION_COMMANDS):
        yield
        return
    started = time.time()
    try:
        yield
    finally:
        try:
            listen.record_action(_lock_root(), session, started, time.time(), silent)
        except (OSError, ValueError):
            pass


def _refuse_sandbox(env: dict[str, str], args: list[str]) -> None:
    problem = setup.sandbox_problem(env)
    if problem and not any(arg in {"--help", "-h"} for arg in args):
        raise PwError(problem)


def _custom_args(args: list[str], index: int) -> list[str]:
    supported_prefixes = {"--help", "-h", "--json"}
    return [arg for arg in args[:index] if arg in supported_prefixes] + args[
        index + 1 :
    ]


def _main(argv: list[str] | None = None) -> int:
    source_env = dict(os.environ)
    try:
        session, args, explicit = extract_session(
            list(argv if argv is not None else sys.argv[1:]), source_env, required=False
        )
        source = ("explicit" if explicit else "environment" if source_env.get("PLAYWRIGHT_CLI_SESSION")
                  else "local_system" if source_env.get("LOCAL_SYSTEM_CONVERSATION_ID")
                  else (_owner(source_env) or "none").split(":", 1)[0])
        diagnostics.configure(session, source, _command(args))
        if not args or args in (["help"], ["--help"], ["-h"]):
            print(_help())
            return 0
        index = command_index(args)
        if index is not None and args[index] == "upstream":
            args.pop(index)
            if not args:
                raise PwError("pw upstream requires Playwright CLI arguments.")
            bypass = True
        else:
            bypass = False
            args = translate_alias(args)
        command = _command(args)
        diagnostics.configure(session, source, command)
        if command == "diagnose" and not bypass:
            index = command_index(args)
            return diagnostics.diagnose(args[:index] + args[index + 1:],
                diagnostics.scope(_lock_root(), _owner(source_env), session), session if explicit else None)
        help_only = any(arg in {"--help", "-h", "--version"} for arg in args)
        if command in {"observe", "replace"} and not bypass and any(
            arg in {"--help", "-h"} for arg in args
        ):
            custom_index = command_index(args)
            assert custom_index is not None
            custom = _custom_args(args, custom_index)
            if command == "observe":
                _observe_parser().parse_args(custom)
            else:
                _replace_parser().parse_args(custom)
            return 0
        tab_subcommand = None
        if command == "tab":
            tab_index = command_index(args)
            if tab_index is not None and tab_index + 1 < len(args):
                tab_subcommand = args[tab_index + 1]
        if (
            command == "tab-select"
            or (command == "tab" and tab_subcommand in {"select", "--select"})
        ) and not help_only:
            raise PwError(
                "tab-select brings Chrome to the front and steals window focus, so it is blocked in pw. "
                "Use `pw run-code` with `page.context().pages()[index]` to inspect or act on another open tab "
                "in the background, or run isolated work with `PW_BROWSER_MODE=standalone`."
            )
        if command in {"close-all", "kill-all", "tray"} and not help_only:
            raise PwError(f"{command} can control other sessions and is disabled in pw. "
                          "Use session-scoped commands instead.")
        if command == "attach" and not help_only:
            raise PwError("Direct attach can borrow another browser session and is disabled in pw. "
                          "Use pw open to connect this task's session through the Chrome extension.")
        if command in {"setup", "pair", "unpair", "doctor"} and not bypass:
            custom_index = command_index(args)
            assert custom_index is not None
            custom = _custom_args(args, custom_index)
            if command == "pair":
                return setup.pair(custom, chrome_token_file())
            if command == "unpair":
                return setup.unpair(custom, chrome_token_file())
            _refuse_sandbox(source_env, custom)
            if command == "setup":
                return setup.setup(custom, source_env, prepared_environment, _cli_base)
            return doctor(custom, session, source_env)
        if session is None and command not in GLOBAL_COMMANDS and not help_only:
            raise PwError("No browser session identity. Retry with --session=<unique-name> and pass "
                          "the same name on every subsequent command for this work. Use tabs within "
                          "that session for separate pages or tests.")
        _refuse_sandbox(source_env, args)
        env = prepared_environment(source_env)
        if command == "listen" and not bypass:
            # Not under one command_lock: `listen next` takes the session lock
            # per short round so other commands interleave while it waits.
            custom_index = command_index(args)
            assert custom_index is not None
            return listen.main(_custom_args(args, custom_index), _listen_bridge(session, env))
        if help_only and command not in {"notes", "say"}:
            return run_visible(args, session, env).returncode
        if command in {"notes", "say"} and not bypass:
            custom_index = command_index(args)
            assert custom_index is not None
            with command_lock(session, command, env):
                return getattr(notes, command)(_custom_args(args, custom_index), _mail(session))
        if command == "observe" and not bypass:
            custom_index = command_index(args)
            assert custom_index is not None
            clicks = any(_option_name(arg) == "--click" for arg in args)
            with _turn(session, command, env, "click" if clicks else None):
                return observe(_custom_args(args, custom_index), session, env)
        if command == "replace" and not bypass:
            custom_index = command_index(args)
            assert custom_index is not None
            with _turn(session, command, env):
                return replace(_custom_args(args, custom_index), session, env)
        with _turn(session, command, env):
            if not bypass:
                if command == "goto":
                    _keep_listening(session, env)
                opened = managed_open(args, session, env)
                if opened is not None:
                    return opened
                clicked = guarded_click(args, session, env)
                if clicked is not None:
                    return clicked
                stopped = stop_video(args, session, env)
                if stopped is not None:
                    return stopped
                screenshot = prepared_screenshot(args, session, env)
                if screenshot:
                    prepared, path = screenshot
                    result = run_visible(prepared, session, env)
                    if result.returncode == 0:
                        print(f"Screenshot: {path}")
                    return result.returncode
            if command == "close":
                _save_sign_in(session, env)
            result = run_visible(args, session, env)
            if command == "close" and result.returncode == 0:
                _forget_session(session)
            return result.returncode
    except NoteFirst as reason:
        _eprint(str(reason))
        return notes.EXIT_NOTE_FIRST
    except PwError as exc:
        diagnostics.note_error(str(exc))
        _eprint(f"Error: {exc}")
        return 2
    except OSError as exc:
        blocked = setup.blocked_folder(exc)
        if not blocked:
            raise
        _eprint(f"Error: {blocked}")
        return 2


def main(argv: list[str] | None = None) -> int:
    raw = list(argv) if argv is not None else system.as_typed(sys.argv[1:], dict(os.environ))
    source_env = dict(os.environ)
    try:
        session, cleaned, _ = extract_session(raw, source_env, required=False)
    except PwError:
        session, cleaned = None, raw
    if _command(cleaned) == "diagnose":
        return _main(raw)
    if _command(cleaned) == "observe":
        setup.use_private_python(raw)
    try:
        call = diagnostics.Call(diagnostics.scope(_lock_root(), _owner(source_env), session), _command(cleaned))
    except OSError:
        return _main(raw)
    token = diagnostics.ACTIVE.set(call)
    code = 1
    try:
        code = _main(raw)
        return code
    except BaseException as exc:
        diagnostics.note_error(str(exc))
        if isinstance(exc, SystemExit) and isinstance(exc.code, int):
            code = exc.code
        elif isinstance(exc, KeyboardInterrupt):
            code = 130
        raise
    finally:
        # A wait that runs out, a listener that is lost, a person who goes first: answers, not browser failures.
        expected = (_command(cleaned) == "listen" and code in {listen.EXIT_LOST, listen.EXIT_TIMEOUT}
                    or _command(cleaned) == "pair" and code == listen.EXIT_TIMEOUT
                    or _command(cleaned) in {"notes", "say"} or code == notes.EXIT_NOTE_FIRST)
        call.finish(0 if expected else code)
        diagnostics.ACTIVE.reset(token)
        if session and code != notes.EXIT_NOTE_FIRST and _command(cleaned) != "notes" and _mail(session).unread():
            _eprint("The person wrote to you in the page. Read it now: `pw notes`.")
        if code != notes.EXIT_NOTE_FIRST and ((code and not expected) or call.record['state'] == 'reported_error'):
            # `doctor` and `setup` already report the precise prerequisite failures,
            # also as structured JSON. A generic browser-operation failure is wrong
            # when no browser operation was attempted.
            if _command(cleaned) not in {"doctor", "setup", "pair", "unpair"}:
                feedback = diagnostics.failure_feedback(call.record)
                if feedback:
                    _eprint(feedback)
            if call.record.get("logging_unavailable"):
                _eprint("Diagnostic logging unavailable; inspect the original error output.")
            else:
                _eprint(f"Diagnostic: {call.record['id'][:12]}; inspect with pw diagnose --failures.")


if __name__ == "__main__":
    system.speak_utf8()
    raise SystemExit(main())
