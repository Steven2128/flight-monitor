"""
✈️ COLOMBIA FLIGHT PRICE MONITOR
Google Flights scraping con Playwright
Diseñado para correr una vez por ejecución (GitHub Actions lo dispara cada 30 min)
"""

import re
import sys
import json
import requests
import os
from datetime import datetime, date
from playwright.sync_api import sync_playwright

sys.stdout.reconfigure(encoding="utf-8")

# ============================================================
# 🔧 CONFIGURACIÓN
# ============================================================

TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_CHAT_ID   = os.environ["TELEGRAM_CHAT_ID"]

ROUTES      = json.loads(os.environ.get("ROUTES_JSON", "[]"))
STOP_DATE   = date.fromisoformat(os.environ.get("STOP_DATE", "2099-12-31"))
PRICES_FILE = os.environ.get("PRICES_FILE", "lowest_prices.json")

# ============================================================
# ✈️ SCRAPING GOOGLE FLIGHTS
# ============================================================

def accept_cookies(page):
    for text in ["Aceptar todo", "Accept all", "Agree", "I agree", "Aceptar"]:
        try:
            page.click(f"button:has-text('{text}')", timeout=2000)
            page.wait_for_timeout(800)
            return
        except:
            pass


PRICE_RE    = re.compile(r'COP\s*(\d{1,3}(?:[.,]\d{3})+)', re.IGNORECASE)
TIME_RE     = re.compile(r'\d{1,2}:\d{2}\s?[ap]\.?\s?m\.?', re.IGNORECASE)
DURATION_RE = re.compile(r'(\d+)\s*h(?:\s*(\d+)\s*min)?|(\d+)\s*min')
STOPS_RE    = re.compile(r'(\d+)\s*parada', re.IGNORECASE)
AIRLINES    = ["LATAM", "Avianca", "Wingo", "JetSMART", "Clic", "Satena", "Copa", "Easyfly"]

# vuelo "razonable": nacional, sin escalas eternas
MAX_FLIGHT_MINUTES = int(os.environ.get("MAX_FLIGHT_MINUTES", "480"))
HEADLESS = os.environ.get("HEADLESS", "1") != "0"  # 0 = con ventana (en CI usar xvfb-run)

def _b64(data):
    import base64
    return base64.urlsafe_b64encode(data).decode().rstrip("=")

def _vi(n):
    out = b""
    while True:
        x, n = n & 0x7f, n >> 7
        if n:
            out += bytes([x | 0x80])
        else:
            return out + bytes([x])

def _pb_s(f, b): return _vi(f << 3 | 2) + _vi(len(b)) + b
def _pb_v(f, n): return _vi(f << 3) + _vi(n)

def gf_search_url(origin, destination, iso):
    """URL de búsqueda solo ida en el formato 'tfs' que arma el propio Google Flights."""
    ap = lambda c: _pb_v(1, 1) + _pb_s(2, c.encode())
    leg = _pb_s(2, iso.encode()) + _pb_s(13, ap(origin)) + _pb_s(14, ap(destination))
    info = (_pb_v(1, 28) + _pb_v(2, 2) + _pb_s(3, leg) + _pb_v(8, 1) + _pb_v(9, 1)
            + _pb_v(14, 1) + _pb_s(16, _pb_v(1, 2**64 - 1)) + _pb_v(19, 2))
    return f"https://www.google.com/travel/flights/search?tfs={_b64(info)}&hl=es-419&gl=CO&curr=COP"

def gf_query_url(origin, destination, iso):
    from urllib.parse import quote
    q = quote(f"Flights from {origin} to {destination} on {iso} oneway")
    return f"https://www.google.com/travel/flights?q={q}&curr=COP&hl=es-419&gl=CO"

def _to_cop(s):
    return float(s.replace(".", "").replace(",", ""))

