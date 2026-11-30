"""Run an MCP Apps view in headless Chrome against a scripted host.

The host page loads the view's real HTML in a sandboxed srcdoc frame, answers
ui/initialize, delivers one tool result and then runs a JavaScript scenario
that drives the view and records what it observed. Tests using it are skipped
when no Chrome or Chromium binary is installed. Nothing is loaded from the
network: the page, the view and its data are local.
"""

import atexit
import html
import json
import os
import re
import select
import shutil
import subprocess
import tempfile
import time
from contextlib import suppress

import pytest

from proton_mail_mcp import mcp_apps

_BROWSERS = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser")
CHROME = next(filter(None, map(shutil.which, _BROWSERS)), None)
browser = pytest.mark.skipif(CHROME is None, reason="needs headless Chrome or Chromium")

HOST_CAPABILITIES = {
    "openLinks": {},
    "serverTools": {},
    "message": {"text": {}},
    "updateModelContext": {"text": {}},
}

HOST_CONTEXT = {"theme": "light", "displayMode": "inline", "locale": "en-GB", "timeZone": "UTC"}

_PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>view test host</title></head>
<body>
<pre id="report"></pre>
<script type="application/json" id="config">@CONFIG@</script>
<script>
"use strict";
const config = JSON.parse(document.getElementById("config").textContent);
const log = [];
const checks = {};
const held = [];
const frame = document.createElement("iframe");
frame.setAttribute("sandbox", "allow-scripts allow-same-origin");
frame.style.width = "760px";
frame.style.height = "1200px";
frame.srcdoc = config.view;
document.body.appendChild(frame);

