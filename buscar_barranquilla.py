"""
🏖️ BUSCADOR → BARRANQUILLA (con escala en Bogotá)
Para cada fecha del rango (DATE_FROM..DATE_TO) revisa:
  • BOG→BAQ (Google Flights + wingo.com)
  • ciudad→BOG para muchas ciudades (mismo día o el día anterior, durmiendo en Bogotá)
  • ciudad→BAQ con un solo tiquete (Google decide la conexión)
Arma las combinaciones ciudad→BOG→BAQ, se queda con las que cuestan MAX_TOTAL o menos
y las manda por Telegram ordenadas por precio.
En corridas programadas solo avisa si aparece algo más barato que lo ya avisado.
"""

import os
import sys
import json
from datetime import date, datetime, timedelta
from concurrent.futures import ThreadPoolExecutor

from monitor_vuelos import get_cheapest_price, wingo_prices, wingo_url, send_telegram
from planificador import to_minutes, clean_airline, gf_url, fmt_cop, fmt_date

sys.stdout.reconfigure(encoding="utf-8")

HUB        = "BOG"
DEST       = "BAQ"
DATE_FROM  = os.environ.get("DATE_FROM", "2026-12-12")
DATE_TO    = os.environ.get("DATE_TO", "2026-12-18")
MAX_TOTAL  = float(os.environ.get("MAX_TOTAL", "160000"))
MIN_CONN   = int(os.environ.get("MIN_CONN_MINUTES", "120"))
WORKERS    = int(os.environ.get("WORKERS", "4"))
ORIGINS    = os.environ.get(
    "ORIGINS",
    "MDE,CLO,CTG,SMR,BGA,PEI,CUC,ADZ,MTR,EYP,AXM,NVA,PSO,VVC,LET,MZL,VUP,RCH,IBE,UIB",
).split(",")
STATE_FILE = os.environ.get("BAQ_STATE_FILE", "baq_prices.json")
ALWAYS     = os.environ.get("ALWAYS_NOTIFY", "0") == "1"
TOP        = int(os.environ.get("TOP", "15"))
MODE       = os.environ.get("MODE", "all")      # scan = solo consulta y guarda legs; report = combina y avisa
LEGS_FILE  = os.environ.get("LEGS_FILE", "legs.json")
LEGS_DIR   = os.environ.get("LEGS_DIR", ".")


def dates_between(a, b):
    d, end = date.fromisoformat(a), date.fromisoformat(b)
    while d <= end:
        if d >= date.today():
            yield d.isoformat()
        d += timedelta(days=1)


def prev_day(iso):
    return (date.fromisoformat(iso) - timedelta(days=1)).isoformat()


# ------------------------------------------------------------
# consultas
# ------------------------------------------------------------

def google(job):
    o, d, iso = job
    try:
        price, det = get_cheapest_price(o, d, iso)
    except Exception as e:
        print(f"  ⚠️ {o}-{d} {iso}: {e}")
        price, det = None, None
    if not price:
        print(f"  🔍 {o}→{d} {iso}: sin resultados")
        return job, None
    airline, overnight = clean_airline((det or {}).get("airline"))
    print(f"  🔍 {o}→{d} {iso}: {fmt_cop(price)} {airline} {det.get('dep_time')}")
    return job, {
        "price": price, "airline": airline, "overnight": overnight,
        "dep": det.get("dep_time"), "arr": det.get("arr_time"),
        "src": "Google", "url": gf_url(f"{o}-{d}", iso),
    }


def wingo(pair_dates):
    (o, d), dates = pair_dates
    try:
        res = wingo_prices(o, d, dates, attempts=1)
    except Exception as e:
        print(f"  ⚠️ Wingo {o}-{d}: {e}")
        return {}
    out = {}
    for iso, p in res.items():
        if isinstance(p, float):
            print(f"  🟣 Wingo {o}→{d} {iso}: {fmt_cop(p)}")
            out[(o, d, iso)] = {"price": p, "airline": "Wingo (web)", "src": "Wingo",
                                "url": wingo_url(o, d, iso)}
    return out


