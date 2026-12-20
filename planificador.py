"""
🧳 PLANIFICADOR DE VIAJES
Recorre rangos de fechas (definidos en trips.json) de a pocas consultas por corrida,
guarda los precios en trip_prices.json y arma la combinación ida+vuelta más barata
para viajes en grupo con personas en distintas ciudades.

Avisa por Telegram cuando:
  • un vuelo queda en su precio objetivo (y es más bajo que el último aviso),
  • aparece una combinación de grupo más barata que la mejor anterior,
  • una vez al día (desde las 8 a.m.) con el resumen.
"""

import os
import re
import sys
import json
from datetime import date, datetime, timedelta
from urllib.parse import quote
from concurrent.futures import ThreadPoolExecutor

from monitor_vuelos import get_cheapest_price, send_telegram

sys.stdout.reconfigure(encoding="utf-8")

TRIPS_FILE      = os.environ.get("TRIPS_FILE", "trips.json")
STATE_FILE      = os.environ.get("TRIP_PRICES_FILE", "trip_prices.json")
QUERIES_PER_RUN = int(os.environ.get("QUERIES_PER_RUN", "24"))
WORKERS         = int(os.environ.get("WORKERS", "2"))
SUMMARY_HOUR    = int(os.environ.get("SUMMARY_HOUR", "8"))
PROGRESS_EVERY  = int(os.environ.get("PROGRESS_EVERY", "15"))  # avisa lo encontrado cada N consultas
MAX_AGE_DAYS    = float(os.environ.get("MAX_AGE_DAYS", "3"))   # precios más viejos no se usan en planes

DIAS  = ["lun", "mar", "mié", "jue", "vie", "sáb", "dom"]
MESES = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]

# ============================================================
# utilidades
# ============================================================

def daterange(a, b):
    d, end = date.fromisoformat(a), date.fromisoformat(b)
    while d <= end:
        yield d
        d += timedelta(days=1)

def fmt_cop(v):
    return "$" + f"{v:,.0f}".replace(",", ".")

def fmt_date(iso):
    d = date.fromisoformat(iso)
    return f"{DIAS[d.weekday()]} {d.day} {MESES[d.month - 1]}"

def gf_url(route, iso):
    o, d = route.split("-")
    q = quote(f"Flights from {o} to {d} on {iso} oneway")
    return f"https://www.google.com/travel/flights?q={q}&curr=COP&hl=es-419"

TIME_RE = re.compile(r"(\d{1,2}):(\d{2})\s*([ap])", re.IGNORECASE)

def to_minutes(t):
    m = TIME_RE.search(t or "")
    if not m:
        return None
    h, mi, ap = int(m.group(1)), int(m.group(2)), m.group(3).lower()
    h = h % 12 + (12 if ap == "p" else 0)
    return h * 60 + mi

def clean_airline(a):
    """Google a veces antepone '+1' (llega al día siguiente)."""
    if not a:
        return None, False
    a = a.replace("\n", " ").strip()
    overnight = a.startswith("+1")
    return a.lstrip("+1").strip() or None, overnight

def load_json(path, default):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return default

def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=1, ensure_ascii=False, sort_keys=True)

# ============================================================
# 1. escaneo rotativo
# ============================================================

def wanted_keys(cfg):
    today = date.today()
    keys = []
    for s in cfg.get("scans", []):
        for d in daterange(s["from"], s["to"]):
            if d < today:
                continue
            for r in s["routes"]:
                k = f"{r}|{d}"
                if k not in keys:
                    keys.append(k)
    return keys

def pick_batch(keys, prices, n):
    """Primero las nunca consultadas, luego las más viejas."""
    def stale(k):
        p = prices.get(k)
        return p.get("last_attempt", "") if p else ""
    return sorted(keys, key=stale)[:n]

def scrape(key):
    route, iso = key.split("|")
    o, d = route.split("-")
    try:
        price, det = get_cheapest_price(o, d, iso)
    except Exception as e:
        print(f"  ⚠️ {key}: {e}")
        price, det = None, None
    return key, price, det or {}

