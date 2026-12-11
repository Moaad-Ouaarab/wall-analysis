/*
 * Test Node du favori tools/zonebourse_export.js (partie pure : pas de DOM).
 *
 *   node tests/test_zonebourse_export.js            -> assertions, code 0/1
 *   node tests/test_zonebourse_export.js --print    -> imprime le JSON produit a partir
 *                                                      de la fixture GOOGL (relu par Python)
 *
 * Lance depuis tests/test_zonebourse_levels.py (T14) quand node est installe.
 */
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const zx = require(path.join(__dirname, "..", "tools", "zonebourse_export.js"));

const TITLE = "Alphabet Inc.: Graphique d'Analyse Technique | GOOGL | US02079K3059 | Zonebourse";
const URL = "https://www.zonebourse.com/cours/action/ALPHABET-INC-24203373/graphiques/#trendsTable";
const html = fs.readFileSync(path.join(__dirname, "fixtures", "zonebourse_googl_trends.html"), "utf8");
const table = html.slice(html.indexOf('<div id="trendsTable"'), html.indexOf("</table>") + "</table>".length);
const payload = zx.buildPayload(TITLE, URL, table, new Date(2026, 9, 7, 7, 50, 3));

if (process.argv.includes("--print")) {
  process.stdout.write(JSON.stringify(payload));
  process.exit(0);
}

let failed = 0;
function check(name, fn) {
  try { fn(); console.log("  [PASS] " + name); } catch (e) { failed++; console.log("  [FAIL] " + name + " -- " + e.message); }
}
check("ticker lu dans le titre reel", () => assert.strictEqual(zx.tickerFromTitle(TITLE), "GOOGL"));
check("page de recherche -> pas de ticker", () =>
  assert.strictEqual(zx.tickerFromTitle("Résultats de recherche pour AMZN, Instruments, Actualités | Zonebourse"), null));
check("URL sans ancre ni parametres", () =>
  assert.strictEqual(payload.url, "https://www.zonebourse.com/cours/action/ALPHABET-INC-24203373/graphiques/"));
check("date locale", () => assert.strictEqual(payload.exported_at, "2026-10-07T07:50:03"));
check("tableau embarque", () => assert.ok(payload.table_html.includes("354,97")));
check("nom de fichier", () => assert.strictEqual(zx.fileName(payload), "zonebourse_GOOGL_20261007.json"));
check("titre sans ticker -> erreur", () => assert.throws(() => zx.buildPayload("Zonebourse", URL, table)));
check("tableau absent -> erreur", () => assert.throws(() => zx.buildPayload(TITLE, URL, "")));
console.log(failed ? `Resultat : ${failed} echec(s)` : "Resultat : tout est vert");
process.exit(failed ? 1 : 0);