def parse_flight_row(text):
    """Texto de una fila de resultados → dict (precio, horas, aerolínea, duración, escalas)."""
    prices = PRICE_RE.findall(text)
    times = TIME_RE.findall(text)
    if not prices or len(times) < 2:
        return None
    price = _to_cop(prices[-1])
    if not 20_000 < price < 5_000_000:
        return None
    dep, arr = times[0], times[1]
    after = text[text.find(arr) + len(arr):]
    overnight = after.lstrip().startswith("+1")
    dm = DURATION_RE.search(after)
    minutes = None
    if dm:
        minutes = int(dm.group(1) or 0) * 60 + int(dm.group(2) or 0) if dm.group(1) else int(dm.group(3))
    stops = 0 if "Directo" in text else (int(STOPS_RE.search(text).group(1)) if STOPS_RE.search(text) else None)
    airline = next((a for a in AIRLINES if a.lower() in text.lower()), None)
    if not airline:
        for line in after.split("\n"):
            line = line.strip(" +1–-·\t")
            if line and not line[0].isdigit():
                airline = line.split("·")[0].split("Operado por")[0].strip() or None
                break
    return {"price": price, "dep_time": dep, "arr_time": arr, "overnight": overnight,
            "minutes": minutes, "stops": stops, "airline": airline}

def _results_ready(page, timeout):
    try:
        page.locator("li").filter(has_text="COP").first.wait_for(timeout=timeout)
        return True
    except Exception:
        return False

def _fill_form(page, origin, destination):
    """Si Google muestra la portada en vez de resultados, llenar origen/destino y buscar."""
    for label, code in (("Desde", origin), ("dónde quieres", destination)):
        box = page.locator(f'input[aria-label*="{label}"]').first
        box.click(timeout=5000)
        page.wait_for_timeout(400)
        page.keyboard.press("Control+A")
        page.keyboard.type(code, delay=60)
        page.wait_for_timeout(1500)
        page.locator('li[role="option"]').filter(has_text=code).first.click(timeout=5000)
        page.wait_for_timeout(600)
    page.locator('button[aria-label*="Buscar"], button:has-text("Buscar")').first.click(timeout=5000)

def _load_results(page, origin, destination, dep_date):
    for url in (gf_search_url(origin, destination, dep_date), gf_query_url(origin, destination, dep_date)):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            print(f"    ⚠️  carga: {str(e)[:80]}")
            continue
        accept_cookies(page)
        if _results_ready(page, 15000):
            return True
        if page.locator("text=Se produjo un error").count() > 0:
            try:
                page.click("text=Volver a cargar", timeout=5000)
                if _results_ready(page, 15000):
                    return True
            except Exception:
                pass
        if page.locator("text=Se produjo un error").count() == 0:
            try:  # portada sin resultados: usar el formulario
                _fill_form(page, origin, destination)
                if _results_ready(page, 20000):
                    return True
            except Exception as e:
                print(f"    ⚠️  formulario: {str(e)[:80]}")
    return False

