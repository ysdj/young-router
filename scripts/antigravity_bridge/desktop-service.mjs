#!/usr/bin/env node
// Start, inspect, and stop the owned loopback service. Processes are only
// signalled through the state file written by this script, never by port guess.
import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import { randomBytes, randomUUID } from 'node:crypto';
import { spawn } from 'node:child_process';
import { createRequire } from 'node:module';
import { fileURLToPath, pathToFileURL } from 'node:url';

const SELF = fileURLToPath(import.meta.url);
const ROOT = path.resolve(path.dirname(SELF), '..');
const require = createRequire(import.meta.url);
const SERVICE_NAME = 'antigravity-model-proxy';
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

function parseArgs(args) {
  const options = {
    command: args[0] || 'status',
    port: 50999,
    dataDirectory: path.join(os.homedir(), '.gemini', 'antigravity'),
  };
  if (!['start', 'stop', 'status', 'run'].includes(options.command)) throw new Error('Use start, stop, status or run');
  for (let index = 1; index < args.length; index += 1) {
    const flag = args[index];
    if ((flag === '--port' || flag === '--data-dir') && args[index + 1]) {
      index += 1;
      if (flag === '--port') options.port = Number(args[index]);
      else options.dataDirectory = path.resolve(args[index]);
    } else {
      throw new Error(`Unknown or incomplete option: ${flag}`);
    }
  }
  if (!Number.isInteger(options.port) || options.port < 1 || options.port > 65535) throw new Error('Port must be 1-65535');
  return options;
}

function files(options) {
  const directory = path.join(options.dataDirectory, '.ide-proxy');
  for (const target of [options.dataDirectory, directory]) {
    if (fs.existsSync(target) && fs.lstatSync(target).isSymbolicLink()) throw new Error(`Refusing linked service directory: ${target}`);
  }
  return {
    directory,
    state: path.join(directory, 'state.json'),
    log: path.join(directory, 'service.log'),
    runLock: path.join(directory, 'run.lock'),
    startLock: path.join(directory, 'start.lock'),
  };
}

function readState(options) {
  const { state } = files(options);
  try {
    if (fs.lstatSync(state).isSymbolicLink() || fs.statSync(state).size > 8192) throw new Error('Invalid service state');
    const value = JSON.parse(fs.readFileSync(state, 'utf8'));
    if (value?.version !== 1 || !/^[a-f0-9]{64}$/.test(value.token) || !/^[a-f0-9-]{36}$/.test(value.instance)
      || !Number.isInteger(value.port) || value.port < 1 || value.port > 65535
      || !Number.isInteger(value.pid) || value.pid < 1) throw new Error('Invalid service state');
    return value;
  } catch (error) {
    if (error.code === 'ENOENT') return undefined;
    throw error;
  }
}

function processAlive(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    return error.code !== 'ESRCH';
  }
}

function request(state, route, method = 'GET') {
  return new Promise(resolve => {
    const req = http.request({
      hostname: '127.0.0.1',
      port: state.port,
      path: `/_addon/${route}`,
      method,
      headers: { authorization: `Bearer ${state.token}` },
      timeout: 1000,
    }, response => {
      let text = '';
      response.setEncoding('utf8');
      response.on('data', chunk => { text += chunk; if (text.length > 8192) req.destroy(); });
      response.on('end', () => {
        try { resolve(response.statusCode === 200 ? JSON.parse(text) : null); } catch { resolve(null); }
      });
      response.on('error', () => resolve(null));
    });
    req.on('timeout', () => req.destroy());
    req.on('error', () => resolve(null));
    req.end();
  });
}

async function health(state) {
  if (!state) return false;
  const value = await request(state, 'health');
  return value?.service === SERVICE_NAME && value.instance === state.instance
    && value.pid === state.pid && value.port === state.port;
}

function portReachable(port) {
  return new Promise(resolve => {
    const req = http.request({
      hostname: '127.0.0.1',
      port,
      path: '/_addon/health',
      method: 'GET',
      timeout: 1000,
    }, response => {
      response.resume();
      resolve(true);
    });
    req.on('timeout', () => req.destroy());
    req.on('error', () => resolve(false));
    req.end();
  });
}

function description(state) {
  return { status: 'running', endpoint: `http://127.0.0.1:${state.port}`, port: state.port, pid: state.pid };
}

function acquire(filename, { staleAfterMs = 0 } = {}) {
  fs.mkdirSync(path.dirname(filename), { recursive: true, mode: 0o700 });
  try {
    fs.writeFileSync(filename, String(process.pid), { flag: 'wx', mode: 0o600 });
  } catch (error) {
    if (error.code !== 'EEXIST') throw error;
    const pid = Number(fs.readFileSync(filename, 'utf8'));
    const age = Date.now() - fs.statSync(filename).mtimeMs;
    if (Number.isInteger(pid) && pid > 0 && processAlive(pid)
      && (!staleAfterMs || age < staleAfterMs)) {
      throw new Error('Another service operation is in progress');
    }
    fs.rmSync(filename, { force: true });
    fs.writeFileSync(filename, String(process.pid), { flag: 'wx', mode: 0o600 });
  }
  return () => {
    try {
      if (fs.readFileSync(filename, 'utf8') === String(process.pid)) fs.rmSync(filename, { force: true });
    } catch {
      // A lock removed by the next start is already released.
    }
  };
}

