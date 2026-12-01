"""
🏔️ BUSCADOR BOGOTÁ → MEDELLÍN (directo o con escala)
  • BOG→MDE (Google Flights, que también trae tiquetes con escala, + wingo.com)
  • BOG→H + H→MDE con dos tiquetes para varias ciudades H (mismo día con margen, o durmiendo en H)
Avisa por Telegram lo que cueste MAX_TOTAL o menos. Además arma el plan
Bogotá→Medellín→Barranquilla (MDE→BAQ al día siguiente o el mismo día).
"""

import os
import sys
import json
import glob
from datetime import date, datetime, timedelta

sys.stdout.reconfigure(encoding="utf-8")

import buscar_barranquilla as bq
from buscar_barranquilla import run_queries, connects, prev_day, dates_between, describe
from planificador import fmt_cop, fmt_date
from monitor_vuelos import send_telegram

ORIGIN     = os.environ.get("ORIGIN", "BOG")
DEST       = os.environ.get("DEST", "MDE")
DATE_FROM  = os.environ.get("DATE_FROM", "2026-12-11")
DATE_TO    = os.environ.get("DATE_TO", "2026-12-18")
MAX_TOTAL  = float(os.environ.get("MAX_TOTAL", "100000"))
HUBS       = [h for h in os.environ.get(
    "HUBS", "CLO,PEI,BGA,CTG,SMR,BAQ,CUC,AXM,MTR,ADZ").split(",") if h]
BAQ_FROM   = os.environ.get("BAQ_FROM", "2026-12-12")
BAQ_TO     = os.environ.get("BAQ_TO", "2026-12-18")
WITH_BAQ   = os.environ.get("WITH_BAQ", "1") == "1"   # consultar también MDE→BAQ
MODE       = os.environ.get("MODE", "all")
LEGS_FILE  = os.environ.get("LEGS_FILE", "legs_mde.json")
LEGS_DIR   = os.environ.get("LEGS_DIR", ".")
STATE_FILE = os.environ.get("MDE_STATE_FILE", "mde_prices.json")
ALWAYS     = os.environ.get("ALWAYS_NOTIFY", "0") == "1"
TOP        = int(os.environ.get("TOP", "15"))
MIN_CONN   = int(os.environ.get("MIN_CONN_MINUTES", "120"))
bq.MIN_CONN = MIN_CONN


def build(legs, dates):
    opts = []
    for iso in dates:
        for t in legs.get((ORIGIN, DEST, iso), []):
            opts.append({"origin": ORIGIN, "dest": DEST, "date": iso, "total": t["price"],
                         "kind": "1 tiquete", "legs": [(ORIGIN, DEST, iso, t)]})
        for h in HUBS:
            for b in legs.get((h, DEST, iso), []):
                for a in legs.get((ORIGIN, h, iso), []):
                    c = connects(a, b)
                    if c:
                        opts.append({"origin": ORIGIN, "dest": DEST, "date": iso, "total": a["price"] + b["price"],
                                     "kind": f"escala {h}" + (" (revisar horas)" if c == "revisar" else ""),
                                     "legs": [(ORIGIN, h, iso, a), (h, DEST, iso, b)]})
                for a in legs.get((ORIGIN, h, prev_day(iso)), []):
                    opts.append({"origin": ORIGIN, "dest": DEST, "date": iso, "total": a["price"] + b["price"],
                                 "kind": f"noche en {h}",
                                 "legs": [(ORIGIN, h, prev_day(iso), a), (h, DEST, iso, b)]})
    opts.sort(key=lambda x: x["total"])
    seen, out = set(), []
    for o in opts:
        k = f"{o['date']}|{o['kind']}"
        if k not in seen:
            seen.add(k)
            out.append(o)
    return out


def baq_plans(legs, mde_opts):
    """Bogotá→Medellín (opción más barata) + Medellín→BAQ mismo día o al día siguiente."""
    plans = []
    for iso in dates_between(BAQ_FROM, BAQ_TO):
        for c in legs.get((DEST, "BAQ", iso), []):
            for o in mde_opts:
                arrive = o["legs"][-1]
                if o["date"] == prev_day(iso):
                    kind = "noche en MDE"
                elif o["date"] == iso and bq.connects(arrive[3], c):
                    kind = "mismo día"
                else:
                    continue
                plans.append((o["total"] + c["price"], iso, kind, o, c))
    plans.sort(key=lambda x: x[0])
    seen, out = set(), []
    for p in plans:
        if p[1] not in seen:
            seen.add(p[1])
            out.append(p)
    return out