def run_queries(jobs, wingo_pairs):
    legs = {}
    with ThreadPoolExecutor(WORKERS) as ex:
        for job, res in ex.map(google, jobs):
            if res:
                legs.setdefault(job, []).append(res)
        for found in ex.map(wingo, wingo_pairs.items()):
            for k, res in found.items():
                legs.setdefault(k, []).append(res)
    return legs


# ------------------------------------------------------------
# combinaciones
# ------------------------------------------------------------

def connects(a, b):
    """a llega a BOG y b sale de BOG el mismo día con MIN_CONN de margen.
    Wingo (sin horario) se acepta pero se marca para revisar."""
    if a["src"] == "Wingo" or b["src"] == "Wingo":
        return "revisar"
    if a.get("overnight"):
        return None
    arr, dep = to_minutes(a.get("arr")), to_minutes(b.get("dep"))
    if arr is None or dep is None:
        return "revisar"
    return "ok" if dep - arr >= MIN_CONN else None


def build_options(legs, dates):
    opts = []
    for iso in dates:
        for b in legs.get((HUB, DEST, iso), []):
            # salir desde Bogotá
            opts.append({"origin": HUB, "date": iso, "total": b["price"], "kind": "directo",
                         "legs": [(HUB, DEST, iso, b)]})
        for o in ORIGINS:
            # un solo tiquete o→BAQ (Google arma la conexión)
            for t in legs.get((o, DEST, iso), []):
                opts.append({"origin": o, "date": iso, "total": t["price"], "kind": "1 tiquete",
                             "legs": [(o, DEST, iso, t)]})
            # dos tiquetes: o→BOG (mismo día o día anterior) + BOG→BAQ
            for b in legs.get((HUB, DEST, iso), []):
                for a in legs.get((o, HUB, iso), []):
                    c = connects(a, b)
                    if c:
                        opts.append({"origin": o, "date": iso, "total": a["price"] + b["price"],
                                     "kind": "escala BOG" + (" (revisar horas)" if c == "revisar" else ""),
                                     "legs": [(o, HUB, iso, a), (HUB, DEST, iso, b)]})
                pd = prev_day(iso)
                for a in legs.get((o, HUB, pd), []):
                    opts.append({"origin": o, "date": iso, "total": a["price"] + b["price"],
                                 "kind": "noche en BOG",
                                 "legs": [(o, HUB, pd, a), (HUB, DEST, iso, b)]})
    opts.sort(key=lambda x: x["total"])
    return opts


def opt_key(o):
    return f"{o['origin']}|{o['date']}|{o['kind']}"


def describe(i, o):
    lines = [f"*{i}. {o['origin']}→{o.get('dest', DEST)} · {fmt_date(o['date'])} · {fmt_cop(o['total'])}* ({o['kind']})"]
    for (a, b, iso, leg) in o["legs"]:
        hours = f"{leg.get('dep') or ''}→{leg.get('arr') or ''}" if leg.get("dep") else ""
        url = leg["url"].replace("_", "%5F").replace("*", "%2A")
        lines.append(f"   ✈️ {a}→{b} {fmt_date(iso)} {hours} {leg['airline'] or ''} "
                     f"{fmt_cop(leg['price'])}\n   🔗 {url}")
    return "\n".join(lines)


# ------------------------------------------------------------
# main
# ------------------------------------------------------------

