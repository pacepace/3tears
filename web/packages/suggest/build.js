// Writes picker.bundle.js: the contract, the session and the picker as one ES module that imports nothing, not minified, so
// a page with no bundler can vendor it by its hash. The sources are the source; test/bundle.test.js fails when this file
// is not what they make. It names no version of the family, whose bumps would change its hash and nothing else of it.
import { readFileSync, writeFileSync } from "node:fs";

const here = (name) => new URL(name, import.meta.url);

export function bundle() {
  const part = (name) => readFileSync(here(`src/${name}.js`), "utf8")
    .replace(/^import .*?;\n/gms, "")
    // the parts' types are in one file now, so a comment names them without a path, and none is declared twice
    .replace(/^\/\*\* @typedef \{import\("\.\/\w+\.js"\)\.\w+\} \w+ \*\/\n/gm, "")
    .replace(/import\("\.\/\w+\.js"\)\./g, "");
  const { name } = JSON.parse(readFileSync(here("package.json"), "utf8"));
  return `// ${name}: contract 1, session 1 and the picker, in one file that imports nothing. MIT.\n`
    + `// Made by build.js from src/ in web/packages/suggest of https://github.com/pacepace/3tears; do not edit.\n`
    + ["contract", "session", "picker"].map((each) => `\n// --- ${each} ---\n\n${part(each)}`).join("");
}

if (process.argv[1] === new URL(import.meta.url).pathname) writeFileSync(here("picker.bundle.js"), bundle());