def _scrape_once(pw, origin, destination, dep_date, tag):
    """Carga Google Flights → pestaña 'Más económicos' → lee vuelo por vuelo."""
    browser = pw.chromium.launch(
        headless=HEADLESS, channel="chromium",  # headless nuevo: Google bloquea el viejo
        args=["--no-sandbox", "--disable-dev-shm-usage",
              "--disable-blink-features=AutomationControlled"]
    )
    # user-agent coherente con la versión real (si no, no cuadra con los client hints)
    major = browser.version.split(".")[0]
    ctx = browser.new_context(
        user_agent=(
            "Mozilla/5.0 (X11; Linux x86_64) " if sys.platform.startswith("linux") else
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        ) + f"AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36",
        locale="es-CO",
        timezone_id="America/Bogota",
        viewport={"width": 1366, "height": 900},
        extra_http_headers={"Accept-Language": "es-CO,es;q=0.9"},
    )
    page = ctx.new_page()
    price, details = None, None

    try:
        if not _load_results(page, origin, destination, dep_date):
            page.screenshot(path=f"debug_{origin}_{destination}_{dep_date}_{tag}.png")
            browser.close()
            return None, None

        # pestaña "Más económicos" (ordena por precio)
        try:
            tab = page.get_by_role("tab").filter(has_text="Más económicos")
            if tab.count():
                tab.first.click(timeout=5000)
                page.wait_for_timeout(3500)
        except Exception:
            pass
        # desplegar todos los vuelos
        try:
            more = page.locator("button, [role=button]").filter(has_text=re.compile("más vuelos", re.I))
            if more.count():
                more.first.click(timeout=5000)
                page.wait_for_timeout(3000)
        except Exception:
            pass

        rows, seen = [], set()
        for li in page.locator("li").filter(has_text="COP").all():
            try:
                r = parse_flight_row(li.inner_text(timeout=2000))
            except Exception:
                r = None
            if r:
                k = (r["dep_time"], r["arr_time"], r["airline"], r["price"])
                if k not in seen:
                    seen.add(k)
                    rows.append(r)

        if rows:
            price, details = pick_best(rows, page.url)
        else:
            page.screenshot(path=f"debug_{origin}_{destination}_{dep_date}_{tag}.png")

    except Exception as e:
        print(f"    ⚠️  Error: {e}")
        try:
            page.screenshot(path=f"debug_{origin}_{destination}_{dep_date}_{tag}.png")
        except Exception:
            pass

    browser.close()
    return price, details

# ------------------------------------------------------------
# Vía HTTP directa: Google entrega los vuelos ya armados en el HTML
# (cada fila trae un aria-label "Desde N pesos colombianos. Vuelo de ...").
# Es mucho más rápido y Google no lo bloquea como al navegador automatizado.
# ------------------------------------------------------------

_LABEL_RE = re.compile(r'aria-label="(Desde \d+ pesos colombianos[^"]*)"')
_T = r'(\d{1,2}:\d{2}\s?[ap]\.?\s?m\.?)'
_ROW_RE = re.compile(
    r'Desde (\d+) pesos colombianos.*?Vuelo (sin escalas )?de (.+?)(?: con (\d+) escalas?)?\.\s.*?'
    r'Sale de .+? el \w+, (\w+ \d+) a las ' + _T + r' y llega a .+? el \w+, (\w+ \d+) a las ' + _T +
    r'.*?Duración total: (?:(\d+) h)?\s*(?:(\d+) min)?', re.S)

# la misma fila en inglés (a veces Google responde en inglés a IPs de fuera de Colombia)
_LABEL_EN_RE = re.compile(r'aria-label="(From \d+ Colombian pesos[^"]*)"')
_TE = r'(\d{1,2}:\d{2}\s?[AP]M)'
_ROW_EN_RE = re.compile(
    r'From (\d+) Colombian pesos.*?(Nonstop|(\d+) stops?) flight with (.+?)\.\s.*?'
    r'Leaves .+? at ' + _TE + r' on \w+, (\w+ \d+) and arrives at .+? at ' + _TE + r' on \w+, (\w+ \d+)\.'
    r'\s*Total duration (?:(\d+) hr)?\s*(?:(\d+) min)?', re.S)

UA_DESKTOP = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36")
UA_IPHONE = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 "
             "(KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1")
CONSENT = "SOCS=CAESHAgBEhJnd3NfMjAyNDA1MjktMF9SQzIaAmVzIAEaBgiA_LyyBg; CONSENT=YES+"
HTTP_ATTEMPTS = int(os.environ.get("HTTP_ATTEMPTS", "8"))