def main():
    dates = list(dates_between(DATE_FROM, DATE_TO))
    if not dates:
        print("✅ Ya pasaron las fechas del viaje.")
        return
    now = datetime.now()
    print(f"[{now:%Y-%m-%d %H:%M}] Buscando → BAQ {dates[0]}..{dates[-1]} (≤ {fmt_cop(MAX_TOTAL)})")

    hub_dates = sorted(set(dates) | {prev_day(dates[0])})
    hub_dates = [d for d in hub_dates if d >= date.today().isoformat()]
    jobs = [(HUB, DEST, d) for d in dates]
    jobs += [(o, HUB, d) for o in ORIGINS for d in hub_dates]
    jobs += [(o, DEST, d) for o in ORIGINS for d in dates]
    wingo_pairs = {(HUB, DEST): dates}
    wingo_pairs.update({(o, HUB): hub_dates for o in ORIGINS})
    print(f"  {len(jobs)} consultas Google + {len(wingo_pairs)} rutas en wingo.com")

    if MODE != "report":
        legs = run_queries(jobs, wingo_pairs)
    if MODE == "scan":
        with open(LEGS_FILE, "w", encoding="utf-8") as f:
            json.dump([[list(k), v] for k, v in legs.items()], f, ensure_ascii=False)
        print(f"  legs guardados en {LEGS_FILE}")
        return
    if MODE == "report":
        import glob
        legs = {}
        for path in glob.glob(os.path.join(LEGS_DIR, "**", "legs*.json"), recursive=True):
            with open(path, encoding="utf-8") as f:
                for k, v in json.load(f):
                    legs.setdefault(tuple(k), []).extend(v)
        print(f"  {len(legs)} tramos leídos de {LEGS_DIR}")
    opts = build_options(legs, dates)
    good = [o for o in opts if o["total"] <= MAX_TOTAL]

    # quitar duplicados (misma ciudad/fecha/tipo → solo la más barata)
    seen, best = set(), []
    for o in good:
        k = opt_key(o)
        if k not in seen:
            seen.add(k)
            best.append(o)

    state = {}
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
    notified = state.get("notified", {})
    new = [o for o in best if o["total"] < notified.get(opt_key(o), float("inf"))]
    for o in new:
        notified[opt_key(o)] = o["total"]
    state["notified"] = notified
    state["last_run"] = str(now)
    state["best"] = [{"key": opt_key(o), "total": o["total"]} for o in best[:50]]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=1, ensure_ascii=False, sort_keys=True)

    print(f"  {len(opts)} opciones, {len(best)} ≤ {fmt_cop(MAX_TOTAL)}, {len(new)} nuevas")
    for o in best[:30]:
        print("   ", opt_key(o), fmt_cop(o["total"]))

    if not ALWAYS and not new:
        print("  Sin novedades, no se envía Telegram.")
        return

    # mejor BOG→BAQ por fecha (referencia)
    ref = []
    for iso in dates:
        cands = legs.get((HUB, DEST, iso), [])
        if cands:
            c = min(cands, key=lambda x: x["price"])
            ref.append(f"{fmt_date(iso)}: {fmt_cop(c['price'])} {c['airline'] or ''} {c.get('dep') or ''}")
        else:
            ref.append(f"{fmt_date(iso)}: sin datos")

    head = (f"🏖️ *Vuelos a Barranquilla* ({fmt_date(dates[0])} – {fmt_date(dates[-1])})\n"
            f"_{now:%Y-%m-%d %H:%M}_ · tope {fmt_cop(MAX_TOTAL)} total\n")
    if best:
        head += f"✅ {len(best)} opciones ≤ {fmt_cop(MAX_TOTAL)}" + (f" ({len(new)} nuevas/más baratas)" if new else "")
    else:
        cheapest = opts[0] if opts else None
        head += "❌ Nada por debajo del tope." + (
            f" Lo más barato: {cheapest['origin']}→BAQ {fmt_date(cheapest['date'])} {fmt_cop(cheapest['total'])}"
            if cheapest else "")
    show = (new if not ALWAYS else best)[:TOP]
    body = [describe(i, o) for i, o in enumerate(show, 1)]
    tail = "📋 *BOG→BAQ más barato por día:*\n" + "\n".join(ref)

    # Telegram corta en 4096: mandar en varios mensajes si hace falta
    msg, chunks = head + "\n", []
    for part in body + [tail]:
        if len(msg) + len(part) + 2 > 3900:
            chunks.append(msg)
            msg = ""
        msg += "\n" + part + "\n"
    chunks.append(msg)
    for c in chunks:
        ok = send_telegram(c)
        print(f"  Telegram: {'✅ enviado' if ok else '⚠️ falló'}")


if __name__ == "__main__":
    main()
