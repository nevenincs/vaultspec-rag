import { readFile, writeFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { compile } from "json-schema-to-typescript";
import { format, resolveConfig } from "prettier";

const SCHEMA = fileURLToPath(
  new URL(
    "../src/vaultspec_rag/search/search_hit.schema.json",
    import.meta.url,
  ),
);
const OUTPUT = fileURLToPath(
  new URL("../src/monitor/api/search-hit.generated.ts", import.meta.url),
);
const BANNER = `// Generated from src/vaultspec_rag/search/search_hit.schema.json.
// Do not edit: run \`npm run gen:search-types\`.`;

// The generator names a type for every titled subschema and for every reference
// carrying keys of its own. Only definitions are named, and a reference is bare,
// so each definition yields exactly one type.
function nameDefinitionsOnly(node) {
  if (Array.isArray(node)) return node.map(nameDefinitionsOnly);
  if (node === null || typeof node !== "object") return node;
  if (typeof node.$ref === "string") return { $ref: node.$ref };
  return Object.fromEntries(
    Object.entries(node)
      .filter(([key, value]) => key !== "title" || typeof value !== "string")
      .map(([key, value]) => [key, nameDefinitionsOnly(value)]),
  );
}

async function render() {
  const schema = JSON.parse(await readFile(SCHEMA, "utf8"));
  const definitions = Object.fromEntries(
    Object.entries(schema.$defs).map(([name, definition]) => [
      name,
      { ...nameDefinitionsOnly(definition), title: name },
    ]),
  );
  const source = await compile(
    { ...schema, $defs: definitions },
    "SearchResultPayload",
    { bannerComment: BANNER, format: false },
  );
  return format(source, {
    ...(await resolveConfig(OUTPUT)),
    filepath: OUTPUT,
  });
}

const generated = await render();

if (process.argv.includes("--check")) {
  const committed = await readFile(OUTPUT, "utf8").catch(() => "");
  if (committed.replace(/\r\n/g, "\n") !== generated) {
    console.error(
      "src/monitor/api/search-hit.generated.ts is stale. Run `npm run gen:search-types`.",
    );
    process.exitCode = 1;
  }
} else {
  await writeFile(OUTPUT, generated, "utf8");
}
