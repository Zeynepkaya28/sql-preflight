// Language of the extension's own messages: Turkish when the editor is in Turkish, otherwise English.
// Command names and settings are translated by VS Code itself (package.nls.json, package.nls.tr.json).

export type Lang = "tr" | "en";

let current: Lang = "en";

/** ``tag``: the editor's language, e.g. "en", "tr" or "pt-br" (vscode.env.language). */
export function setLanguage(tag: string): void {
  current = /^tr\b/i.test(tag) ? "tr" : "en";
}

export function language(): Lang {
  return current;
}

export function msg(tr: string, en: string): string {
  return current === "tr" ? tr : en;
}
