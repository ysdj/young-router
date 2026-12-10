#!/usr/bin/env node
// The sign-in window must read the token its station's page sends.
//
// Measured on flux-code.cc (a sub2api fork, 2026-12-09): opening the window on
// a saved session primed `user.token` with that session's expired token.  The
// console renewed itself behind the window — sub2api writes the new pair to
// `auth_token`/`refresh_token` and never touches `user` — so the page was
// signed in and live while every probe offered the primed, expired copy.  The
// station answered 401, the window kept saying "Waiting for sign-in…", and the
// sign-in it had already performed was never seen.
//
// These are the two scripts the macOS host embeds, run against the storage such
// a page leaves behind: the watcher's fingerprint and the probe's capture must
// both name the key the station's own page writes, in that family's order.

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";

const root = dirname(dirname(fileURLToPath(import.meta.url)));
const leaf = readFileSync(join(root, "rn/apps/macos/src/native/macos/AppKitNativeLeaf.swift"), "utf8");
const windowsLeaf = readFileSync(join(root, "rn/apps/windows/src/native/windows/WindowsRelayLogin.cpp"), "utf8");

function swiftScript(name) {
  const match = leaf.match(new RegExp(`private static let ${name} = """\\n([^]*?)\\n    """`));
  assert.ok(match, `${name} is missing from the macOS leaf`);
  return match[1];
}

const tokenRead = swiftScript("sessionTokenReadScript");
const loginState = swiftScript("loginStateScript");
const captureSource = (() => {
  const body = leaf.split("private func captureBrowserCredentials(")[1];
  const match = body.match(/let script = """\n([^]*?)\n        """/);
  assert.ok(match, "the probe's capture script is missing from the macOS leaf");
  return match[1];
})();

// The family orders the host itself states.  Read from the leaf so a key list
// that changes without this test is a failure rather than a silent divergence.
const keys = (() => {
  const body = leaf.split("private var sessionTokenKeys: [String] {")[1].split("/// `sessionTokenReadScript`")[0];
  const order = (match) => {
    assert.ok(match, "the family's key order is missing from sessionTokenKeys");
    return match[1].split(",").map((entry) => entry.trim().replace(/^"|"$/g, ""));
  };
  return {
    sub2api: order(body.match(/case "sub2api": return \[([^\]]*)\]/)),
    newapi: order(body.match(/default: return \[([^\]]*)\]/)),
  };
})();

assert.deepEqual(keys.newapi, ["user.token", "auth_token", "access_token"]);
assert.deepEqual(keys.sub2api, ["auth_token", "access_token", "user.token"]);

function tokenReadScript(family) {
  const order = keys[family].map((key) => JSON.stringify(key)).join(", ");
  return tokenRead.replace("__YOUNG_ROUTER_TOKEN_KEYS__", `[${order}]`);
}

function evaluate(expression, storage) {
  const localStorage = {
    getItem: (key) => (Object.prototype.hasOwnProperty.call(storage, key) ? storage[key] : null),
  };
  const sandbox = {
    window: { localStorage, location: { pathname: "/dashboard", search: "" } },
    localStorage,
    sessionStorage: { getItem: () => null },
    document: { querySelector: () => null },
  };
  const names = Object.keys(sandbox);
  const values = names.map((name) => sandbox[name]);
  return Function(...names, `return ${expression};`)(...values);
}

function fingerprint(family, storage) {
  const script = loginState.replace("__YOUNG_ROUTER_TOKEN_READ__", tokenReadScript(family));
  return evaluate(script, storage);
}

function capture(family, storage) {
  const script = captureSource
    .replace("\\(sessionTokenRead())", tokenReadScript(family))
    .replace("\\(passwordExpression)", "''");
  return evaluate(script, storage);
}

