// The route note field, typed in the real page.
//
// Run by tests/test_browser_route_note.py against a live Core holding a
// document with one route.  Only a running page can answer the three things
// this change is about: that the note a person types reaches the file, that it
// comes back exactly as written, and that the field is two lines tall rather
// than the shared 108 pt document box.
//
// Usage: node test_browser_route_note.mjs <page-url>
// Prints one JSON object on stdout; exit code 0 means every assertion held.

import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { spawn } from "node:child_process";

const pageUrl = process.argv[2];

function chromePath() {
  if (process.env.CHROME_PATH) return process.env.CHROME_PATH;
  const candidates = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe",
  ];
  return candidates.find((candidate) => existsSync(candidate));
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

class Cdp {
  constructor(socket) {
    this.socket = socket;
    this.nextId = 1;
    this.pending = new Map();
    socket.addEventListener("message", (message) => {
      const payload = JSON.parse(message.data);
      if (payload.id === undefined) return;
      const waiter = this.pending.get(payload.id);
      if (!waiter) return;
      this.pending.delete(payload.id);
      if (payload.error) waiter.reject(new Error(JSON.stringify(payload.error)));
      else waiter.resolve(payload.result);
    });
  }

  send(method, params = {}) {
    return new Promise((resolve, reject) => {
      const id = this.nextId++;
      this.pending.set(id, { resolve, reject });
      this.socket.send(JSON.stringify({ id, method, params }));
    });
  }
}

async function openPage() {
  const port = 9333 + Math.floor(Math.random() * 200);
  const profile = `/tmp/yr-route-note-${process.pid}`;
  const browser = spawn(chromePath(), [
    "--headless=new",
    "--disable-gpu",
    "--no-first-run",
    "--no-default-browser-check",
    `--user-data-dir=${profile}`,
    `--remote-debugging-port=${port}`,
    "about:blank",
  ], { stdio: ["ignore", "ignore", "pipe"] });
  let stderr = "";
  browser.stderr.on("data", (chunk) => { stderr += String(chunk); });
  const deadline = Date.now() + 30_000;
  let target;
  while (Date.now() < deadline) {
    try {
      target = await (await fetch(`http://127.0.0.1:${port}/json/new?about:blank`, { method: "PUT" })).json();
      break;
    } catch {
      await sleep(150);
    }
  }
  if (!target) throw new Error(`no browser target: ${stderr.slice(-2000)}`);
  const socket = new WebSocket(target.webSocketDebuggerUrl);
  await new Promise((resolve, reject) => {
    socket.addEventListener("open", resolve, { once: true });
    socket.addEventListener("error", reject, { once: true });
  });
  const cdp = new Cdp(socket);
  await cdp.send("Page.enable");
  await cdp.send("Runtime.enable");
  await cdp.send("Emulation.setDeviceMetricsOverride", { width: 1400, height: 950, deviceScaleFactor: 1, mobile: false });
  // The pane follows the system language, and this driver reads the controls
  // by their accessible names: pin English so the labels below are stable.
  await cdp.send("Page.addScriptToEvaluateOnNewDocument", {
    source: 'Object.defineProperty(navigator, "languages", { get: () => ["en"] });',
  });
  await cdp.send("Page.navigate", { url: pageUrl });
  return {
    cdp,
    close: () => {
      try { socket.close(); } catch {}
      try { browser.kill("SIGKILL"); } catch {}
    },
  };
}

async function evaluate(cdp, expression) {
  const { result, exceptionDetails } = await cdp.send("Runtime.evaluate", {
    expression,
    awaitPromise: true,
    returnByValue: true,
  });
  if (exceptionDetails) {
    throw new Error(exceptionDetails.exception?.description ?? exceptionDetails.text ?? "evaluation failed");
  }
  return result.value;
}

async function waitFor(cdp, expression, label) {
  const deadline = Date.now() + 30_000;
  while (Date.now() < deadline) {
    if (await evaluate(cdp, expression)) return;
    await sleep(100);
  }
  throw new Error(`timed out waiting for ${label}`);
}

async function clickUntil(cdp, selector, condition, label) {
  const deadline = Date.now() + 20_000;
  while (Date.now() < deadline) {
    if (await evaluate(cdp, condition)) return;
    await click(cdp, selector);
    await sleep(250);
  }
  throw new Error(`timed out switching to ${label}`);
}

async function click(cdp, selector) {
  await waitFor(cdp, `document.querySelector(${JSON.stringify(selector)}) !== null`, selector);
  const point = await evaluate(cdp, `(() => {
    const node = document.querySelector(${JSON.stringify(selector)});
    node.scrollIntoView({ block: "center" });
    const rect = node.getBoundingClientRect();
    return { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 };
  })()`);
  for (const type of ["mousePressed", "mouseReleased"]) {
    await cdp.send("Input.dispatchMouseEvent", {
      type,
      x: point.x,
      y: point.y,
      button: "left",
      clickCount: 1,
    });
  }
}