def parse_results_html(text):
    import html as _html
    rows, seen = [], set()
    for lab in _LABEL_RE.findall(text):
        lab = _html.unescape(lab).replace("\u202f", " ").replace("\xa0", " ")
        m = _ROW_RE.search(lab)
        if not m:
            continue
        price, direct, airline, stops, d1, dep, d2, arr, h, mi = m.groups()
        r = {"price": float(price), "airline": airline.strip(), "stops": 0 if direct else int(stops or 0),
             "dep_time": dep, "arr_time": arr, "overnight": d1 != d2,
             "minutes": int(h or 0) * 60 + int(mi or 0)}
        k = (r["price"], r["airline"], dep, arr)
        if k not in seen:
            seen.add(k)
            rows.append(r)
    for lab in _LABEL_EN_RE.findall(text):
        lab = _html.unescape(lab).replace("\u202f", " ").replace("\xa0", " ")
        m = _ROW_EN_RE.search(lab)
        if not m:
            continue
        price, kind, stops, airline, dep, d1, arr, d2, h, mi = m.groups()
        dep = dep.replace("AM", "a.m.").replace("PM", "p.m.")
        arr = arr.replace("AM", "a.m.").replace("PM", "p.m.")
        r = {"price": float(price), "airline": airline.strip(),
             "stops": 0 if kind == "Nonstop" else int(stops or 0),
             "dep_time": dep, "arr_time": arr, "overnight": d1 != d2,
             "minutes": int(h or 0) * 60 + int(mi or 0)}
        k = (r["price"], r["airline"], dep, arr)
        if k not in seen:
            seen.add(k)
            rows.append(r)
    return rows

def pick_best(rows, url):
    """El más barato 'razonable' (sin llegar al día siguiente ni escalas eternas)."""
    if not rows:
        return None, None
    ok = [r for r in rows if not r["overnight"]
          and (r["minutes"] is None or r["minutes"] <= MAX_FLIGHT_MINUTES)]
    best = min(ok or rows, key=lambda r: r["price"])
    latam = [r["price"] for r in ok if (r["airline"] or "").upper() == "LATAM"]
    return best["price"], {
        "source":      "Google Flights",
        "url":         url,
        "dep_time":    best["dep_time"],
        "arr_time":    best["arr_time"],
        "airline":     ("+1 " if best["overnight"] else "") + (best["airline"] or ""),
        "minutes":     best["minutes"],
        "stops":       best["stops"],
        "latam_price": min(latam) if latam else None,
        "n_flights":   len(rows),
    }

def _http_variants(origin, destination, dep_date):
    """Google responde distinto según idioma/agente/cookies: se rota entre formas que funcionan."""
    tfs_url = gf_search_url(origin, destination, dep_date)
    q_url = gf_query_url(origin, destination, dep_date)
    en = lambda u: u.replace("hl=es-419", "hl=en").replace("&gl=CO", "")
    return [
        (tfs_url, UA_DESKTOP, None),
        (en(q_url), UA_IPHONE, None),
        (en(tfs_url), UA_IPHONE, CONSENT),
        (en(q_url), UA_IPHONE, CONSENT),
        (tfs_url, UA_IPHONE, CONSENT),
        (q_url, UA_DESKTOP, CONSENT),
    ]

def _scrape_http(origin, destination, dep_date, attempts=None):
    import time, random
    variants = _http_variants(origin, destination, dep_date)
    for i in range(attempts or HTTP_ATTEMPTS):
        url, ua, cookie = variants[i % len(variants)]
        headers = {"User-Agent": ua, "Accept-Language": "es-CO,es;q=0.9"}
        if cookie:
            headers["Cookie"] = cookie
        try:
            r = requests.get(url, headers=headers, timeout=40)
            if r.status_code == 200:
                rows = parse_results_html(r.text)
                if rows:
                    return pick_best(rows, variants[0][0])
                if os.environ.get("SCRAPE_DEBUG"):
                    title = re.search(r"<title>(.*?)</title>", r.text, re.S)
                    print(f"    🐞 intento {i + 1}: {title.group(1)[:60] if title else None}")
            else:
                print(f"    ⚠️  HTTP {r.status_code}")
        except Exception as e:
            print(f"    ⚠️  HTTP: {str(e)[:80]}")
        time.sleep(1.5 + random.random() * 2)
    return None, None

