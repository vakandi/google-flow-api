#!/usr/bin/env node
"use strict";

const { execSync } = require("child_process");

function log(msg) {
  console.log(`\x1b[36m[google-flow-api]\x1b[0m ${msg}`);
}
function warn(msg) {
  console.warn(`\x1b[33m[google-flow-api]\x1b[0m ${msg}`);
}

function findPython() {
  for (const cmd of ["python3", "python"]) {
    try {
      const out = execSync(
        `${cmd} -c "import sys;print('%d.%d' % sys.version_info[:2])"`,
        { encoding: "utf-8", timeout: 5000, stdio: ["pipe", "pipe", "pipe"] }
      ).trim();
      const [major, minor] = out.split(".").map(Number);
      if (major >= 3 && minor >= 10) return cmd;
    } catch {
      continue;
    }
  }
  return null;
}

const python = findPython();
if (!python) {
  warn("Python 3.10+ not found — install it, then rerun: node postinstall.js");
  process.exit(0);
}

const packages = [
  ["mcp", "mcp"],
  ["requests", "requests"],
  ["browser_cookie3", "browser_cookie3"],
  ["playwright", "playwright"],
];

const missing = [];
for (const [moduleName, pipName] of packages) {
  try {
    execSync(`${python} -c "import ${moduleName}"`, { stdio: "ignore", timeout: 8000 });
  } catch {
    missing.push(pipName);
  }
}

if (missing.length) {
  log(`installing Python deps: ${missing.join(" ")}`);
  const attempts = [
    `${python} -m pip install --quiet --user --no-warn-script-location ${missing.join(" ")}`,
    `${python} -m pip install --quiet --no-warn-script-location ${missing.join(" ")}`,
  ];
  let ok = false;
  for (const cmd of attempts) {
    try {
      execSync(cmd, { stdio: "inherit", timeout: 300000 });
      ok = true;
      break;
    } catch {
      /* try the next strategy */
    }
  }
  if (!ok) {
    warn("pip install failed — run manually:");
    warn(`  ${python} -m pip install ${missing.join(" ")}`);
  }
} else {
  log("Python deps OK");
}

// Chromium for token minting is optional: mint_token.py falls back to the
// system Google Chrome when Playwright's bundled browser is absent.
try {
  execSync(`${python} -c "from playwright.sync_api import sync_playwright"`, {
    stdio: "ignore",
    timeout: 10000,
  });
  try {
    execSync(`${python} -m playwright install chromium`, {
      stdio: "ignore",
      timeout: 300000,
    });
    log("Playwright Chromium ready");
  } catch {
    log("Playwright Chromium not installed — will use system Google Chrome");
  }
} catch {
  /* playwright import already failing is reported above */
}

log("Setup complete. Next:");
log("  1) log into https://flow.google.com in Chrome/Edge/Safari");
log("  2) node -e \"require('./cookies')\"  (or call the flow_relogin MCP tool)");
log("  3) add the server to your MCP client — see README.md");