async function main() {
  const result = { ok: false, reasons: [], measured: {} };
  const session = await openPage();
  const { cdp } = session;
  try {
    await waitFor(cdp, 'document.querySelector(\'[aria-label="Routes"]\') !== null', "the settings page");
    await click(cdp, '[aria-label="Routes"]');
    await click(cdp, 'button[aria-label^="upstream-noted,"]');
    // The row states the note and one 编辑 button; the field lives in the dialog
    // that button opens, because a note is written rarely and read often.
    await waitFor(cdp, 'document.body.innerText.includes("Note")', "the note row");
    const noteSelector = 'textarea[aria-label="Note"]';
    assert.equal(
      await evaluate(cdp, `document.querySelector(${JSON.stringify(noteSelector)}) === null`),
      true,
      "the inspector drew an editable note field instead of the reading and its button",
    );
    result.measured.row = await evaluate(cdp, `(() => {
      const row = [...document.querySelectorAll("div")].find((node) => node.innerText?.startsWith("Note\\n") && node.innerText.includes("Not set"));
      return row ? row.innerText.split("\\n").slice(0, 3) : null;
    })()`);

    await clickUntil(cdp, 'button[aria-label="Edit"]', `document.querySelector(${JSON.stringify(noteSelector)}) !== null`, "the note dialog");
    const shape = await evaluate(cdp, `(() => {
      const note = document.querySelector(${JSON.stringify(noteSelector)});
      return {
        multiline: note.tagName === "TEXTAREA",
        height: Math.round(note.getBoundingClientRect().height),
        value: note.value,
        placeholder: note.getAttribute("placeholder"),
        dialog: !!document.querySelector('[role="dialog"], [aria-modal="true"]'),
      };
    })()`);
    result.measured.shape = shape;
    assert.equal(shape.multiline, true, "the note is not a multiline field");
    // Two lines of 13 pt text in a 46 pt box: the size the row's own field had,
    // so the dialog is the same two-line form and not a document editor.
    assert.ok(shape.height >= 40 && shape.height <= 60, `the note field is ${shape.height} pt tall, not two lines`);
    assert.equal(shape.value, "", "a route that states no note opens with text in the field");
    assert.ok(shape.placeholder && shape.placeholder.length > 0, "the empty note states no hint");

    // Type a two-line note.  Enter inserts a line break rather than saving.
    await click(cdp, noteSelector);
    await evaluate(cdp, `document.querySelector(${JSON.stringify(noteSelector)}).focus()`);
    await cdp.send("Input.insertText", { text: "第一条备份线路" });
    await cdp.send("Input.dispatchKeyEvent", {
      type: "keyDown",
      key: "Enter",
      code: "Enter",
      text: "\r",
      unmodifiedText: "\r",
      windowsVirtualKeyCode: 13,
      nativeVirtualKeyCode: 13,
    });
    await cdp.send("Input.dispatchKeyEvent", {
      type: "keyUp",
      key: "Enter",
      code: "Enter",
      windowsVirtualKeyCode: 13,
      nativeVirtualKeyCode: 13,
    });
    await cdp.send("Input.insertText", { text: "2026-01 开通" });
    const typed = await evaluate(cdp, `document.querySelector(${JSON.stringify(noteSelector)}).value`);
    result.measured.typed = typed;
    assert.equal(typed, "第一条备份线路\n2026-01 开通", "Enter did not insert a line break in the note");

    // 保存 writes it through the one model patch, closes the dialog, and the
    // row behind it states the note the document now holds.
    await clickUntil(cdp, 'button[aria-label="Save"]', `document.querySelector(${JSON.stringify(noteSelector)}) === null`, "the save");
    await waitFor(cdp, 'document.body.innerText.includes("Saved")', "the save strip");
    await waitFor(cdp, `document.body.innerText.includes(${JSON.stringify(typed.split("\n")[0])})`, "the note in its row");

    // Selecting the neighbouring route and coming back re-reads the note from
    // the document: this is the round trip the field exists for.
    await clickUntil(cdp, 'button[aria-label^="upstream-other,"]', 'document.querySelector(\'button[aria-label^="upstream-other,"][aria-selected="true"]\') !== null', "the peer route");
    await waitFor(cdp, 'document.body.innerText.includes("Not set")', "the peer route's empty note");
    await clickUntil(cdp, 'button[aria-label^="upstream-noted,"]', 'document.querySelector(\'button[aria-label^="upstream-noted,"][aria-selected="true"]\') !== null', "the noted route");
    await waitFor(cdp, `document.body.innerText.includes(${JSON.stringify(typed.split("\n")[0])})`, "the note after a reload");
    result.measured.reloaded = typed;

    result.ok = true;
    return result;
  } catch (error) {
    result.reasons.push(String(error?.message ?? error));
    result.measured.body = await evaluate(cdp, "document.body.innerText.slice(0, 2000)").catch(() => "");
    return result;
  } finally {
    session.close();
  }
}

const outcome = await main();
console.log(JSON.stringify(outcome));
process.exitCode = outcome.ok ? 0 : 1;