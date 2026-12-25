// The extension manifest: security-relevant settings, translations and what the Marketplace needs.

import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as path from "node:path";
import { test } from "node:test";

const root = path.join(__dirname, "..", "..");
const read = (name: string) => fs.readFileSync(path.join(root, name), "utf8");
const manifest = JSON.parse(read("package.json"));

test("the CLI path cannot be set by a workspace (.vscode/settings.json)", () => {
  // An executable path that a cloned repository could point at its own script would run on save.
  // "machine" scope: user settings only, like python.defaultInterpreterPath.
  const setting = manifest.contributes.configuration.properties["sqlPreflight.cliPath"];
  assert.equal(setting.scope, "machine");
});

test("the extension is disabled in untrusted (restricted mode) workspaces", () => {
  assert.equal(manifest.capabilities.untrustedWorkspaces.supported, false);
});

test("every manifest text is translated to English and Turkish", () => {
  const used = [...read("package.json").matchAll(/"%([\w.]+)%"/g)].map((m) => m[1]).sort();
  const en = JSON.parse(read("package.nls.json"));
  const tr = JSON.parse(read("package.nls.tr.json"));
  assert.ok(used.length > 10);
  assert.deepEqual(Object.keys(en).sort(), used);
  assert.deepEqual(Object.keys(tr).sort(), used);
  const turkish = /[çğıöşüÇĞİÖŞÜ]/;
  assert.ok(!turkish.test(read("package.json")) && !turkish.test(read("package.nls.json")));
});

test("the package has an icon, the repository's license and a changelog entry for its version", () => {
  const icon = fs.readFileSync(path.join(root, manifest.icon));
  assert.equal(icon.toString("latin1", 1, 4), "PNG");
  assert.ok(icon.readUInt32BE(16) >= 128 && icon.readUInt32BE(16) === icon.readUInt32BE(20));   // Marketplace minimum
  const lines = (text: string) => text.replace(/\r/g, "");
  assert.equal(lines(read("LICENSE")), lines(read("../LICENSE")));
  assert.ok(lines(read("CHANGELOG.md")).includes(`\n## ${manifest.version}\n`));
});
