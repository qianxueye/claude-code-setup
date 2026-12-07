#!/usr/bin/env node
// Serve one pre-launched headless Chromium on loopback for sandboxed Playwright clients; usage: <worktree> <endpoint-file> <parent-pid>
// launchServer denies client-side launch; never switch to run-server or pass client launch options.
import { createRequire } from "node:module";
import fs from "node:fs";
import path from "node:path";

const [wt, endpointFile, parentArg] = process.argv.slice(2);
const parentPid = Number(parentArg);
if (!wt || !endpointFile || !Number.isInteger(parentPid) || parentPid <= 1) {
  console.error("usage: pw-browser-server.mjs <worktree> <endpoint-file> <parent-pid>");
  process.exit(2);
}

const req = createRequire(path.join(wt, "webadmin", "package.json"));
let chromium;
try {
  ({ chromium } = req("playwright-core"));
} catch {
  ({ chromium } = req("@playwright/test"));
}

const server = await chromium.launchServer({
  host: "127.0.0.1",
  port: 0,
  headless: true,
  handleSIGINT: false,
  handleSIGTERM: false,
  handleSIGHUP: false,
});

let stopping = false;
function unlinkEndpoint() {
  try { fs.unlinkSync(endpointFile); } catch {}
}
async function stop(code) {
  if (stopping) return;
  stopping = true;
  unlinkEndpoint();
  const force = setTimeout(() => { server.kill().finally(() => process.exit(code)); }, 5000);
  try { await server.close(); } catch {}
  clearTimeout(force);
  process.exit(code);
}

server.on("close", () => { unlinkEndpoint(); if (!stopping) process.exit(1); });
for (const sig of ["SIGTERM", "SIGINT", "SIGHUP"]) process.on(sig, () => stop(0));
setInterval(() => {
  try { process.kill(parentPid, 0); } catch (e) { if (e.code === "ESRCH") stop(0); }
}, 1000);

const tmp = `${endpointFile}.${process.pid}.tmp`;
fs.writeFileSync(tmp, server.wsEndpoint() + "\n", { mode: 0o600, flag: "wx" });
fs.renameSync(tmp, endpointFile);
console.error(`pw-browser-server: pid ${process.pid}, browser pid ${server.process().pid}`);