def get_cheapest_price(origin, destination, dep_date, max_attempts=2):
    """Primero por HTTP directo; si no sale nada, con el navegador."""
    price, details = _scrape_http(origin, destination, dep_date)
    if price:
        return price, details
    if os.environ.get("BROWSER_FALLBACK", "1") == "0":
        return None, None
    print("    ↻ HTTP sin resultados, probando con navegador...")
    with sync_playwright() as pw:
        for attempt in range(1, max_attempts + 1):
            price, details = _scrape_once(pw, origin, destination, dep_date, f"a{attempt}")
            if price:
                return price, details
            if attempt < max_attempts:
                print(f"    ↻ sin resultados, reintentando ({attempt}/{max_attempts})...")
    return None, None

# ============================================================
# 🟣 WINGO.COM (precio directo de la aerolínea)
# ============================================================

WINGO_ALERT_BELOW = float(os.environ.get("WINGO_ALERT_BELOW", "100000"))

_MESES_ES = {"ene": 1, "feb": 2, "mar": 3, "abr": 4, "may": 5, "jun": 6,
             "jul": 7, "ago": 8, "sep": 9, "oct": 10, "nov": 11, "dic": 12}
WINGO_STRIP_RE = re.compile(
    r"(?:Lun|Mar|Mié|Jue|Vie|Sáb|Dom)\s+(\d{1,2})\s+([A-Za-z]{3})\s+"
    r"(?:\$\s*([\d.,]+)\s*COP|Sin Vuelos)", re.IGNORECASE)

def wingo_url(origin, destination, iso):
    return f"https://booking.wingo.com/es/search/{origin}/{destination}/{iso}/1/0/0/1/COP/0/0"

def parse_wingo_strip(text, center_iso):
    """Tira de fechas de wingo.com → {iso: precio o None (sin vuelos)}."""
    c = date.fromisoformat(center_iso)
    out = {}
    for day, mon, price in WINGO_STRIP_RE.findall(text):
        m = _MESES_ES.get(mon.lower())
        if not m:
            continue
        y = c.year + (1 if m - c.month < -6 else -1 if m - c.month > 6 else 0)  # cruce de año
        iso = date(y, m, int(day)).isoformat()
        out[iso] = float(price.replace(",", "").replace(".", "")) if price else None
    return out

def wingo_prices(origin, destination, dates, attempts=2):
    """Precio más barato por día en wingo.com para las fechas pedidas.
    Cada carga muestra ~7 días alrededor de la fecha buscada."""
    wanted = sorted(set(dates))
    found = {}
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, channel="chromium", args=[
            "--no-sandbox", "--disable-dev-shm-usage",
            "--disable-blink-features=AutomationControlled"])
        ctx = browser.new_context(
            user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"),
            locale="es-CO", timezone_id="America/Bogota",
            viewport={"width": 1366, "height": 900})
        page = ctx.new_page()
        while True:
            missing = [d for d in wanted if d not in found]
            if not missing:
                break
            # centrar la búsqueda 3 días después de la primera fecha faltante
            center = min(date.fromisoformat(missing[0]).toordinal() + 3,
                         date.fromisoformat(wanted[-1]).toordinal())
            center = date.fromordinal(center).isoformat()
            got = {}
            for _ in range(attempts):
                try:
                    page.goto(wingo_url(origin, destination, center),
                              wait_until="domcontentloaded", timeout=60000)
                    page.wait_for_selector("text=COP", timeout=30000)
                    page.wait_for_timeout(4000)
                    got = parse_wingo_strip(page.inner_text("body"), center)
                    if got:
                        break
                except Exception as e:
                    print(f"    ⚠️  Wingo {center}: {e}")
            if missing[0] not in got:
                # no se pudo leer esa fecha: marcarla para no quedar en bucle
                got[missing[0]] = "error"
            found.update(got)
        browser.close()
    return {d: found.get(d) for d in wanted}

