"""
build_murs.py - construit l'indicateur Pine "Murs <TICKER>" a partir d'OptionCharts.

Usage (depuis n'importe ou) :
    python .claude/skills/mur/scripts/build_murs.py QQQ
    python .claude/skills/mur/scripts/build_murs.py --register QQQ "USER;xxxx"

Donnees (OptionCharts, session navigateur via OPTIONCHARTS_COOKIE dans .env) :
  - tableau GEX par echeance (open interest et volume) : call wall, put wall, gamma flip
  - GEX au strike de chaque mur (chart_exposure_data)
  - max pain par echeance hebdomadaire (open interest par strike)
  - prix, IV 30 j ; ratio vers l'indice pour QQQ/SPY/IWM
Sortie : out/murs_<TICKER>.pine + un resume JSON sur stdout (ligne "RESULT_JSON:").
"""
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

import requests

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent
ROOT = SKILL.parents[2]          # wall-analysis/
OUT = SKILL / "out"
REGISTRY = SKILL / "registry.json"

sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
from dotenv import load_dotenv   # noqa: E402
import premium_synthesis as ps   # noqa: E402

# ETF -> indice affiche, et noms des CFD / futures qui suivent l'indice (decalage applique)
INDEX_OF = {"QQQ": "NDX", "SPY": "SPX", "IWM": "RUT"}
CFD_KEYS = {"QQQ": ["US100", "NAS100", "NQ", "USTEC"], "SPY": ["US500", "SPX500", "ES", "USTEC500"], "IWM": ["US2000", "RTY"]}
CFD_OFFSET = {"QQQ": 35.0, "SPY": 0.0, "IWM": 0.0}


def load_registry():
    return json.loads(REGISTRY.read_text(encoding="utf-8")) if REGISTRY.exists() else {}