def main():
    dates = list(dates_between(DATE_FROM, DATE_TO))
    if not dates:
        print("✅ Ya pasaron las fechas.")
        return
    now = datetime.now()
    hub_dates = [d for d in sorted(set(dates) | {prev_day(dates[0])}) if d >= date.today().isoformat()]
    baq_dates = list(dates_between(BAQ_FROM, BAQ_TO))

    jobs = [(ORIGIN, DEST, d) for d in dates]
    jobs += [(ORIGIN, h, d) for h in HUBS for d in hub_dates]
    jobs += [(h, DEST, d) for h in HUBS for d in dates]
    if WITH_BAQ:
        jobs += [(DEST, "BAQ", d) for d in baq_dates]
    wingo_pairs = {(ORIGIN, DEST): dates}
    wingo_pairs.update({(ORIGIN, h): hub_dates for h in HUBS})
    wingo_pairs.update({(h, DEST): dates for h in HUBS})
    if WITH_BAQ:
        wingo_pairs[(DEST, "BAQ")] = baq_dates

    if MODE != "report":
        print(f"[{now:%Y-%m-%d %H:%M}] {ORIGIN}→{DEST} {dates[0]}..{dates[-1]}: "
              f"{len(jobs)} consultas Google + {len(wingo_pairs)} rutas wingo.com")
        legs = run_queries(jobs, wingo_pairs)
        if MODE == "scan":
            with open(LEGS_FILE, "w", encoding="utf-8") as f:
                json.dump([[list(k), v] for k, v in legs.items()], f, ensure_ascii=False)
            return
    else:
        legs = {}
        for path in glob.glob(os.path.join(LEGS_DIR, "**", "legs*.json"), recursive=True):
            with open(path, encoding="utf-8") as f:
                for k, v in json.load(f):
                    legs.setdefault(tuple(k), []).extend(v)
        print(f"  {len(legs)} tramos leídos")

    # ciudades usadas en report: todas las que aparezcan en los tramos
    HUBS[:] = sorted({k[0] for k in legs if k[1] == DEST and k[0] not in (ORIGIN,)} |
                  {k[1] for k in legs if k[0] == ORIGIN and k[1] != DEST})

    opts = build(legs, dates)
    good = [o for o in opts if o["total"] <= MAX_TOTAL]
    plans = baq_plans(legs, opts)

    state = {}
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
    notified = state.get("notified", {})
    key = lambda o: f"{o['date']}|{o['kind']}"
    new = [o for o in good if o["total"] < notified.get(key(o), float("inf"))]
    for o in new:
        notified[key(o)] = o["total"]
    state.update(notified=notified, last_run=str(now),
                 best=[{"key": key(o), "total": o["total"]} for o in opts[:40]])
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=1, ensure_ascii=False, sort_keys=True)

    print(f"  {len(opts)} opciones, {len(good)} ≤ {fmt_cop(MAX_TOTAL)}, {len(new)} nuevas")
    for o in opts[:25]:
        print("   ", key(o), fmt_cop(o["total"]))
    for p in plans[:10]:
        print("    plan BAQ", p[1], p[2], fmt_cop(p[0]))

    if not ALWAYS and not new:
        print("  Sin novedades, no se envía Telegram.")
        return

    head = (f"🏔️ *Bogotá → Medellín* ({fmt_date(dates[0])} – {fmt_date(dates[-1])})\n"
            f"_{now:%Y-%m-%d %H:%M}_ · tope {fmt_cop(MAX_TOTAL)}\n")
    if good:
        head += f"✅ {len(good)} opciones ≤ {fmt_cop(MAX_TOTAL)}" + (f" ({len(new)} nuevas/más baratas)" if new else "")
        show = (good if ALWAYS else new)[:TOP]
    else:
        head += "❌ Nada por debajo del tope. Lo más barato encontrado:"
        show = opts[:5]
    body = [describe(i, o) for i, o in enumerate(show, 1)]

    by_day = []
    for iso in dates:
        day = [o for o in opts if o["date"] == iso]
        if day:
            by_day.append(f"{fmt_date(iso)}: {fmt_cop(day[0]['total'])} ({day[0]['kind']})")
    body.append("📋 *Más barato por día BOG→MDE:*\n" + "\n".join(by_day))

    if plans:
        lines = ["🧩 *Plan Bogotá → Medellín → Barranquilla:*"]
        for total, iso, kind, o, c in plans[:5]:
            lines.append(f"• Llegas a BAQ {fmt_date(iso)}: *{fmt_cop(total)}* ({kind}) = "
                         f"BOG→MDE {fmt_date(o['date'])} {fmt_cop(o['total'])} ({o['kind']}) + "
                         f"MDE→BAQ {c['airline'] or ''} {c.get('dep') or ''} {fmt_cop(c['price'])}")
        body.append("\n".join(lines))

    msg, chunks = head + "\n", []
    for part in body:
        if len(msg) + len(part) + 2 > 3900:
            chunks.append(msg)
            msg = ""
        msg += "\n" + part + "\n"
    chunks.append(msg)
    for c in chunks:
        print(f"  Telegram: {'✅ enviado' if send_telegram(c) else '⚠️ falló'}")


if __name__ == "__main__":
    main()