async function run(options, release) {
  const current = readState(options);
  if (await health(current)) throw new Error('An owned service already runs for this data directory');
  const { startStandaloneService } = require(path.join(ROOT, 'dist', 'standaloneService.js'));
  const location = files(options);
  fs.mkdirSync(location.directory, { recursive: true, mode: 0o700 });
  const state = {
    version: 1,
    pid: process.pid,
    port: options.port,
    token: randomBytes(32).toString('hex'),
    instance: randomUUID(),
  };
  const cleanup = () => {
    try {
      if (readState(options)?.instance === state.instance) fs.rmSync(location.state, { force: true });
    } finally {
      release();
    }
  };
  let running;
  try {
    running = await startStandaloneService({
      ...options,
      token: state.token,
      instance: state.instance,
      onStop: () => {
        cleanup();
        process.exit(0);
      },
    });
  } catch (error) {
    release();
    throw error;
  }
  try {
    const temporary = `${location.state}.${state.instance}.tmp`;
    fs.writeFileSync(temporary, JSON.stringify(state), { mode: 0o600, flag: 'wx' });
    fs.renameSync(temporary, location.state);
  } catch (error) {
    await running.stop();
    release();
    throw error;
  }
  for (const signal of ['SIGINT', 'SIGTERM']) {
    process.once(signal, () => {
      void running.stop().finally(() => {
        cleanup();
        process.exit(0);
      });
    });
  }
  return description(state);
}

async function start(options) {
  // Starting is bounded by the runner's readiness loop. An old start lock
  // therefore cannot block recovery after its process or the app crashed.
  const releaseStart = acquire(files(options).startLock, { staleAfterMs: 120000 });
  try {
    const current = readState(options);
    if (await health(current)) {
      if (current.port !== options.port) throw new Error(`Owned service already uses port ${current.port}; stop it first`);
      return description(current);
    }
    // A PID in the state file can be reused by an unrelated process after the
    // bridge exits. The loopback port is the ownership check: if it is free,
    // discard the stale state without signalling the reused PID. If anything
    // still answers on the recorded port, keep the safety refusal so a live
    // service (or another listener) is never replaced implicitly.
    if (current && await portReachable(current.port)) {
      throw new Error('A recorded service process is alive but not healthy; stop it before starting');
    }
    if (current) fs.rmSync(files(options).state, { force: true });

    const location = files(options);
    fs.mkdirSync(location.directory, { recursive: true, mode: 0o700 });
    if (fs.existsSync(location.log) && fs.lstatSync(location.log).isSymbolicLink()) throw new Error('Refusing linked log file');
    const log = fs.openSync(location.log, 'a', 0o600);
    let child;
    try {
      child = spawn(process.execPath, [SELF, 'run', '--port', String(options.port), '--data-dir', options.dataDirectory], {
        detached: true,
        windowsHide: true,
        stdio: ['ignore', log, log],
        cwd: ROOT,
      });
    } finally {
      fs.closeSync(log);
    }
    let failure;
    child.once('error', error => { failure = error; });
    child.once('exit', code => { failure = new Error(`Proxy exited (${code}); inspect ${location.log}`); });
    child.unref();
    for (let attempt = 0; attempt < 100; attempt += 1) {
      if (failure) throw failure;
      const candidate = readState(options);
      if (candidate?.pid === child.pid && candidate.port === options.port && await health(candidate)) return description(candidate);
      await sleep(100);
    }
    throw new Error(`Proxy did not become ready; inspect ${location.log}`);
  } finally {
    releaseStart();
  }
}

async function stop(options) {
  const current = readState(options);
  if (!current) return { status: 'stopped' };
  if (!(await health(current))) {
    if (await portReachable(current.port)) {
      throw new Error('The recorded service is alive but not responding; no process was forcibly terminated');
    }
    fs.rmSync(files(options).state, { force: true });
    return { status: 'stopped' };
  }
  const result = await request(current, 'stop', 'POST');
  if (!result?.success) throw new Error('The owned service did not accept shutdown');
  for (let attempt = 0; attempt < 100; attempt += 1) {
    if (!processAlive(current.pid) && readState(options)?.instance !== current.instance) return { status: 'stopped' };
    await sleep(100);
  }
  throw new Error('Shutdown is still pending; no process was forcibly terminated');
}

async function main(args) {
  const options = parseArgs(args);
  if (options.command === 'status') {
    const current = readState(options);
    return (await health(current)) ? description(current) : { status: 'stopped' };
  }
  if (options.command === 'stop') return stop(options);
  if (options.command === 'start') return start(options);
  const location = files(options);
  if (fs.existsSync(location.runLock)) {
    const current = readState(options);
    const lockPid = Number(fs.readFileSync(location.runLock, 'utf8'));
    const owned = Number.isInteger(lockPid) && current?.pid === lockPid && await health(current);
    if (!owned && !(await portReachable(current?.port ?? options.port))) {
      fs.rmSync(location.runLock, { force: true });
    }
  }
  const release = acquire(location.runLock);
  return run(options, release);
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  try {
    console.log(JSON.stringify(await main(process.argv.slice(2)), null, 2));
  } catch (error) {
    console.error(error.message);
    process.exitCode = 1;
  }
}

export { parseArgs, main };