def run_scan(cfg, state, on_progress=None):
    prices = state["prices"]
    keys = wanted_keys(cfg)
    # limpiar fechas pasadas
    for k in list(prices):
        if k.split("|")[1] < str(date.today()):
            del prices[k]
    batch = pick_batch(keys, prices, QUERIES_PER_RUN)
    print(f"🔍 Consultando {len(batch)} de {len(keys)} rutas/fechas...")
    now = datetime.now().isoformat(timespec="minutes")
    with ThreadPoolExecutor(WORKERS) as ex:
        for i, (key, price, det) in enumerate(ex.map(scrape, batch), 1):
            if i % 10 == 0:
                save_state(state)  # progreso parcial por si la corrida se corta
            rec = prices.setdefault(key, {})
            rec["last_attempt"] = now
            if price:
                airline, overnight = clean_airline(det.get("airline"))
                rec.update({
                    "price": price, "airline": airline, "overnight": overnight,
                    "dep": det.get("dep_time"), "arr": det.get("arr_time"),
                    "latam": det.get("latam_price"),
                    "checked": now,
                })
                print(f"  ✓ {key}: {fmt_cop(price)} {airline or ''}")
            else:
                print(f"  ✗ {key}: sin resultados (se conserva el precio anterior)")
            if on_progress and i % PROGRESS_EVERY == 0 and i < len(batch):
                on_progress(i, len(batch))
    return len(keys)

# ============================================================
# 2. combinaciones para viajes en grupo
# ============================================================

def fresh(rec):
    """Precio consultado hace poco (los viejos ya no sirven: las tarifas suben)."""
    if not rec or not rec.get("price") or not rec.get("checked"):
        return False
    age = datetime.now() - datetime.fromisoformat(rec["checked"])
    return age <= timedelta(days=MAX_AGE_DAYS)

def leg(prices, route, iso):
    p = prices.get(f"{route}|{iso}")
    return p if fresh(p) else None

def best_way(prices, origin, dest, iso, hubs, min_conn, cap=float("inf")):
    """Directo o con conexión por otra ciudad del grupo el mismo día.
    Cada vuelo debe costar <= cap (el tope por vuelo)."""
    options = []
    direct = leg(prices, f"{origin}-{dest}", iso)
    if direct and direct["price"] <= cap:
        options.append((direct["price"], [(f"{origin}-{dest}", direct)]))
    for hub in hubs:
        if hub in (origin, dest):
            continue
        a, b = leg(prices, f"{origin}-{hub}", iso), leg(prices, f"{hub}-{dest}", iso)
        if not (a and b) or a.get("overnight") or a["price"] > cap or b["price"] > cap:
            continue
        arr, dep = to_minutes(a.get("arr")), to_minutes(b.get("dep"))
        if arr is None or dep is None or dep - arr < min_conn:
            continue
        options.append((a["price"] + b["price"], [(f"{origin}-{hub}", a), (f"{hub}-{dest}", b)]))
    return min(options, key=lambda x: x[0]) if options else None

def group_combos(gt, prices):
    dest, trav = gt["destination"], gt["travelers"]
    hubs, min_conn = list(trav), gt.get("min_connection_minutes", 120)
    cap = gt.get("max_per_flight", float("inf"))
    today = date.today()
    days = [d for d in daterange(gt["from"], gt["to"]) if d >= today]
    combos = []
    for d1 in days:
        for n in range(gt["min_days"], gt["max_days"] + 1):
            d2 = d1 + timedelta(days=n)
            if d2 > date.fromisoformat(gt["to"]):  # ida y vuelta dentro del rango
                continue
            total, parts, ok = 0, [], True
            for city, count in trav.items():
                out = best_way(prices, city, dest, str(d1), hubs, min_conn, cap)
                ret = best_way(prices, dest, city, str(d2), hubs, min_conn, cap)
                if not (out and ret):
                    ok = False
                    break
                total += count * (out[0] + ret[0])
                parts.append((city, count, out, ret))
            if ok:
                combos.append({"total": total, "d1": str(d1), "d2": str(d2), "n": n, "parts": parts})
    combos.sort(key=lambda c: c["total"])
    return combos

def cheap_legs(gt, prices, top=6):
    """Vuelos sueltos dentro del tope, por ruta, para ver qué fechas van saliendo baratas."""
    cap, dest = gt.get("max_per_flight"), gt["destination"]
    if not cap:
        return []
    lines = [f"✈️ Vuelos sueltos ≤ {fmt_cop(cap)} encontrados:"]
    for city in gt["travelers"]:
        for route in (f"{city}-{dest}", f"{dest}-{city}"):
            found = sorted((v["price"], k.split("|")[1]) for k, v in prices.items()
                           if k.startswith(route + "|") and fresh(v) and v["price"] <= cap
                           and gt["from"] <= k.split("|")[1] <= gt["to"])
            txt = ", ".join(f"{fmt_date(d)} {fmt_cop(p)}" for p, d in sorted(found[:top], key=lambda x: x[1]))
            lines.append(f"   • {route.replace('-', '→')}: {txt or 'ninguno todavía'}"
                         + (f" (+{len(found) - top} más)" if len(found) > top else ""))
    return lines

def meets_target(combo, target):
    return all(l["price"] <= target
               for _, _, out, ret in combo["parts"]
               for way in (out, ret) for _, l in way[1])

