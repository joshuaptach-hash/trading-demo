"""Wohnungssuche Nürnberg: neue ImmoScout24-Angebote holen, nach Lage bewerten, melden.

Ablauf bei jedem Lauf:
1. Angebote im Umkreis der Innenstadt über die Mobile-Schnittstelle von ImmoScout24 holen
   (dieselbe, die die App nutzt; Ansatz aus dem Open-Source-Projekt flathunter).
2. Jede Wohnung verorten und Wege schätzen: zu Fuß in die Innenstadt, mit dem Rad zur Ohm
   und zur Arbeit. Luftlinie mal Umwegfaktor, kein Routing.
3. Harte Grenzen prüfen, Punkte vergeben, mit der aktuellen Wohnung vergleichen.
4. Nur neue Treffer melden: Konsole, Markdown-Datei (für den Vault) und optional Telegram.

Aufruf:
    python suche.py                 # normaler Lauf
    python suche.py --alle          # auch schon gesehene Angebote zeigen
    python suche.py --demo FILE     # Antwort aus Datei statt Netz (zum Testen)

Telegram (optional): Umgebungsvariablen TELEGRAM_TOKEN und TELEGRAM_CHAT_ID setzen.
"""
import argparse
import json
import math
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

ORDNER = Path(__file__).resolve().parent
CONFIG = ORDNER / "config.json"
CONFIG_LOKAL = ORDNER / "config.lokal.json"  # persönliche Orte, nicht im Repo
GESEHEN = ORDNER / "gesehen.json"
ORTE_CACHE = ORDNER / "orte_cache.json"
TREFFER_MD = ORDNER / "Treffer Wohnungssuche.md"

IS24_API = "https://api.mobile.immobilienscout24.de/search/list"
IS24_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json",
    "User-Agent": "ImmoScout_27.3_26.0_._",
}
NOMINATIM = "https://nominatim.openstreetmap.org/search"
NOMINATIM_UA = "wohnungssuche-skript/1.0 (privat)"

# Schätzwerte für Wege in der Stadt
FUSS_KMH, FUSS_UMWEG = 4.8, 1.3
RAD_KMH, RAD_UMWEG = 15.0, 1.25


# ---------- Hilfen ----------

