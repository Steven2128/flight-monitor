"""Prueba rápida del scraper: CHECKS='BOG-ADZ|2027-03-08,ADZ-BOG|2027-03-15'"""
import os, sys, json
from concurrent.futures import ThreadPoolExecutor
from monitor_vuelos import get_cheapest_price

sys.stdout.reconfigure(encoding="utf-8")
checks = [c.strip() for c in os.environ.get("CHECKS", "").split(",") if c.strip()]

def run(c):
    route, iso = c.split("|")
    o, d = route.split("-")
    return c, get_cheapest_price(o, d, iso)

ok = 0
with ThreadPoolExecutor(int(os.environ.get("WORKERS", "3"))) as ex:
    for c, (price, det) in ex.map(run, checks):
        ok += bool(price)
        print(f"{'✓' if price else '✗'} {c}: {price} {json.dumps(det or {}, ensure_ascii=False)}")
print(f"\n{ok}/{len(checks)} con precio")