// A sub2api console: the primed `user` record is stale, the page's own pair is
// the session it is actually using.
const sub2apiStorage = {
  auth_token: "fresh-sub2api-token-aaaaaaaa",
  refresh_token: "fresh-sub2api-refresh",
  auth_user: JSON.stringify({ id: 272, username: "person@example.com" }),
  user: JSON.stringify({ id: 272, token: "expired-primed-token-bbbbbbbb" }),
};
const sub2apiWatch = fingerprint("sub2api", sub2apiStorage);
assert.equal(sub2apiWatch.token, `28:${"a".repeat(8)}`, "the watcher must fingerprint the page's auth_token");
assert.equal(sub2apiWatch.form, false);
const sub2apiCapture = capture("sub2api", sub2apiStorage);
assert.equal(sub2apiCapture.accessToken, "fresh-sub2api-token-aaaaaaaa");
assert.equal(sub2apiCapture.refreshToken, "fresh-sub2api-refresh");
assert.equal(sub2apiCapture.userID, "272");

// A New API fork: the token lives in its `user` record, and a primed
// `auth_token` is the stale copy.
const newapiStorage = {
  auth_token: "expired-primed-token-cccccccc",
  user: JSON.stringify({ id: 7, token: "fresh-newapi-token-dddddddd", username: "person" }),
};
const newapiWatch = fingerprint("newapi", newapiStorage);
assert.equal(newapiWatch.token, `27:${"d".repeat(8)}`, "the watcher must fingerprint the page's user.token");
const newapiCapture = capture("newapi", newapiStorage);
assert.equal(newapiCapture.accessToken, "fresh-newapi-token-dddddddd");
assert.equal(newapiCapture.userID, "7");

// Neither record: still the sign-in form, no fingerprint to spend a probe on.
assert.equal(fingerprint("sub2api", {}).token, "");
assert.equal(capture("sub2api", {}).accessToken, "");

// The account id is only accepted in the form a station compares it in.
assert.equal(capture("sub2api", { auth_token: "t", auth_user: JSON.stringify({ id: "x272" }) }).userID, "");
assert.equal(capture("sub2api", { auth_token: "t", user: JSON.stringify({ id: 272 }) }).userID, "272");

// A console that keeps its session in memory (measured on ai.api-server.cc,
// 2026-12-09) writes none of those keys: the sign-in answer carries
// `access_token` in its body, the page keeps it in a variable, and every read
// travels as `Authorization: Bearer <token>`.  Storage is empty on a page that
// is signed in and live, so the credential has to come from the request the
// page itself sent -- in both native hosts, or the window waits for ever on the
// host the person is not using.
const authorizationWatch = swiftScript("authorizationWatchScript");
for (const [host, source] of [
  ["macos", authorizationWatch],
  ["windows", windowsLeaf],
]) {
  assert.ok(
    /setRequestHeader = function \(name, value\)/.test(source),
    `${host} does not observe XMLHttpRequest authorization`
  );
  assert.ok(/window\.fetch = function/.test(source), `${host} does not observe fetch authorization`);
  assert.ok(source.includes("match[1]"), `${host} does not read the token out of the header`);
}
// Escaping is per host and does not survive a copy between them: the macOS
// leaf is a Swift multiline literal, so its `\s` is what makes a JavaScript
// `\s`, while the Windows leaf is a raw literal where `\s` *is* the regex.
// Getting this backwards matches no header at all, which is silently identical
// to a page that never sends one.
assert.ok(
  authorizationWatch.includes("/^Bearer\\\\s+(\\\\S+)$/i"),
  "the macOS watcher must escape its regex for the Swift literal"
);
assert.ok(
  windowsLeaf.includes("/^Bearer\\s+(\\S+)$/i"),
  "the Windows watcher must not escape its regex, which is a raw literal"
);
// The observation must reach the probe, not just the page: the macOS host files
// it per origin and offers it first, and the Windows host does the same with the
// token its message carries.
assert.ok(
  leaf.includes('let observedToken = sessionAuthorization[originURL.host?.lowercased() ?? ""] ?? ""'),
  "the macOS probe does not offer the observed token"
);
assert.ok(
  windowsLeaf.includes("auto probe_access = state->observed_authorization ? state->observed_authorization : access_token;"),
  "the Windows probe does not offer the observed token"
);
// And the watcher that decides when to probe must count it: a fingerprint read
// from storage alone stays empty on such a page, so a signed-in console would
// never spend a probe.
assert.ok(
  leaf.includes('observed.isEmpty ? "" : "\\(observed.count):\\(observed.suffix(8))"'),
  "the macOS login watcher ignores the observed token"
);

console.log("relay login session keys: ok");