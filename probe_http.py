import os, re, sys, requests
from monitor_vuelos import gf_search_url, gf_query_url, parse_results_html
sys.stdout.reconfigure(encoding="utf-8")
o, d, iso = "BOG", "ADZ", "2027-03-08"
base = gf_search_url(o, d, iso)
tfs = base.split("tfs=")[1].split("&")[0]
variants = {
    "tfs gl=CO": base,
    "tfs sin gl": f"https://www.google.com/travel/flights/search?tfs={tfs}&hl=es-419&curr=COP",
    "tfs en": f"https://www.google.com/travel/flights/search?tfs={tfs}&hl=en&curr=COP",
    "q=": gf_query_url(o, d, iso),
    "q= en": gf_query_url(o, d, iso).replace("hl=es-419", "hl=en"),
}
uas = {"chrome": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36",
       "iphone": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"}
for un, ua in uas.items():
    for name, url in variants.items():
        s = requests.Session(); s.headers.update({"User-Agent": ua, "Accept-Language": "es-CO,es;q=0.9"})
        for cookie in (None, "SOCS=CAESHAgBEhJnd3NfMjAyNDA1MjktMF9SQzIaAmVzIAEaBgiA_LyyBg; CONSENT=YES+"):
            h = {"Cookie": cookie} if cookie else {}
            try:
                r = s.get(url, headers=h, timeout=30)
                rows = parse_results_html(r.text)
                en = len(re.findall(r'aria-label="From \d', r.text))
                t = re.search(r"<title>(.*?)</title>", r.text, re.S)
                print(f"{un:6} {name:11} cookie={bool(cookie)} {r.status_code} rows={len(rows)} en={en} title={(t.group(1) if t else '')[:50]}")
            except Exception as e:
                print(un, name, e)
