/*
 * Favori "Export Zonebourse" (bookmarklet) pour zonebourse_levels.py.
 *
 * Sur une page Zonebourse "graphiques" ouverte par l'utilisateur, un clic sur
 * le favori telecharge zonebourse_<TICKER>_<AAAAMMJJ>.json (tableau "Tendances
 * analyse technique", URL, date) dans le dossier Telechargements. Aucune page
 * n'est chargee par ce script : il lit seulement la page deja affichee.
 *
 * Creer le favori : python zonebourse_levels.py --bookmarklet, puis coller la
 * ligne javascript:... comme URL d'un nouveau favori.
 * Le meme fichier est charge par Node dans les tests (module.exports).
 */
(function () {
  function pad(n) { return (n < 10 ? "0" : "") + n; }

  function localStamp(d) {
    return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()) +
      "T" + pad(d.getHours()) + ":" + pad(d.getMinutes()) + ":" + pad(d.getSeconds());
  }

  /* "Alphabet Inc.: Graphique d'Analyse Technique | GOOGL | US02079K3059 | Zonebourse" -> "GOOGL" */
  function tickerFromTitle(title) {
    var parts = String(title).split("|").map(function (s) { return s.trim(); });
    return parts.length >= 3 && /^[A-Z0-9.\-]{1,12}$/.test(parts[1]) ? parts[1] : null;
  }

  function buildPayload(title, url, tableHtml, now) {
    var ticker = tickerFromTitle(title);
    if (!ticker) { throw new Error("ticker introuvable dans le titre de la page"); }
    if (!tableHtml) { throw new Error("tableau absent"); }
    return {
      ticker: ticker,
      url: String(url).split("#")[0].split("?")[0],
      exported_at: localStamp(now || new Date()),
      table_html: tableHtml
    };
  }

  function fileName(payload) {
    return "zonebourse_" + payload.ticker + "_" + payload.exported_at.slice(0, 10).replace(/-/g, "") + ".json";
  }

  /* Hors navigateur (tests Node) : exposer les fonctions et s'arreter. Le test porte
     sur l'absence de page, pas sur la presence de "module", qu'une page web peut definir. */
  if (typeof document === "undefined") {
    module.exports = { tickerFromTitle: tickerFromTitle, buildPayload: buildPayload, fileName: fileName };
    return;
  }

  function toast(text, ok) {
    var box = document.createElement("div");
    box.textContent = text;
    box.style.cssText = "position:fixed;top:16px;right:16px;z-index:2147483647;padding:10px 14px;" +
      "border-radius:6px;font:14px Arial,sans-serif;color:#fff;background:" + (ok ? "#2e7d32" : "#c62828") +
      ";box-shadow:0 2px 8px rgba(0,0,0,.3)";
    document.body.appendChild(box);
    setTimeout(function () { box.remove(); }, 4000);
  }

  var table = document.getElementById("trendsTable");
  if (!table) {
    alert("Export Zonebourse : tableau « Tendances analyse technique » absent. Ouvrez l'onglet Graphiques du titre.");
    return;
  }
  var payload;
  try {
    payload = buildPayload(document.title, location.href, table.outerHTML, new Date());
  } catch (e) {
    alert("Export Zonebourse : " + e.message);
    return;
  }
  var blob = new Blob([JSON.stringify(payload)], { type: "application/json" });
  var link = document.createElement("a");
  link.href = URL.createObjectURL(blob);
  link.download = fileName(payload);
  document.body.appendChild(link);
  link.click();
  link.remove();
  toast("Export Zonebourse : " + link.download + " téléchargé", true);
})();
