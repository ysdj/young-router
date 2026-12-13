import { spawn } from "node:child_process";
import { once } from "node:events";
import { existsSync } from "node:fs";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";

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

export async function launchChrome(port, extraArgs = []) {
  const chrome = chromePath();
  if (!chrome) throw new Error("no Chrome or Chromium binary found (set CHROME_PATH)");
  // The Python runner owns the profile across timeouts. Standalone runs own theirs.
  const profile = process.env.YR_TEST_CHROME_PROFILE ?? await mkdtemp(path.join(tmpdir(), "yr-page-test-"));
  const browser = spawn(chrome, [
    "--headless=new",
    // A disposable profile must never ask to create or unlock a macOS keychain.
    ...(process.platform === "darwin" ? ["--use-mock-keychain"] : []),
    `--remote-debugging-port=${port}`,
    `--user-data-dir=${profile}`,
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-gpu",
    "--disable-extensions",
    ...extraArgs,
    "about:blank",
  ], { stdio: ["ignore", "ignore", "pipe"] });
  let stderr = "";
  browser.stderr.on("data", (chunk) => { stderr = (stderr + chunk).slice(-2000); });
  const cleanup = async () => {
    if (!process.env.YR_TEST_CHROME_PROFILE) await rm(profile, { recursive: true, force: true });
  };
  try {
    await once(browser, "spawn");
  } catch (error) {
    await cleanup();
    throw error;
  }
  return {
    get stderr() { return stderr; },
    async close() {
      if (browser.exitCode === null && browser.signalCode === null) {
        const exited = once(browser, "exit");
        browser.kill("SIGTERM");
        await exited;
      }
      await cleanup();
    },
  };
}
