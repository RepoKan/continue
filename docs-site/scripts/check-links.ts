/**
 * Build-time check for broken internal links and missing assets in the static
 * export (`out/`). Run via: npx tsx scripts/check-links.ts (after `next build`).
 *
 * Exits with code 1 if any internal link/asset reference cannot be resolved to
 * a file in `out/`, so it can gate merges in CI.
 */
import fs from "fs";
import path from "path";

const OUT_DIR = path.resolve(__dirname, "..", "out");

function walk(dir: string, ext: string, acc: string[] = []): string[] {
  if (!fs.existsSync(dir)) return acc;
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) walk(full, ext, acc);
    else if (entry.name.endsWith(ext)) acc.push(full);
  }
  return acc;
}

function isSkippable(ref: string): boolean {
  const r = ref.trim();
  if (!r) return true;
  if (r.startsWith("#")) return true;
  if (/^(https?:|\/\/|mailto:|tel:|javascript:|data:|blob:)/i.test(r))
    return true;
  return false;
}

function stripQueryHash(ref: string): string {
  return ref.split("#")[0].split("?")[0];
}

function resolveRef(ref: string, htmlFile: string): string | null {
  // Returns the resolved filesystem path if it looks resolvable, else null for skippable.
  const cleaned = stripQueryHash(ref);
  if (isSkippable(cleaned)) return null;

  let target: string;
  if (cleaned.startsWith("/")) {
    target = path.join(OUT_DIR, cleaned);
  } else {
    target = path.resolve(path.dirname(htmlFile), cleaned);
  }
  // Normalize and ensure within OUT_DIR (no traversal outside).
  const normalized = path.normalize(target);
  if (!normalized.startsWith(OUT_DIR + path.sep) && normalized !== OUT_DIR) {
    return null; // outside site root; skip
  }
  return normalized;
}

function existsResolved(p: string): boolean {
  if (fs.existsSync(p) && fs.statSync(p).isFile()) return true;
  // Try index.html variants for extensionless routes.
  if (fs.existsSync(p) && fs.statSync(p).isDirectory()) {
    if (fs.existsSync(path.join(p, "index.html"))) return true;
  }
  if (!path.extname(p)) {
    if (fs.existsSync(p + ".html")) return true;
    if (fs.existsSync(path.join(p, "index.html"))) return true;
  }
  return false;
}

function extractRefs(html: string): { attr: string; ref: string }[] {
  const out: { attr: string; ref: string }[] = [];
  // href and src attributes
  const re = /\b(href|src)\s*=\s*("([^"]*)"|'([^']*)')/gi;
  let m: RegExpExecArray | null;
  while ((m = re.exec(html)) !== null) {
    const ref = m[3] !== undefined ? m[3] : m[4];
    out.push({ attr: m[1].toLowerCase(), ref });
  }
  return out;
}

function main() {
  if (!fs.existsSync(OUT_DIR)) {
    console.error(
      `out/ directory not found at ${OUT_DIR}. Run \`npm run build\` first.`,
    );
    process.exit(1);
  }

  const htmlFiles = walk(OUT_DIR, ".html");
  const broken: {
    page: string;
    attr: string;
    ref: string;
    resolved: string;
  }[] = [];
  let checked = 0;

  for (const htmlFile of htmlFiles) {
    const html = fs.readFileSync(htmlFile, "utf8");
    const refs = extractRefs(html);
    for (const { attr, ref } of refs) {
      const resolved = resolveRef(ref, htmlFile);
      if (resolved === null) continue; // skippable / outside
      checked++;
      if (!existsResolved(resolved)) {
        broken.push({
          page: path.relative(OUT_DIR, htmlFile),
          attr,
          ref,
          resolved: path.relative(OUT_DIR, resolved),
        });
      }
    }
  }

  console.log(
    `Checked ${checked} internal references across ${htmlFiles.length} pages.`,
  );

  if (broken.length === 0) {
    console.log("No broken internal links or missing assets found.");
    return;
  }

  console.error(`\nFound ${broken.length} broken reference(s):`);
  for (const b of broken) {
    console.error(`  ${b.page}: ${b.attr}="${b.ref}" -> ${b.resolved}`);
  }
  process.exit(1);
}

main();