def describe_way(way):
    legs = way[1]
    if len(legs) == 1:
        r, l = legs[0]
        return f"{fmt_cop(l['price'])} {l.get('airline') or ''} {l.get('dep') or ''}".strip()
    hub = legs[0][0].split("-")[1]
    txt = " + ".join(f"{r} {fmt_cop(l['price'])} ({l.get('dep') or '?'})" for r, l in legs)
    return f"{fmt_cop(way[0])} vía {hub}: {txt}"

def describe_combo(i, c, gt):
    people = sum(gt["travelers"].values())
    lines = [f"*{i}) {fmt_date(c['d1'])} → {fmt_date(c['d2'])}* ({c['n']} días): "
             f"*{fmt_cop(c['total'])}* total (~{fmt_cop(c['total'] / people)}/persona)"]
    for city, count, out, ret in c["parts"]:
        who = f"{city} ×{count}"
        lines.append(f"   • {who} ida: {describe_way(out)}")
        lines.append(f"   • {who} vuelta: {describe_way(ret)}")
    if meets_target(c, gt.get("target_per_flight", 0)):
        lines.append(f"   🎯 *Todos los vuelos ≤ {fmt_cop(gt['target_per_flight'])}*")
    return "\n".join(lines)

# ============================================================
# 3. avisos
# ============================================================

def flight_alerts(cfg, state, since=""):
    """Vuelos sueltos en precio objetivo; solo avisa si bajó respecto al último aviso."""
    prices, alerted = state["prices"], state["alerts"]
    rules = []  # (ruta, desde, hasta, límite, etiqueta)
    for sc in cfg.get("scans", []):
        if sc.get("alert_below"):
            for r in sc["routes"]:
                rules.append((r, sc["from"], sc["to"], sc["alert_below"], sc["label"]))
    deal = 0
    for gt in cfg.get("group_trips", []):
        # vuelos del viaje en grupo: avisar todo lo que quede dentro del tope por vuelo
        t, dest = gt.get("max_per_flight") or gt.get("target_per_flight"), gt["destination"]
        deal = max(deal, gt.get("deal_below", 0))
        if t:
            for city in gt["travelers"]:
                for r in (f"{city}-{dest}", f"{dest}-{city}"):
                    rules.append((r, gt["from"], gt["to"], t, gt["label"]))
    out = []
    for key, rec in sorted(prices.items(), key=lambda kv: (kv[1].get("price") or 9e9)):
        route, iso = key.split("|")
        match = [(lim, lab) for r, a, b, lim, lab in rules if r == route and a <= iso <= b]
        if not match or not rec.get("price") or rec.get("checked", "") < since:
            continue
        limit, label = match[0]
        if rec["price"] <= limit and rec["price"] < alerted.get(key, float("inf")):
            alerted[key] = rec["price"]
            url = gf_url(route, iso).replace("_", "%5F")
            airline = rec.get("airline") or ""
            icon = "🔥" if rec["price"] <= deal else "🎯"
            if "latam" in airline.lower():
                airline = f"*{airline}*"
            lat = rec.get("latam")
            extra = (f"\n   ✈️ LATAM ese día: *{fmt_cop(lat)}*"
                     if lat and lat != rec["price"] and "latam" not in airline.lower() and lat <= limit else "")
            out.append(f"{icon} {route.replace('-', '→')} {fmt_date(iso)}: *{fmt_cop(rec['price'])}* "
                       f"{airline} {rec.get('dep') or ''}{extra}\n   {url}")
    return out

def cheapest_lines(cfg, prices, top=3):
    lines = []
    for s in cfg.get("scans", []):
        if len(s["routes"]) != 1:
            continue
        r = s["routes"][0]
        recs = sorted(((k.split("|")[1], v) for k, v in prices.items()
                       if k.startswith(r + "|") and fresh(v)
                       and s["from"] <= k.split("|")[1] <= s["to"]),
                      key=lambda x: x[1]["price"])[:top]
        if recs:
            lines.append(f"✈️ *{s['label']}* (más baratos):")
            lines += [f"   • {fmt_date(d)}: {fmt_cop(v['price'])} {v.get('airline') or ''} "
                      f"{v.get('dep') or ''}→{v.get('arr') or ''}" for d, v in recs]
    return lines

# ============================================================
# main
# ============================================================

def send_long(text):
    """Telegram corta en 4096 caracteres: partir por líneas."""
    chunk = ""
    for line in text.split("\n"):
        if len(chunk) + len(line) + 1 > 3900:
            print(f"Telegram: {'✅' if send_telegram(chunk) else '⚠️'}")
            chunk = ""
        chunk += line + "\n"
    if chunk.strip():
        print(f"Telegram: {'✅' if send_telegram(chunk) else '⚠️'}")