def register(ticker, script_id):
    reg = load_registry()
    reg.setdefault(ticker, {})["script_id"] = script_id
    REGISTRY.write_text(json.dumps(reg, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"{ticker} -> {script_id} enregistre dans {REGISTRY}")


def session():
    load_dotenv(ROOT / ".env")
    cookie = os.getenv("OPTIONCHARTS_COOKIE", "").strip().strip('"')
    if not cookie:
        sys.exit("ERREUR_COOKIE: OPTIONCHARTS_COOKIE absent du .env")
    s = requests.Session()
    s.headers.update({"User-Agent": ps.client.USER_AGENT, "Referer": ps.client.BASE_URL, "Cookie": cookie,
                      "X-Requested-With": "XMLHttpRequest", "HX-Request": "true"})
    return s


def price(s, t):
    txt = ps.page_text(ps._get(s, "/async/stock_price_widget", {"ticker": t}, 30))
    m = re.search(re.escape(t) + r"\s+([\d,]+\.\d+)\s+USD\s+([-+][\d.,]+)\s+\(([-+][\d.]+)%\)\s+(.{0,60}?(?:EST|EDT))", txt)
    if not m:
        return None, None, ""
    return float(m.group(1).replace(",", "")), m.group(3), m.group(4).strip()


def build(ticker):
    s = session()
    U = ticker.upper()
    spot, chg, asof = price(s, U)
    if spot is None:
        sys.exit(f"ERREUR_TICKER: prix introuvable pour {U} sur OptionCharts")
    idx = INDEX_OF.get(U)
    ratio, idx_spot = 1.0, None
    if idx:
        idx_spot, _, _ = price(s, idx)
        if idx_spot:
            ratio = idx_spot / spot
    iv30 = ps.parse_overview(ps.page_text(ps._get(s, "/async/options_ticker_overview_live", {"ticker": U}, 30)))["iv30"] or 0.25

    oi_params = {"chart_type": "column", "option_type": "all", "strike_range": "all", "ticker": U}
    exps = ps.parse_expirations(ps._get(s, "/async/options_charts/open_interest", {**oi_params, "expiration_dates": ""}))
    if not exps:
        sys.exit("ERREUR_COOKIE: aucune echeance renvoyee - cookie OptionCharts probablement expire")

    clean = lambda c: re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", c)).strip()
    num = lambda x: None if not re.search(r"\d", x or "") else float(x.replace(",", "").replace("$", ""))

    def gex_table(kind):
        h = ps._get(s, "/async/options_charts/gamma_exposure", {"expiration_dates": ",".join(exps), "option_type": "all",
                    "strike_range": "all", "ticker": U, "gamma_exposure_type": kind})
        th = h.find('<th class="oc-sortable-th"')
        if th < 0:
            return {}
        tb = h[h.rfind("<table", 0, th):h.find("</table>", th)]
        out = {}
        for r in re.findall(r"<tr[^>]*>(.*?)</tr>", tb, re.S)[1:]:
            c = [clean(x) for x in re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", r, re.S)]
            d = datetime.strptime(c[0][:12], "%b %d, %Y").date().isoformat()
            out[d] = {"type": "monthly" if "monthly" in c[0] else "weekly", "net": c[1],
                      "cw": num(c[4]), "pw": num(c[5]), "flip": num(c[6])}
        return out

    rows = gex_table("open_interest")
    vol = gex_table("volume")
    if not rows:
        sys.exit("ERREUR_DONNEES: tableau GEX introuvable (cookie expire ou page modifiee)")

    today = datetime.now().date().isoformat()
    end = f"{int(today[:4]) + 1}-06-30"
    fut = sorted(d for d in rows if today <= d <= end and rows[d]["cw"])
    wd = lambda d: datetime.fromisoformat(d).weekday()
    months_m = {d[:7] for d in fut if rows[d]["type"] == "monthly"}
    quarterly = [d for d in fut if d[5:7] in ("03", "06", "09", "12") and 15 <= int(d[8:]) <= 21
                 and wd(d) in (3, 4) and d[:7] not in months_m]
    monthlies = sorted(set([d for d in fut if rows[d]["type"] == "monthly"] + quarterly))
    first_m = monthlies[0] if monthlies else end
    weeklies = [d for d in fut if rows[d]["type"] == "weekly" and wd(d) == 4 and d < first_m][:2]
    if not monthlies:
        monthlies = [d for d in fut if wd(d) == 4][:6]
    near_end = monthlies[min(3, len(monthlies) - 1)]
    near = weeklies + [d for d in monthlies if d <= near_end]
    far = [near_end] + [d for d in monthlies if d > near_end]
    flips = [d for d in monthlies if rows[d]["flip"]]
    vdates = [d for d in near if d in vol and vol[d]["cw"]][:3]

    # max pain : une echeance par semaine (vendredi, ou jeudi si ferie)
    weeks = {}
    for d in fut:
        if wd(d) in (3, 4):
            k = datetime.fromisoformat(d).isocalendar()[:2]
            weeks[k] = max(weeks.get(k, d), d)
    mp_dates = sorted(weeks.values())
    ids = [f"{d}:{'m' if rows[d]['type'] == 'monthly' else 'w'}" for d in mp_dates]
    oi = ps.parse_oi_by_strike(ps._get(s, "/async/options_charts/open_interest", {**oi_params, "expiration_dates": ",".join(ids)}))
    maxpain = {}
    for d in mp_dates:
        x = oi[oi.expiration == d]
        if x.empty:
            continue
        c, p = x[x.option_type == "CALL"], x[x.option_type == "PUT"]
        ks = sorted(x.strike.unique())
        pay = [(c.open_interest * (K - c.strike).clip(lower=0)).sum() + (p.open_interest * (p.strike - K).clip(lower=0)).sum() for K in ks]
        maxpain[d] = float(ks[min(range(len(ks)), key=pay.__getitem__)])
    mp_dates = [d for d in mp_dates if d in maxpain]

    # poids des murs : GEX au strike du mur
    def wall_gex(d, kind, table):
        eid = f"{d}:{'m' if table[d]['type'] == 'monthly' else 'w'}"
        h = ps._get(s, "/async/options_charts/gamma_exposure", {"expiration_dates": eid, "option_type": "all",
                    "strike_range": "all", "ticker": U, "gamma_exposure_type": kind})
        m = re.search(r"chart_exposure_data\s*=\s*\{", h)
        if not m:
            return 0.0, 0.0
        data = json.JSONDecoder().raw_decode(h[m.end() - 1:])[0]["exposure_by_strike_series"]
        by = {round(p["strike"], 2): p for p in data}
        gc = by.get(round(table[d]["cw"], 2), {}).get("call_exposure") or 0.0
        gp = by.get(round(table[d]["pw"], 2), {}).get("put_exposure") or 0.0
        return float(gc), float(gp)

    for d in sorted(set(near + far)):
        rows[d]["gc"], rows[d]["gp"] = wall_gex(d, "open_interest", rows)
    for d in vdates:
        vol[d]["gc"], vol[d]["gp"] = wall_gex(d, "volume", vol)

    # ---- generation du Pine
    ts = lambda d: "ny({}, {}, {})".format(*[int(x) for x in d.split("-")])
    lab = lambda d: f"{d[8:]}/{d[5:7]}/{d[2:4]}"
    f2 = lambda L, tab, k: ", ".join(f"{tab[d][k]:.2f}" for d in L)
    g1 = lambda L, tab, k: ", ".join(f"{tab[d][k]:.1f}" for d in L)
    q = lambda L: ", ".join(f'"{lab(d)}"' for d in L)
    reg = load_registry().get(U, {})
    short = reg.get("shorttitle", f"Murs {U}")
    keys = CFD_KEYS.get(U, [])
    cfd_expr = " or ".join(f'str.contains(tk, "{k}")' for k in keys) if keys else "false"
    stamp = datetime.now().strftime("%d/%m/%Y")
    pine = (HERE / "murs_template.pine").read_text(encoding="utf-8")
    sub = {
        "{UNDER}": U, "{SHORT}": short, "{STAMP}": stamp, "{ASOF}": asof,
        "{RATIO}": f"{ratio:.4f}" if idx else "1.0", "{OFF}": f"{CFD_OFFSET.get(U, 0.0):.1f}", "{CFDEXPR}": cfd_expr,
        "{IV}": f"{iv30 * 100:.2f}",
        "{FARLBL}": f"{lab(far[1])} a {lab(far[-1])}" if len(far) > 1 else "aucune",
        "{TN}": ", ".join(ts(d) for d in near), "{CN}": f2(near, rows, "cw"), "{PN}": f2(near, rows, "pw"), "{EN}": q(near),
        "{GCN}": g1(near, rows, "gc"), "{GPN}": g1(near, rows, "gp"),
        "{TF}": ", ".join(ts(d) for d in far), "{CF}": f2(far, rows, "cw"), "{PF}": f2(far, rows, "pw"), "{EF}": q(far),
        "{GCF}": g1(far, rows, "gc"), "{GPF}": g1(far, rows, "gp"),
        "{TM}": ", ".join(ts(d) for d in flips), "{FM}": f2(flips, rows, "flip"),
        "{TW}": ", ".join(ts(d) for d in mp_dates), "{MP}": ", ".join(f"{maxpain[d]:.2f}" for d in mp_dates), "{EW}": q(mp_dates),
        "{TV}": ", ".join(ts(d) for d in vdates), "{CV}": f2(vdates, vol, "cw"), "{PV}": f2(vdates, vol, "pw"), "{EV}": q(vdates),
        "{GCV}": g1(vdates, vol, "gc"), "{GPV}": g1(vdates, vol, "gp"),
    }
    for k, v in sub.items():
        pine = pine.replace(k, v)
    # Pine refuse array.from() vide : tableau type vide a la place (t* = dates, e* = libelles, sinon prix/GEX)
    pine = re.sub(r"^(\s*(\w+)\s*=\s*)array\.from\(\)", lambda m: m.group(1) + (
        "array.new<int>()" if m.group(2).startswith("t") else "array.new<string>()" if m.group(2).startswith("e") else "array.new<float>()"),
        pine, flags=re.M)
    OUT.mkdir(exist_ok=True)
    pine_path = OUT / f"murs_{U}.pine"
    pine_path.write_text(pine, encoding="utf-8")

    def lvl(x):
        return round(x * ratio) if idx else x
    summary = {
        "ticker": U, "index": idx, "spot": spot, "change_pct": chg, "asof": asof, "index_spot": idx_spot,
        "ratio": round(ratio, 4), "iv30_pct": round(iv30 * 100, 2),
        "script_name": short, "script_id": reg.get("script_id"), "pine_file": str(pine_path),
        "walls_oi": [{"exp": d, "type": rows[d]["type"], "net_gex": rows[d]["net"], "call_wall": rows[d]["cw"], "put_wall": rows[d]["pw"],
                      "call_gex": rows[d]["gc"], "put_gex": rows[d]["gp"], "call_idx": lvl(rows[d]["cw"]), "put_idx": lvl(rows[d]["pw"])}
                     for d in near + far[1:]],
        "walls_volume": [{"exp": d, "call_wall": vol[d]["cw"], "put_wall": vol[d]["pw"], "call_gex": vol[d]["gc"], "put_gex": vol[d]["gp"]} for d in vdates],
        "next_monthly_flip": ({"exp": flips[0], "flip": rows[flips[0]]["flip"], "flip_idx": lvl(rows[flips[0]]["flip"]),
                               "net_gex": rows[flips[0]]["net"]} if flips else None),
        "max_pain": [{"exp": d, "max_pain": maxpain[d], "idx": lvl(maxpain[d])} for d in mp_dates],
    }
    print("RESULT_JSON:" + json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    a = sys.argv[1:]
    if len(a) == 3 and a[0] == "--register":
        register(a[1].upper(), a[2])
    elif len(a) == 1:
        build(a[0])
    else:
        sys.exit(__doc__)