def lade_json(pfad, standard):
    try:
        return json.loads(pfad.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return standard


def speichere_json(pfad, daten):
    pfad.write_text(json.dumps(daten, ensure_ascii=False, indent=2), encoding="utf-8")


def http(url, daten=None, headers=None, timeout=30):
    body = json.dumps(daten).encode() if daten is not None else None
    req = urllib.request.Request(url, data=body, headers=headers or {},
                                 method="POST" if body else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def zahl(text):
    """'1.050 €' -> 1050.0, '42,5 m²' -> 42.5, '2 Zi.' -> 2.0"""
    if text is None:
        return None
    m = re.search(r"\d[\d.]*(?:,\d+)?", str(text))
    if not m:
        return None
    return float(m.group(0).replace(".", "").replace(",", "."))


def km(a, b):
    """Luftlinie in km zwischen (lat, lon)-Paaren."""
    r = 6371.0
    p1, p2 = math.radians(a[0]), math.radians(b[0])
    dp, dl = p2 - p1, math.radians(b[1] - a[1])
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def fuss_min(a, b):
    return km(a, b) * FUSS_UMWEG / FUSS_KMH * 60


def rad_min(a, b):
    return km(a, b) * RAD_UMWEG / RAD_KMH * 60


# ---------- Verorten ----------

def geocode(adresse, cache):
    if adresse in cache:
        return cache[adresse]
    url = NOMINATIM + "?" + urllib.parse.urlencode(
        {"q": adresse, "format": "json", "limit": 1, "countrycodes": "de"})
    try:
        res = http(url, headers={"User-Agent": NOMINATIM_UA})
    except Exception as e:  # Netzfehler: nicht cachen, nächstes Mal erneut
        print(f"  Verorten fehlgeschlagen ({adresse}): {e}", file=sys.stderr)
        return None
    finally:
        time.sleep(1.1)  # Nominatim erlaubt 1 Anfrage pro Sekunde
    punkt = [float(res[0]["lat"]), float(res[0]["lon"])] if res else None
    cache[adresse] = punkt
    return punkt


def orte_verorten(cfg, cache):
    punkte = {}
    for key, ort in cfg["orte"].items():
        if "lat" in ort and "lon" in ort:
            punkte[key] = (ort["lat"], ort["lon"])
            continue
        p = geocode(ort["adresse"], cache)
        if not p:
            sys.exit(f"Ort '{ort['name']}' nicht gefunden. Trag lat/lon in config.json ein.")
        punkte[key] = tuple(p)
    return punkte


# ---------- ImmoScout ----------

def is24_url(cfg, zentrum, seite, extra=None):
    s = cfg["suche"]
    params = {
        "searchType": "radius",
        "realestatetype": "apartmentrent",
        "geocoordinates": f"{zentrum[0]:.5f};{zentrum[1]:.5f};{s['radius_km']}",
        "price": f"-{s['max_warmmiete']}",
        "pricetype": "calculatedtotalrent",  # Warmmiete
        "livingspace": f"{s['min_qm']}-",
        "numberofrooms": f"{s['min_zimmer']}-",
        "exclusioncriteria": "swapflat",
        "sorting": "-firstactivation",  # neueste zuerst
        "pagesize": 50,
        "pagenumber": seite,
        **(extra or {}),
    }
    return IS24_API + "?" + urllib.parse.urlencode(params)


def angebot_aus_item(item):
    attr = {}
    for a in item.get("attributes") or []:
        wert = a.get("value") or ""
        if "€" in wert:
            attr.setdefault("preis", zahl(wert))
        elif "m²" in wert:
            attr["qm"] = zahl(wert)
        elif "Zi" in wert:
            attr["zimmer"] = zahl(wert)
    adr = item.get("address") or {}
    lat, lon = adr.get("lat"), adr.get("lon")
    return {
        "id": str(item.get("id")),
        "titel": item.get("title", "").strip(),
        "adresse": adr.get("line", ""),
        "punkt": (float(lat), float(lon)) if lat and lon else None,
        "preis": attr.get("preis"),
        "qm": attr.get("qm"),
        "zimmer": attr.get("zimmer"),
        "url": f"https://www.immobilienscout24.de/expose/{item.get('id')}",
    }


def seiten_holen(cfg, zentrum, extra=None):
    seiten = []
    for nr in range(1, cfg["suche"].get("max_seiten", 3) + 1):
        daten = http(is24_url(cfg, zentrum, nr, extra),
                     daten={"supportedResultListType": [], "userData": {}},
                     headers=IS24_HEADERS)
        seiten.append(daten)
        if nr * 50 >= daten.get("totalResults", 0):
            break
        time.sleep(2)
    return seiten


def ids_aus(seiten):
    return {str((e.get("item") or {}).get("id")) for d in seiten
            for e in d.get("resultListItems") or [] if e.get("type") == "EXPOSE_RESULT"}


def angebote_holen(cfg, zentrum, demo=None):
    """Alle Angebote holen; zweite Abfrage mit Balkon-Filter markiert Balkon-Wohnungen."""
    if demo:
        daten = json.loads(Path(demo).read_text(encoding="utf-8"))
        seiten, balkon = [daten], set(map(str, daten.get("balkon_ids", [])))
    else:
        seiten = seiten_holen(cfg, zentrum)
        balkon = set()
        if cfg.get("bonus_balkon"):
            time.sleep(2)
            try:
                balkon = ids_aus(seiten_holen(cfg, zentrum, {"equipment": "balcony"}))
            except Exception as e:  # Bonus ist optional, Suche läuft trotzdem
                print(f"Balkon-Abfrage fehlgeschlagen: {e}", file=sys.stderr)
    angebote = []
    for daten in seiten:
        for e in daten.get("resultListItems") or []:
            if e.get("type") == "EXPOSE_RESULT":
                a = angebot_aus_item(e.get("item") or {})
                titel = a["titel"].lower()
                a["balkon"] = a["id"] in balkon or any(
                    w in titel for w in ("balkon", "loggia", "terrasse", "dachterrasse"))
                angebote.append(a)
    return angebote


# ---------- Bewerten ----------

def linear(wert, gut, schlecht):
    """100 Punkte bei 'gut' oder besser, 0 bei 'schlecht' oder schlechter."""
    if wert is None:
        return 0.0
    if gut == schlecht:
        return 100.0
    anteil = (schlecht - wert) / (schlecht - gut)
    return max(0.0, min(1.0, anteil)) * 100


def wege(punkt, orte):
    return {
        "fuss_innenstadt": fuss_min(punkt, orte["innenstadt"]),
        "rad_ohm": rad_min(punkt, orte["ohm"]),
        "rad_schaeffler": rad_min(punkt, orte["schaeffler"]),
    }


def gesamtkosten(a, cfg):
    """Warmmiete + geschätzter Strom, vergleichbar mit der heutigen Gesamtsumme."""
    return None if a.get("preis") is None else a["preis"] + cfg.get("strom_monat", 0)


def bewerten(a, w, cfg):
    g, gew, s = cfg["grenzen"], cfg["gewichte"], cfg["suche"]
    teil = {
        "innenstadt": linear(w["fuss_innenstadt"], 5, g["max_fuss_innenstadt_min"]),
        "ohm": linear(w["rad_ohm"], 3, g["max_rad_ohm_min"]),
        "schaeffler": linear(w["rad_schaeffler"], 5, g["max_rad_schaeffler_min"]),
        "preis": linear(gesamtkosten(a, cfg), (cfg.get("aktuelle_miete") or s["max_warmmiete"]) * 2 / 3,
                        s["max_warmmiete"] + cfg.get("strom_monat", 0)),
        "flaeche": linear(a.get("qm"), cfg["aktuelle_wohnung_qm"] + 20, s["min_qm"]),
    }
    summe = sum(gew.values()) or 1
    punkte = sum(teil[k] * gew[k] for k in gew) / summe
    if a.get("balkon"):
        punkte += cfg.get("bonus_balkon", 0)
    return round(min(100.0, punkte), 1)


def ausschlussgrund(a, w, cfg):
    g, s = cfg["grenzen"], cfg["suche"]
    text = f"{a['titel']} {a['adresse']}".lower()
    for wort in cfg.get("ausschluss_woerter", []):
        if wort in text:
            return f"Stichwort '{wort}'"
    if a.get("preis") and a["preis"] > s["max_warmmiete"]:
        return "zu teuer"
    if a.get("qm") and a["qm"] < s["min_qm"]:
        return "zu klein"
    if w is None:
        return None
    if w["fuss_innenstadt"] > g["max_fuss_innenstadt_min"]:
        return "zu weit von der Innenstadt"
    if w["rad_ohm"] > g["max_rad_ohm_min"]:
        return "zu weit von der Ohm"
    if w["rad_schaeffler"] > g["max_rad_schaeffler_min"]:
        return "zu weit von der Arbeit"
    return None


# ---------- Ausgabe ----------

def zeile_text(a, basis, miete_jetzt=None):
    w = a["wege"]
    preis = f"{a['preis']:.0f} € warm" if a.get("preis") else "Preis ?"
    if a.get("preis") and miete_jetzt:
        preis += f" + Strom = ~{a['gesamt']:.0f} € (spart ~{miete_jetzt - a['gesamt']:.0f} €/Monat)"
    qm = f"{a['qm']:.0f} m²" if a.get("qm") else "? m²"
    zi = f"{a['zimmer']:g} Zi." if a.get("zimmer") else ""
    if a.get("balkon"):
        zi += ", Balkon"
    diff = a["punkte"] - basis
    lage = "ungefähre Lage (nur Stadtteil)" if a["lage_ungefaehr"] else "Lage aus Adresse"
    return (
        f"{a['punkte']:.0f} Punkte ({diff:+.0f} ggü. jetzt) | {a['titel']}\n"
        f"  {preis}, {qm} {zi} | {a['adresse']}\n"
        f"  Fuß Innenstadt ~{w['fuss_innenstadt']:.0f} min, Rad Ohm ~{w['rad_ohm']:.0f} min, "
        f"Rad Arbeit ~{w['rad_schaeffler']:.0f} min ({lage})\n"
        f"  {a['url']}"
    )


def fmt(x):
    return "?" if x is None else f"{x:g}".replace(".", ",")


def markdown_anhaengen(treffer, basis, basis_wege):
    neu = not TREFFER_MD.exists()
    heute = datetime.now().strftime("%Y-%m-%d")
    with TREFFER_MD.open("a", encoding="utf-8") as f:
        if neu:
            f.write(
                "---\ntags: [wohnungssuche, nürnberg]\n"
                f"erstellt: {heute}\nstatus: aktiv\n---\n\n"
                "# Treffer Wohnungssuche\n\n"
                "Zugehörig: [[Wohnungssuche Nürnberg]]\n\n"
                f"Vergleichswert aktuelle Wohnung: {basis:.0f} Punkte, "
                f"Fuß Innenstadt ~{basis_wege['fuss_innenstadt']:.0f} min, "
                f"Rad Ohm ~{basis_wege['rad_ohm']:.0f} min, "
                f"Rad Arbeit ~{basis_wege['rad_schaeffler']:.0f} min.\n\n"
                "| Datum | Punkte | Warm | m² | Zi. | Adresse | Fuß Innenstadt | Rad Ohm | Rad Arbeit | Balkon | Link | Status |\n"
                "|---|---|---|---|---|---|---|---|---|---|---|---|\n"
            )
        for a in treffer:
            w = a["wege"]
            f.write(
                f"| {heute} | {a['punkte']:.0f} | {fmt(a.get('preis'))} € | {fmt(a.get('qm'))} | "
                f"{fmt(a.get('zimmer'))} | {a['adresse'].replace('|', '/')} | "
                f"{w['fuss_innenstadt']:.0f} min | {w['rad_ohm']:.0f} min | "
                f"{w['rad_schaeffler']:.0f} min | {'ja' if a.get('balkon') else '–'} | [Exposé]({a['url']}) | neu |\n"
            )


def telegram(text):
    token, chat = os.environ.get("TELEGRAM_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not (token and chat):
        return
    try:
        http(f"https://api.telegram.org/bot{token}/sendMessage",
             daten={"chat_id": chat, "text": text, "disable_web_page_preview": True},
             headers={"Content-Type": "application/json"})
    except Exception as e:
        print(f"Telegram fehlgeschlagen: {e}", file=sys.stderr)


# ---------- Hauptlauf ----------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--alle", action="store_true", help="auch gesehene Angebote zeigen")
    ap.add_argument("--demo", help="JSON-Antwort aus Datei statt ImmoScout abfragen")
    args = ap.parse_args()

    cfg = lade_json(CONFIG, None)
    # Persönliche Orte (Wohnung, Arbeit) kommen aus config.lokal.json
    # oder in GitHub Actions aus dem Secret WOHNUNGSSUCHE_ORTE (gleiches JSON-Format).
    lokal = lade_json(CONFIG_LOKAL, {})
    if os.environ.get("WOHNUNGSSUCHE_ORTE"):
        lokal = json.loads(os.environ["WOHNUNGSSUCHE_ORTE"])
    cfg["orte"].update(lokal.get("orte", {}))
    if lokal.get("aktuelle_miete"):
        cfg["aktuelle_miete"] = lokal["aktuelle_miete"]
    cache = lade_json(ORTE_CACHE, {})
    gesehen = set(lade_json(GESEHEN, []))

    orte = orte_verorten(cfg, cache)
    basis_wege = wege(orte["jetzt"], orte)
    # aktuelle_miete enthält Strom schon; bewerten() rechnet ihn bei 'preis' dazu
    jetzt_preis = cfg["aktuelle_miete"] - cfg.get("strom_monat", 0) if cfg.get("aktuelle_miete") else None
    basis = bewerten({"preis": jetzt_preis, "qm": cfg["aktuelle_wohnung_qm"]},
                     basis_wege, cfg)
    # Lage wie jetzt: Grenzen = heutige Wege + Toleranz (falls gesetzt)
    tol = cfg["grenzen"].get("toleranz_ggue_jetzt_min")
    if tol is not None:
        g = cfg["grenzen"]
        g["max_fuss_innenstadt_min"] = basis_wege["fuss_innenstadt"] + tol
        g["max_rad_ohm_min"] = basis_wege["rad_ohm"] + tol
        g["max_rad_schaeffler_min"] = basis_wege["rad_schaeffler"] + tol
        print(f"Grenzen wie jetzt +{tol} min: Fuß Innenstadt {g['max_fuss_innenstadt_min']:.0f}, "
              f"Rad Ohm {g['max_rad_ohm_min']:.0f}, Rad Arbeit {g['max_rad_schaeffler_min']:.0f} min")

    angebote = angebote_holen(cfg, orte[cfg["suche"]["mittelpunkt"]], args.demo)
    print(f"{len(angebote)} Angebote geladen, Vergleichswert aktuelle Wohnung: {basis:.0f} Punkte")

    treffer, verworfen = [], {}
    for a in angebote:
        if a["id"] in gesehen and not args.alle:
            continue
        a["lage_ungefaehr"] = a["punkt"] is None
        if a["punkt"] is None and a["adresse"]:
            p = geocode(a["adresse"], cache)
            a["punkt"] = tuple(p) if p else None
        w = wege(a["punkt"], orte) if a["punkt"] else None
        grund = ausschlussgrund(a, w, cfg) or (None if w else "Lage unbekannt")
        gesehen.add(a["id"])
        if grund:
            verworfen[grund] = verworfen.get(grund, 0) + 1
            continue
        a["wege"] = w
        a["punkte"] = bewerten(a, w, cfg)
        a["gesamt"] = gesamtkosten(a, cfg)
        treffer.append(a)

    treffer.sort(key=lambda a: a["punkte"], reverse=True)
    for a in treffer:
        text = zeile_text(a, basis, cfg.get("aktuelle_miete"))
        print("\n" + text)
        telegram("Neue Wohnung\n" + text)
    if verworfen:
        print("\nAussortiert: " + ", ".join(f"{k}: {v}" for k, v in verworfen.items()))
    print(f"\n{len(treffer)} neue Treffer.")

    if treffer:
        markdown_anhaengen(treffer, basis, basis_wege)
    if not args.demo:
        speichere_json(GESEHEN, sorted(gesehen))
    speichere_json(ORTE_CACHE, cache)


if __name__ == "__main__":
    main()