def plan_variants(gt):
    """(clave, gt, texto): con el tope por vuelo y sin tope."""
    cap = gt.get("max_per_flight")
    base = f"{gt['label']}|{gt['from']}>{gt['to']}"
    out = [(f"{base}|{cap}", gt, f" (cada vuelo ≤ {fmt_cop(cap)})" if cap else "")]
    if cap:
        free = {k: v for k, v in gt.items() if k != "max_per_flight"}
        out.append((f"{base}|sin-tope", free, " (sin tope por vuelo)"))
    return out

def best_plan_alerts(cfg, state):
    """Avisa cuando aparece una combinación de grupo más barata que la mejor anterior."""
    msgs = []
    for gt in cfg.get("group_trips", []):
        for key, g, txt in plan_variants(gt):
            combos = group_combos(g, state["prices"])
            if not combos:
                continue
            best, prev = combos[0], state["best"].get(key)
            if prev is None or best["total"] < prev["total"]:
                msgs.append(f"🏝️ *Nuevo mejor plan: {gt['label']}*{txt}"
                            + (f" (antes {fmt_cop(prev['total'])})" if prev else "")
                            + "\n" + describe_combo(1, best, g))
                state["best"][key] = {"total": best["total"], "plan": f"{best['d1']}>{best['d2']}",
                                      "at": datetime.now().isoformat(timespec="minutes")}
    return msgs

def config_signature(cfg):
    return json.dumps({k: cfg.get(k) for k in ("scans", "group_trips")}, sort_keys=True)

def main():
    cfg = load_json(TRIPS_FILE, {})
    state = load_json(STATE_FILE, {})
    for k in ("prices", "alerts", "best"):
        state.setdefault(k, {})

    # si cambiaron los criterios, volver a avisar todo desde cero
    sig = config_signature(cfg)
    if state.get("cfg_sig") != sig:
        print("🔄 Criterios nuevos: se reinician avisos y mejores planes.")
        state["alerts"], state["best"], state["cfg_sig"] = {}, {}, sig
        for rec in state["prices"].values():
            rec.pop("last_attempt", None)  # revisar todas las fechas de nuevo
            rec.pop("checked", None)       # y no usar precios viejos hasta re-consultarlos
        send_telegram("🔄 *Planificador:* criterios nuevos, revisando de nuevo todas las fechas:\n"
                      + "\n".join(f"• {g['label']}: {fmt_date(g['from'])} → {fmt_date(g['to'])}"
                                   for g in cfg.get("group_trips", [])))

    run_start = datetime.now().isoformat(timespec="minutes")

    def progress(done, total):
        # solo lo consultado en esta corrida (lo viejo va en el resumen)
        msgs = flight_alerts(cfg, state, run_start) + best_plan_alerts(cfg, state)
        if msgs:
            send_long(f"🔔 *Planificador* ({done}/{total} consultas)\n\n" + "\n\n".join(msgs))
        save_state(state)

    total_keys = run_scan(cfg, state, progress)
    prices = state["prices"]
    covered = sum(1 for k in wanted_keys(cfg) if fresh(prices.get(k)))

    msgs = flight_alerts(cfg, state, run_start) + best_plan_alerts(cfg, state)

    summary = []
    for gt in cfg.get("group_trips", []):
        for _, g, txt in plan_variants(gt):
            combos = group_combos(g, prices)
            if combos:
                summary.append(f"🏝️ *{gt['label']}* — mejores planes{txt}:")
                summary += [describe_combo(i + 1, c, g) for i, c in enumerate(combos[:3])]
            else:
                summary.append(f"🏝️ *{gt['label']}*: aún no hay fechas donde todos vuelen{txt}. "
                               f"Sigo buscando.")
            summary.append("")
        summary += cheap_legs(gt, prices, top=10)

    now = datetime.now()
    send_summary = (now.hour >= SUMMARY_HOUR and state.get("last_summary") != str(now.date())) \
        or os.environ.get("FORCE_SUMMARY") == "1"

    sent = False
    if msgs:
        send_long("🔔 *Planificador de viajes*\n\n" + "\n\n".join(msgs))
        sent = True
    if send_summary:
        body = cheapest_lines(cfg, prices) + [""] + summary
        body.append(f"\n_Cobertura: {covered}/{total_keys} rutas-fechas con precio_")
        send_long("📋 *Resumen del planificador*\n\n" + "\n".join(body))
        state["last_summary"] = str(now.date())
        sent = True
    if not sent:
        print("Sin novedades para avisar.")

    save_state(state)

if __name__ == "__main__":
    main()
