#!/usr/bin/env node
"use strict";
// Remove __pycache__ dirs so they never land in the npm tarball.
const fs = require("fs");
const path = require("path");

function walk(dir) {
  for (const entry of fs.readdirSync(dir)) {
    const full = path.join(dir, entry);
    if (entry === "__pycache__") {
      fs.rmSync(full, { recursive: true, force: true });
      continue;
    }
    try {
      if (fs.lstatSync(full).isDirectory()) walk(full);
    } catch {
      /* ignore */
    }
  }
}

walk(path.resolve(__dirname, ".."));
