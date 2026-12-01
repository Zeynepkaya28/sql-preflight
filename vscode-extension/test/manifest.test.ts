// Security-relevant parts of the extension manifest.

import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as path from "node:path";
import { test } from "node:test";

const manifest = JSON.parse(fs.readFileSync(path.join(__dirname, "..", "..", "package.json"), "utf8"));

test("the CLI path cannot be set by a workspace (.vscode/settings.json)", () => {
  // An executable path that a cloned repository could point at its own script would run on save.
  // "machine" scope: user settings only, like python.defaultInterpreterPath.
  const setting = manifest.contributes.configuration.properties["sqlPreflight.cliPath"];
  assert.equal(setting.scope, "machine");
});

test("the extension is disabled in untrusted (restricted mode) workspaces", () => {
  assert.equal(manifest.capabilities.untrustedWorkspaces.supported, false);
});