# ============================================================
# 📲 TELEGRAM
# ============================================================

def send_telegram(message):
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            json={
                "chat_id":    TELEGRAM_CHAT_ID,
                "text":       message,
                "parse_mode": "Markdown",  # soporta *negrita* y _cursiva_
            },
            timeout=10,
        )
        if r.status_code != 200:
            print(f"    ⚠️  Telegram HTTP {r.status_code}: {r.text}")
        return r.status_code == 200
    except Exception as e:
        print(f"    ⚠️  Telegram error: {e}")
        return False

# ============================================================
# 💾 GUARDAR/CARGAR MÍNIMOS
# ============================================================

def load_prices():
    if os.path.exists(PRICES_FILE):
        with open(PRICES_FILE) as f:
            return json.load(f)
    return {}

def save_prices(data):
    with open(PRICES_FILE, "w") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

# ============================================================
# 🔁 CHEQUEO PRINCIPAL (corre una sola vez)
# ============================================================

NOTIFY_MODE = os.environ.get("NOTIFY_MODE", "always")   # "changes" = solo si hay novedades
WORKERS     = int(os.environ.get("WORKERS", "3"))

DIAS = ["lun", "mar", "mié", "jue", "vie", "sáb", "dom"]

def check_prices():
    from concurrent.futures import ThreadPoolExecutor

    if not os.path.exists(PRICES_FILE):
        save_prices({})

    if date.today() > STOP_DATE:
        print("✅ Monitoreo terminado (pasó STOP_DATE).")
        return

    now = datetime.now()
    print(f"[{now.strftime('%Y-%m-%d %H:%M')}] Revisando precios...")
    records = load_prices()
    alerts  = records.setdefault("_alerts", {})

    routes = []
    for route in ROUTES:
        if date.fromisoformat(route["date"]) < date.today():
            print(f"  ⏭️  {route['label']} ({route['date']}) ya pasó, se omite.")
        else:
            routes.append(route)

    def fetch(route):
        try:
            return get_cheapest_price(route["origin"], route["destination"], route["date"])
        except Exception as e:
            print(f"  ⚠️ {route['date']}: {e}")
            return None, None

    with ThreadPoolExecutor(WORKERS) as ex:
        results = list(ex.map(fetch, routes))

    target_hits, blocks, compact = [], [], []

    for route, (price, details) in zip(routes, results):
        key = f"{route['origin']}-{route['destination']}-{route['date']}"
        d   = date.fromisoformat(route["date"])
        day = f"{DIAS[d.weekday()]} {d.day}/{d.month}"
        od  = f"{route['origin']}→{route['destination']}"

        if price is None:
            print(f"  🔍 {od} {route['date']}: sin resultados.")
            compact.append(f"❓ {day} {od}: sin resultados")
            continue

        prev    = records.get(key, {}).get("price")
        history = records.get(key, {}).get("history", [])
        fmt_price = f"$ {price:,.0f} COP"
        fmt_prev  = f"$ {prev:,.0f} COP" if prev else "ninguno aún"
        print(f"  🔍 {od} {route['date']}: {fmt_price}  (mínimo anterior: {fmt_prev})")

        is_new_min = prev is None or price < prev
        if is_new_min:
            history = (history + [{
                "price":    price,
                "airline":  details.get("airline"),
                "found_at": str(now),
            }])[-5:]
            records[key] = {
                "price":    price,
                "details":  details,
                "found_at": str(now),
                "history":  history,
            }
            print("     → 🆕 NUEVO MÍNIMO guardado")

        alert_below = route.get("alert_below")
        hit_target  = alert_below is not None and price <= alert_below
        new_target  = hit_target and price < alerts.get(key, float("inf"))
        if new_target:
            alerts[key] = price

        dep_time = details.get("dep_time") or ""
        arr_time = details.get("arr_time") or ""
        airline  = " ".join((details.get("airline") or "no disponible").split())
        mark = "🎯" if hit_target else ("🆕" if is_new_min else "•")
        compact.append(f"{mark} {day} {od}: $ {price:,.0f} {airline} {dep_time}")

        if not (new_target or is_new_min):
            continue
        if new_target:
            target_hits.append(f"{od} {day}: {fmt_price} ({airline} {dep_time})")
            tag = f"🎯 *PRECIO OBJETIVO* (≤ $ {alert_below:,.0f})"
        else:
            tag = "🚨 *NUEVO MÍNIMO*"
        safe_url = details["url"].replace("_", "%5F").replace("*", "%2A")
        blocks.append("\n".join([
            tag,
            f"✈️ {od} — 📅 {day} ({route['date']})",
            f"🕐 {dep_time} → {arr_time} · 🏷️ {airline}",
            f"💰 {fmt_price} (mínimo antes: {fmt_prev})",
            f"🔗 {safe_url}",
            "",
        ]))

    # ---- 🟣 Wingo directo: solo avisa si queda en WINGO_ALERT_BELOW o menos ----
    wingo_compact = []
    by_pair = {}
    for route in routes:
        by_pair.setdefault((route["origin"], route["destination"]), []).append(route["date"])
    for (o, dst), dates in by_pair.items():
        try:
            wp = wingo_prices(o, dst, dates)
        except Exception as e:
            print(f"  ⚠️ Wingo {o}-{dst}: {e}")
            continue
        parts = []
        for iso, wprice in wp.items():
            d = date.fromisoformat(iso)
            day = f"{DIAS[d.weekday()]} {d.day}/{d.month}"
            if not isinstance(wprice, float):
                parts.append(f"{d.day}/{d.month} {'sin vuelos' if wprice is None else '?'}")
                continue
            parts.append(f"{d.day}/{d.month} $ {wprice:,.0f}")
            print(f"  🟣 Wingo.com {o}→{dst} {iso}: $ {wprice:,.0f}")
            wkey = f"WINGO-{o}-{dst}-{iso}"
            if wprice <= WINGO_ALERT_BELOW and wprice < alerts.get(wkey, float("inf")):
                alerts[wkey] = wprice
                target_hits.append(f"🟣 Wingo.com {o}→{dst} {day}: $ {wprice:,.0f} COP")
                blocks.append("\n".join([
                    f"🟣 *WINGO.COM ≤ $ {WINGO_ALERT_BELOW:,.0f}*",
                    f"✈️ {o}→{dst} — 📅 {day} ({iso})",
                    f"💰 $ {wprice:,.0f} COP (precio directo en la aerolínea)",
                    f"🔗 {wingo_url(o, dst, iso).replace('_', '%5F')}",
                    "",
                ]))
        wingo_compact.append(f"🟣 Wingo.com {o}→{dst}: " + " · ".join(parts))

    save_prices(records)

    if NOTIFY_MODE == "changes" and not blocks:
        print("  Sin novedades, no se envía Telegram.")
        return

    lines = [f"✈️ *Monitor de vuelos*\n_{now.strftime('%Y-%m-%d %H:%M')}_\n"]
    if target_hits:
        lines.append("🎯🎯 *¡VUELO EN TU PRECIO OBJETIVO!* 🎯🎯\n" + "\n".join(target_hits) + "\n")
    lines += blocks
    lines.append("📋 *Todas las fechas (precio actual):*\n" + "\n".join(compact + wingo_compact))

    ok = send_telegram("\n".join(lines)[:4000])
    print(f"  Telegram: {'✅ enviado' if ok else '⚠️ falló'}")

if __name__ == "__main__":
    check_prices()
