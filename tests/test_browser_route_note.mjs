// The route note window, typed in the real page.
//
// Run by tests/test_browser_route_note.py against a live Core holding a
// document with one route.  Only a running page can answer the things this
// change is about: that 编辑 presents the note's own child surface (the page's
// layer, a real window on the native hosts) rather than a field or a card in
// the inspector, that the note a person types reaches the file, and that it
// comes back exactly as written.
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
    // The inspector states the note and one 编辑 button.  The button presents a
    // child surface; it must not turn the row into a field.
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

    // 编辑 presents the note's own child surface.  The page draws it as a layer
    // with a real title bar over the page, which is this host's form of the
    // child window the native hosts open.
    await clickUntil(cdp, 'button[aria-label="Edit"]', `document.querySelector(${JSON.stringify(noteSelector)}) !== null`, "the note window");
    const shape = await evaluate(cdp, `(() => {
      const note = document.querySelector(${JSON.stringify(noteSelector)});
      const layer = note.closest('[role="dialog"]');
      return {
        multiline: note.tagName === "TEXTAREA",
        height: Math.round(note.getBoundingClientRect().height),
        value: note.value,
        placeholder: note.getAttribute("placeholder"),
        // The note is a window of its own: a titled layer over the page, with
        // the inspector behind it still mounted and unchanged.
        childWindow: !!layer && layer.getAttribute("aria-modal") === "true",
        title: layer ? layer.getAttribute("aria-label") : null,
        // The inspector still states its row behind the layer: the edit did
        // not move the field into the pane.
        inspectorField: !!document.querySelector('textarea[aria-label="Note"]')
          && !!layer && !layer.contains(document.querySelector('textarea[aria-label="Note"]')),
      };
    })()`);
    assert.equal(shape.childWindow, true, "editing the note did not present a child surface");
    assert.equal(shape.title, "Route Note", "the note window is not titled for the note");
    assert.equal(shape.inspectorField, false, "the note field was drawn in the inspector, not in the note window");
    assert.equal(shape.multiline, true, "the note is not a multiline field");
    assert.ok(shape.height >= 100, `the note field is ${shape.height} pt tall, not a note's text area`);
    assert.equal(shape.value, "", "a route that states no note opens with text in the field");
    assert.ok(shape.placeholder && shape.placeholder.length > 0, "the empty note states no hint");

    // The label, the field and the tip are one column: `NativeFormRow` puts the
    // label above the control, so a tip indented to a settings row's *value*
    // column would start to the right of the box it describes and read as
    // someone else's sentence.  Measured, not read from the source: the bug was
    // a style value and only a laid-out row can answer where it landed.
    const column = await evaluate(cdp, `(() => {
      const layer = document.querySelector('[role="dialog"]');
      const frame = layer.getBoundingClientRect();
      const field = document.querySelector(${JSON.stringify(noteSelector)}).getBoundingClientRect();
      const tip = [...layer.querySelectorAll("*")].find((node) => node.children.length === 0 && /Stored with the route in config/.test(node.textContent || ""));
      const at = (node) => node === undefined || node === null ? null : Math.round(node.getBoundingClientRect().left - frame.left);
      return { field: Math.round(field.left - frame.left), tip: at(tip), tipTop: tip ? Math.round(tip.getBoundingClientRect().top - frame.top) : null };
    })()`);
    result.measured.column = column;
    // Within a point: the tip is a plain block and the box carries a 1 pt
    // border, so their edges differ by that border and nothing else.  The bug
    // this catches indents the tip by the settings grid's label column — tens
    // of points, not one.
    assert.ok(
      Math.abs(column.tip - column.field) <= 2,
      `the note's tip starts at ${column.tip}, the box it describes at ${column.field}: it is indented to a settings row's value column, which this stacked row does not have`,
    );
    assert.ok(column.tipTop !== null && column.tipTop > 0, "the note states no tip under its field");

    // The field is the window's elbow room: the height left after the label,
    // the tip and the footer goes to the box, so the window has no band of
    // empty surface above its buttons.
    const frameBox = await evaluate(cdp, `(() => {
      const layer = document.querySelector('[role="dialog"]');
      const frame = layer.getBoundingClientRect();
      const field = document.querySelector(${JSON.stringify(noteSelector)}).getBoundingClientRect();
      return { frame: { w: Math.round(frame.width), h: Math.round(frame.height) }, field: { w: Math.round(field.width), h: Math.round(field.height) } };
    })()`);
    result.measured.frameBox = frameBox;
    assert.ok(
      frameBox.field.h >= 120,
      `the note box is ${frameBox.field.h} pt tall in a ${frameBox.frame.h} pt window: the leftover room is a band of empty surface, not the box`,
    );
    result.measured.shape = shape;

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

    // 保存并关闭 writes it through the one model patch, closes the note
    // window, and the row behind it states the note the document now holds.
    await clickUntil(cdp, 'button[aria-label="Save and Close"]', `document.querySelector(${JSON.stringify(noteSelector)}) === null`, "the save");
    await waitFor(cdp, 'document.body.innerText.includes("Saved")', "the save strip");
    await waitFor(cdp, `document.body.innerText.includes(${JSON.stringify(typed.split("\n")[0])})`, "the note in its row");

    // Selecting the neighbouring route and coming back re-reads the note from
    // the document: this is the round trip the window exists for.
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