function send(message) {
  frame.contentWindow.postMessage(Object.assign({ jsonrpc: "2.0" }, message), "*");
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function answer(call) {
  const queued = config.tools[call.params.name];
  const result = Array.isArray(queued) ? queued.shift() : queued;
  if (result && result.unanswered) return;
  if (result && result.error) {
    // A JSON-RPC error instead of a tool result, such as a host that refuses tools/call.
    send({ id: call.id, error: result.error });
    return;
  }
  send({
    id: call.id,
    result: result || { isError: true, content: [{ type: "text", text: "unexpected tool call" }] },
  });
}

// The scenario's view of the host.
const t = {
  get doc() {
    return frame.contentDocument;
  },
  log,
  held,
  hold: false,
  requests(method) {
    return log.filter((message) => message.method === method);
  },
  async waitFor(condition, label) {
    for (let attempt = 0; attempt < 500; attempt++) {
      let value = null;
      try {
        value = condition();
      } catch (error) {
        value = null;
      }
      if (value) return value;
      await sleep(20);
    }
    throw new Error("timed out waiting for " + label);
  },
  check(name, value) {
    checks[name] = value;
  },
  key(node, key, options) {
    const init = Object.assign({ key: key, bubbles: true, cancelable: true }, options || {});
    return node.dispatchEvent(new KeyboardEvent("keydown", init));
  },
  input(node, value) {
    node.value = value;
    node.dispatchEvent(new Event("input", { bubbles: true }));
  },
  release() {
    const call = held.shift();
    answer(call);
    return call;
  },
  visible(node) {
    return !!node && !node.closest(".hidden") && node.getClientRects().length > 0;
  },
  button(label) {
    return Array.from(t.doc.querySelectorAll("button")).find(
      (button) => button.textContent === label && t.visible(button)
    );
  },
  sleep: sleep,
};

window.addEventListener("message", (event) => {
  if (event.source !== frame.contentWindow) return;
  const message = event.data;
  log.push(message);
  if (message.method === "ui/initialize") {
    send({
      id: message.id,
      result: {
        protocolVersion: "2026-01-26",
        hostInfo: { name: "test-host", version: "1" },
        hostCapabilities: config.capabilities,
        hostContext: config.hostContext,
      },
    });
  } else if (message.method === "ui/notifications/initialized") {
    send({ method: "ui/notifications/tool-input", params: { arguments: config.arguments } });
    send({ method: "ui/notifications/tool-result", params: config.result });
  } else if (message.method === "tools/call") {
    if (t.hold) held.push(message);
    else answer(message);
  } else if (message.id !== undefined && typeof message.method === "string") {
    if (config.refuse.includes(message.method)) {
      send({ id: message.id, error: { code: -32000, message: "Link opening denied by user" } });
    } else {
      send({ id: message.id, result: {} });
    }
  }
});

async function scenario(t) {
@SCENARIO@
}

(async () => {
  let report;
  try {
    await t.waitFor(
      () => log.some((message) => message.method === "ui/notifications/initialized"),
      "the view to connect"
    );
    await sleep(50);
    await scenario(t);
    report = { ok: true, checks: checks, log: log };
  } catch (error) {
    const reason = String((error && error.stack) || error);
    report = { ok: false, error: reason, checks: checks, log: log };
  }
  const serialized = JSON.stringify(report);
  document.getElementById("report").textContent = serialized;
  if (typeof window.__pmmReport === "function") {
    window.__pmmReport(serialized);
  }
})();
</script>
</body></html>
"""


class _PersistentChrome:
    """One headless Chrome per test worker over --remote-debugging-pipe (no sockets)."""

    def __init__(self, binary):
        self._binary = binary
        self._dir = None
        self._proc = None
        self._wfd = None
        self._rfd = None
        self._buf = bytearray()
        self._seq = 0
        self._sid = None
        self._run_id = 0
        atexit.register(self.close)

    def _start(self):
        self._dir = tempfile.mkdtemp(prefix="pmm-chrome-")
        c_in_r, p_in_w = os.pipe()
        p_out_r, c_out_w = os.pipe()

        def setup_fds():
            t_in = os.dup(c_in_r)
            t_out = os.dup(c_out_w)
            while t_in in (3, 4):
                t_in = os.dup(t_in)
            while t_out in (3, 4):
                t_out = os.dup(t_out)
            os.dup2(t_in, 3)
            os.dup2(t_out, 4)
            os.set_inheritable(3, True)
            os.set_inheritable(4, True)
            os.closerange(5, 1024)

        command = [
            self._binary,
            "--headless=new",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-gpu",
            "--disable-extensions",
            "--disable-background-networking",
            "--disable-component-update",
            "--disable-default-apps",
            "--disable-sync",
            "--no-pings",
            "--no-proxy-server",
            # Nothing can resolve, so nothing can be fetched; the page is a local file.
            "--host-resolver-rules=MAP * ~NOTFOUND",
            "--mute-audio",
            f"--user-data-dir={os.path.join(self._dir, 'profile')}",
            "--window-size=900,1400",
            "--remote-debugging-pipe",
            "about:blank",
        ]
        environment = {"HOME": self._dir, "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        self._proc = subprocess.Popen(
            command,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=False,
            preexec_fn=setup_fds,
        )
        os.close(c_in_r)
        os.close(c_out_w)
        self._wfd = p_in_w
        self._rfd = p_out_r
        self._buf.clear()
        self._seq = 0
        deadline = time.monotonic() + 30.0
        target = self._call("Target.createTarget", {"url": "about:blank"}, deadline=deadline)
        attached = self._call(
            "Target.attachToTarget",
            {"targetId": target["targetId"], "flatten": True},
            deadline=deadline,
        )
        self._sid = attached["sessionId"]
        self._call("Page.enable", session_id=self._sid, deadline=deadline)
        self._call("Runtime.enable", session_id=self._sid, deadline=deadline)
        self._call(
            "Runtime.addBinding", {"name": "__pmmReport"}, session_id=self._sid, deadline=deadline
        )

    def _send(self, method, params=None, session_id=None):
        self._seq += 1
        message = {"id": self._seq, "method": method, "params": params or {}}
        if session_id is not None:
            message["sessionId"] = session_id
        payload = json.dumps(message).encode("utf-8") + b"\x00"
        view = memoryview(payload)
        written = 0
        while written < len(payload):
            written += os.write(self._wfd, view[written:])
        return self._seq

    def _recv(self, deadline):
        while True:
            nul = self._buf.find(0)
            if nul >= 0:
                raw = bytes(self._buf[:nul])
                del self._buf[: nul + 1]
                return json.loads(raw)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Headless Chrome did not finish the view scenario")
            ready, _, _ = select.select([self._rfd], [], [], remaining)
            if not ready:
                raise TimeoutError("Headless Chrome did not finish the view scenario")
            chunk = os.read(self._rfd, 65536)
            if not chunk:
                raise EOFError("Headless Chrome pipe closed")
            self._buf.extend(chunk)

    def _call(self, method, params=None, *, session_id=None, deadline, on_event=None):
        mid = self._send(method, params, session_id=session_id)
        while True:
            msg = self._recv(deadline)
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(msg["error"])
                return msg.get("result", {})
            if on_event is not None:
                on_event(msg)

    def run_page(self, path, *, browser_tz=None, timeout=180.0):
        if self._proc is None or self._proc.poll() is not None:
            self.close()
            self._start()
        deadline = time.monotonic() + timeout
        self._run_id += 1
        report_payload = []

        def on_event(msg):
            if msg.get("sessionId") != self._sid:
                return
            method = msg.get("method")
            if (
                method == "Runtime.bindingCalled"
                and msg.get("params", {}).get("name") == "__pmmReport"
            ):
                report_payload.append(msg["params"]["payload"])
            elif method == "Page.javascriptDialogOpening":
                # Dismiss unexpected dialogs so a view test cannot hang until timeout.
                self._send("Page.handleJavaScriptDialog", {"accept": False}, session_id=self._sid)

        self._call(
            "Emulation.setTimezoneOverride",
            {"timezoneId": browser_tz or ""},
            session_id=self._sid,
            deadline=deadline,
            on_event=on_event,
        )
        # Clear any stale pending reports from a prior navigation before loading.
        report_payload.clear()
        self._call(
            "Page.navigate",
            {"url": f"{path.as_uri()}?run={self._run_id}"},
            session_id=self._sid,
            deadline=deadline,
            on_event=on_event,
        )
        self._call(
            "Emulation.setVirtualTimePolicy",
            {"policy": "pauseIfNetworkFetchesPending", "budget": 60000},
            session_id=self._sid,
            deadline=deadline,
            on_event=on_event,
        )
        while not report_payload:
            on_event(self._recv(deadline))
        return json.loads(report_payload[-1])

    def close(self):
        proc, self._proc = self._proc, None
        wfd, self._wfd = self._wfd, None
        rfd, self._rfd = self._rfd, None
        self._sid = None
        if proc is not None:
            with suppress(OSError):
                proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                with suppress(OSError):
                    proc.kill()
                with suppress(OSError, subprocess.TimeoutExpired):
                    proc.wait(timeout=2)
        for fd in (wfd, rfd):
            if fd is not None:
                with suppress(OSError):
                    os.close(fd)
        directory, self._dir = self._dir, None
        if directory is not None:
            shutil.rmtree(directory, ignore_errors=True)


_PERSISTENT_CHROME: _PersistentChrome | None = None


def _run_view_oneshot(tmp_path, path, *, browser_tz=None):
    command = [
        CHROME,
        "--headless=new",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-gpu",
        "--disable-extensions",
        "--disable-background-networking",
        "--disable-component-update",
        "--disable-default-apps",
        "--disable-sync",
        "--no-pings",
        "--no-proxy-server",
        # Nothing can resolve, so nothing can be fetched; the page is a local file.
        "--host-resolver-rules=MAP * ~NOTFOUND",
        "--mute-audio",
        f"--user-data-dir={tmp_path / 'chrome-profile'}",
        "--window-size=900,1400",
        # Timers run on virtual time, so scenarios do not depend on machine load.
        "--virtual-time-budget=60000",
        "--dump-dom",
        path.as_uri(),
    ]
    # Popen because conftest forbids general subprocess.run network helpers. The
    # browser gets a private home and no inherited environment.
    environment = {"HOME": str(tmp_path), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    if browser_tz is not None:
        environment["TZ"] = browser_tz
    with subprocess.Popen(
        command,
        env=environment,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    ) as process:
        try:
            stdout, _ = process.communicate(timeout=180)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            pytest.fail("Headless Chrome did not finish the view scenario", pytrace=False)
    match = re.search(r'<pre id="report">(.*?)</pre>', stdout, re.S)
    assert match and match.group(1), f"no scenario report (Chrome exit {process.returncode})"
    return json.loads(html.unescape(match.group(1)))


def tool_result(result):
    """A CallToolResult as the host forwards it to the view."""
    return result.model_dump(mode="json", by_alias=True, exclude_none=True)


def run_view(
    tmp_path,
    name,
    result,
    scenario,
    *,
    arguments=None,
    tools=None,
    capabilities=None,
    refuse=(),
    host_context=None,
    browser_tz=None,
):
    """Run scenario (the body of an async JavaScript function of t) and return its report.

    tools maps tool names to results (a list is answered in order; {"error": ...} is
    answered as a JSON-RPC error and {"unanswered": True} not at all); refuse lists
    host request methods that the host answers with an error. host_context replaces the
    host context's keys (None drops one), and browser_tz is the browser's own TZ.
    """
    context = {**HOST_CONTEXT, **(host_context or {})}
    config = {
        "view": mcp_apps.view_html(name),
        "result": result,
        "arguments": arguments or {},
        "tools": tools or {},
        "capabilities": HOST_CAPABILITIES if capabilities is None else capabilities,
        "refuse": list(refuse),
        "hostContext": {key: value for key, value in context.items() if value is not None},
    }
    head, tail = _PAGE.split("@SCENARIO@")
    page = head.replace("@CONFIG@", json.dumps(config).replace("<", "\\u003c")) + scenario + tail
    path = tmp_path / "host.html"
    path.write_text(page, encoding="utf-8")
    report = None
    if os.name == "posix" and CHROME is not None:
        global _PERSISTENT_CHROME
        if _PERSISTENT_CHROME is None:
            _PERSISTENT_CHROME = _PersistentChrome(CHROME)
        try:
            report = _PERSISTENT_CHROME.run_page(path, browser_tz=browser_tz)
        except RuntimeError:
            # e.g., POSIX TZ string rejected by Emulation.setTimezoneOverride
            report = _run_view_oneshot(tmp_path, path, browser_tz=browser_tz)
        except TimeoutError:
            _PERSISTENT_CHROME.close()
            pytest.fail("Headless Chrome did not finish the view scenario", pytrace=False)
        except (OSError, EOFError):
            _PERSISTENT_CHROME.close()
            report = _run_view_oneshot(tmp_path, path, browser_tz=browser_tz)
    else:
        report = _run_view_oneshot(tmp_path, path, browser_tz=browser_tz)
    assert report["ok"], report["error"]
    return report


def requests(report, method):
    return [message for message in report["log"] if message.get("method") == method]
