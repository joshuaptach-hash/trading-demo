"""Demo-Trading-Bot: handelt Krypto, Aktien und ETFs mit Spielgeld. Kein Broker, kein echtes Geld.

Was gekauft oder verkauft wird, entscheidet seit 30.11.2026 allein die KI anhand der Nachrichten
(news.py): Wert, Long oder Short, Hebel, Stop-Loss, Take-Profit, Haltedauer und wann geschlossen wird.
Seit 04.12.2026 sieht die KI außerdem Chart-Lage, Volumen, Indikatoren und bei Aktien
Unternehmenszahlen (analyse.py). Der Bot setzt das nur um, innerhalb der Leitplanken der Risikostufe, die der Nutzer in der App wählt
(news.STUFEN: Vorsichtig, Ausgewogen, Mutig; gespeichert in einstellungen.json). Ohne KI eröffnet er nichts Neues.

Läuft per GitHub Actions etwa alle 5 Minuten:
  python bot/bot.py state.json
Holt Kurse (Krypto: Coinbase, rund um die Uhr; Aktien und ETFs: Xetra über Yahoo,
nur zu Börsenzeiten), prüft Stop-Loss, Take-Profit, Liquidation und Haltedauer
anhand der 1-Minuten-Kerzen seit dem letzten Lauf, eröffnet höchstens eine neue
Position und schreibt den Stand zurück.
"""
import json
import re
import sys
from datetime import datetime, timedelta, timezone
import news as newsmodul
import analyse
import time
import urllib.request
from pathlib import Path

WERTE = {
    # Krypto (Coinbase, EUR, rund um die Uhr)
    "BTC": ("Bitcoin", "krypto"), "ETH": ("Ethereum", "krypto"), "SOL": ("Solana", "krypto"),
    "XRP": ("XRP", "krypto"), "DOGE": ("Dogecoin", "krypto"),
    # Aktien (Xetra, EUR)
    "SAP.DE": ("SAP", "aktie"), "SIE.DE": ("Siemens", "aktie"), "ALV.DE": ("Allianz", "aktie"),
    "RHM.DE": ("Rheinmetall", "aktie"), "APC.DE": ("Apple", "aktie"), "MSF.DE": ("Microsoft", "aktie"),
    "NVD.DE": ("Nvidia", "aktie"), "TL0.DE": ("Tesla", "aktie"),
    # ETFs (Xetra, EUR)
    "EUNL.DE": ("MSCI World", "etf"), "SXR8.DE": ("S&P 500", "etf"), "MWOP.DE": ("MSCI World ESG", "etf"),
    "XAIX.DE": ("AI & Big Data", "etf"), "EXS1.DE": ("DAX", "etf"),
}
# trend = Tagesänderung (Krypto: 24 Std, Börse: seit Vortagesschluss), dip = Gegenbewegung der letzten Stunde
KLASSEN = {
    "krypto": {"name": "Krypto", "hebel": 10, "trend": 1.0, "dip": 0.4, "stop_loss": 0.6, "take_profit": 1.0, "haltedauer_min": 120},
    "aktie": {"name": "Aktien", "hebel": 5, "trend": 0.8, "dip": 0.3, "stop_loss": 0.5, "take_profit": 1.0, "haltedauer_min": 180},
    "etf": {"name": "ETFs", "hebel": 5, "trend": 0.4, "dip": 0.15, "stop_loss": 0.3, "take_profit": 0.6, "haltedauer_min": 180},
}
MEINE = set()  # Symbole aus meine_werte.json
REGELN = {"startkapital": 1000.0, "einsatz": 150.0, "max_positionen": 4, "gebuehr": 1.0,
          # Einsatz je Trade = Anteil der Stufe am aktuellen Depotwert, so klappt es auch mit 50 € Startkapital
          # Seit 12.12.2026 ab 5 € Depot: Krypto ab 1 € Einsatz, Aktien/ETFs ab 5 € (die feste Gebühr von 1 € frisst dann viel)
          "min_einsatz": 1.0, "gebuehr_krypto_pct": 0.25, "gebuehr_min": 0.01, "gebuehr_aktie": 1.0, "aktie_ab_einsatz": 5.0,
          "schluss_vor_boersenende_min": 10, "entscheidet": "KI", "stufe": newsmodul.STANDARD_STUFE,
          "grenzen": newsmodul.STUFEN[newsmodul.STANDARD_STUFE], "stufen": newsmodul.STUFEN}


LIMIT_STANDARD = {"zeit_an": False, "von": "09:00", "bis": "12:00", "max_trades": 0, "stopp_gewinne": 0,
                  "tagesziel": 0.0, "verlustgrenze": 0.0, "schliessen": False, "sichern_ab": 0.0}


def limit_laden(pfad):
    """Handelszeit und Tageslimits aus einstellungen.json ("limit"), von der App gesetzt. 0 heißt: Regel aus."""
    try:
        roh = json.loads(Path(pfad).read_text()).get("limit") or {}
    except Exception:
        roh = {}
    L = dict(LIMIT_STANDARD)
    if isinstance(roh, dict):
        L["zeit_an"], L["schliessen"] = bool(roh.get("zeit_an")), bool(roh.get("schliessen"))
        for k in ("von", "bis"):
            if re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(roh.get(k, ""))):
                L[k] = roh[k]
        for k, hi in (("max_trades", 50), ("stopp_gewinne", 20)):
            try:
                L[k] = max(0, min(hi, int(roh.get(k) or 0)))
            except (TypeError, ValueError):
                pass
        for k in ("tagesziel", "verlustgrenze"):
            try:
                L[k] = round(max(0.0, min(10000.0, float(roh.get(k) or 0))), 2)
            except (TypeError, ValueError):
                pass
        try:
            L["sichern_ab"] = round(max(0.0, min(1000000.0, float(roh.get("sichern_ab") or 0))), 2)
        except (TypeError, ValueError):
            pass
    return L


def gewinn_sichern(st, m, L, jetzt):
    """Erreicht das Depot den Wert "sichern_ab", wird alles über dem Startkapital beiseitegelegt (gesichert)
    und nicht mehr gehandelt. Fehlt Bargeld, schließt der Bot zuerst die Positionen mit dem größten Gewinn."""
    ziel = L.get("sichern_ab") or 0
    if not ziel or ziel <= st["start"]:
        return []
    depot = st["bargeld"] + sum(wert(p, m[p["s"]]["preis"]) if p["s"] in m else p["einsatz"] for p in st["positionen"])
    if depot < ziel:
        return []
    meld = []
    gewinn = depot - st["start"]
    for p in sorted(st["positionen"], key=lambda p: -(wert(p, m[p["s"]]["preis"]) - p["einsatz"]) if p["s"] in m else 0):
        if st["bargeld"] >= gewinn:
            break
        d = m.get(p["s"])
        if d and (d["klasse"] == "krypto" or d["offen"]):
            e = schliessen(st, p, d["preis"], "Gewinn sichern", jetzt)
            meld.append(f"{name(p['s'])} geschlossen, um den Gewinn zu sichern: {eur(e)}.")
            ev("schluss", f"{name(p['s'])} geschlossen", f"Gewinn sichern · {eur(e)}")
    depot = st["bargeld"] + sum(wert(p, m[p["s"]]["preis"]) if p["s"] in m else p["einsatz"] for p in st["positionen"])
    betrag = round(min(depot - st["start"], st["bargeld"]), 2)  # Gebühren beim Schließen mindern den Gewinn
    if betrag <= 0:
        return meld
    st["bargeld"] -= betrag
    st["gesichert"] = round(st.get("gesichert", 0) + betrag, 2)
    st["sicherungen"] = (st.get("sicherungen") or [])[-49:] + [{"ts": jetzt, "betrag": betrag, "depot": round(depot, 2)}]
    meld.append(f"Gewinn gesichert: {eur(betrag)} beiseitegelegt, das Depot handelt wieder mit {eur(depot - betrag)}. "
                f"Gesichert insgesamt {eur(st['gesichert'])}.")
    ev("tp", "Gewinn gesichert", f"{eur(betrag)} beiseitegelegt · insgesamt {eur(st['gesichert'])}")
    return meld


def berlin(ms):
    """Uhrzeit in Deutschland (für die Handelszeit des Nutzers)."""
    try:
        from zoneinfo import ZoneInfo
        return datetime.fromtimestamp(ms / 1000, ZoneInfo("Europe/Berlin"))
    except Exception:
        return datetime.fromtimestamp(ms / 1000, timezone(timedelta(hours=1)))


def limit_lage(st, L, jetzt):
    """Wie steht der Tag? Gibt Pause-Grund (oder None), heutige Zahlen und ob die Handelszeit gerade läuft."""
    t = berlin(jetzt)
    tagbeginn = int(t.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)
    heute = [x for x in st.get("trades", []) if x.get("ts", 0) >= tagbeginn]
    zu = [x for x in heute if x.get("aktion") == "Geschlossen"]
    zahlen = {"trades": sum(1 for x in heute if x.get("aktion") == "Eröffnet"), "gewinne": sum(1 for x in zu if x.get("ergebnis", 0) > 0),
              "ergebnis": round(sum(x.get("ergebnis", 0) for x in zu), 2)}
    hm = t.strftime("%H:%M")
    im_fenster = True
    if L["zeit_an"]:
        im_fenster = (L["von"] <= hm < L["bis"]) if L["von"] <= L["bis"] else (hm >= L["von"] or hm < L["bis"])
    grund, art = None, None
    if not im_fenster:
        grund, art = f"außerhalb deiner Handelszeit ({L['von']} bis {L['bis']} Uhr)", "zeit"
    elif L["max_trades"] and zahlen["trades"] >= L["max_trades"]:
        grund, art = f"Tageslimit erreicht: {zahlen['trades']} von {L['max_trades']} Trades", "limit"
    elif L["stopp_gewinne"] and zahlen["gewinne"] >= L["stopp_gewinne"]:
        grund, art = f"Schluss für heute nach {zahlen['gewinne']} erfolgreichen Trade{'s' if zahlen['gewinne'] != 1 else ''}", "limit"
    elif L["tagesziel"] and zahlen["ergebnis"] >= L["tagesziel"]:
        grund, art = f"Tagesziel erreicht: {eur(zahlen['ergebnis'])} (Ziel {eur(L['tagesziel'])})", "limit"
    elif L["verlustgrenze"] and zahlen["ergebnis"] <= -L["verlustgrenze"]:
        grund, art = f"Verlustgrenze erreicht: {eur(zahlen['ergebnis'])} (Grenze −{eur(L['verlustgrenze'])})", "limit"
    rest = None if not L["max_trades"] else max(0, L["max_trades"] - zahlen["trades"])
    return {"pause": bool(grund), "grund": grund or "", "art": art or "", "heute": zahlen, "im_fenster": im_fenster,
            "rest_trades": rest, "uhrzeit": hm}


SCHWANKUNG_EUR, SCHWANKUNG_PCT = 15.0, 1.5   # ab hier gilt eine Bewegung seit dem letzten Lauf als stark


def preis_um(d, ts_ms):
    """Kurs eines Werts zu einem früheren Zeitpunkt aus den 1-Minuten-Kerzen (Schlusskurs der letzten Kerze davor)."""
    k = [x for x in d.get("kerzen", []) if x[0] * 1000 <= ts_ms]
    return k[-1][3] if k else None


def schwankung_erklaeren(st, m, jetzt, vorher_ts, vorher_wert, gesamt, pv, pk=None):
    """Bei starker Bewegung seit dem letzten Lauf: Wer hat sie verursacht und was sagen die Nachrichten dazu?
    Ohne KI-Aufruf, nur aus Positionen, geschlossenen Trades und der letzten Nachrichten-Bewertung."""
    delta = gesamt - vorher_wert
    if not vorher_ts or abs(delta) < max(SCHWANKUNG_EUR, vorher_wert * SCHWANKUNG_PCT / 100):
        return None
    treiber = []
    for p in st["positionen"]:  # offene Positionen, die schon vorher offen waren
        d = m.get(p["s"])
        if not d or p["ts"] > vorher_ts:
            continue
        alt = pv.get(p["s"])
        alt_preis = None
        if alt is None:
            alt_preis = preis_um(d, vorher_ts)
            alt = wert(p, alt_preis) if alt_preis else None
        if alt is None:
            continue
        alt_preis = alt_preis or (pk or {}).get(p["s"])
        tr = {"s": p["s"], "name": name(p["s"]), "beitrag": round(wert(p, d["preis"]) - alt, 2), "hebel": p["hebel"],
              "short": p["short"], "art": "offen"}
        if alt_preis:
            tr["kurs_pct"] = round((d["preis"] / alt_preis - 1) * 100, 2)
        treiber.append(tr)
    for t in st["trades"]:  # in diesem Lauf geschlossen (Stop-Loss, Take-Profit, KI …)
        if t.get("aktion") == "Geschlossen" and t.get("ts", 0) > vorher_ts and t["s"] in pv:
            treiber.append({"s": t["s"], "name": name(t["s"]), "beitrag": round(t.get("betrag", 0) - t.get("gebuehr", 0) - pv[t["s"]], 2),
                            "hebel": t.get("hebel"), "short": t.get("short"), "art": "geschlossen", "grund": t.get("grund", "")})
    treiber.sort(key=lambda x: -abs(x["beitrag"]))
    haupt = [x for x in treiber if x["beitrag"] * delta > 0 and abs(x["beitrag"]) >= 1][:3]  # nur, was in dieselbe Richtung ging
    erklaert = sum(x["beitrag"] for x in haupt)
    N = st.get("news", {}) or {}
    sig = N.get("signale", {}) or {}
    news = []
    for x in haupt:
        g = sig.get(x["s"])
        if g and g.get("grund"):
            titel = (g.get("titel") or [""])[0] if isinstance(g.get("titel"), list) else str(g.get("titel") or "")
            news.append({"s": x["s"], "name": x["name"], "grund": str(g["grund"])[:220], "titel": titel[:160], "score": g.get("score")})
    min_ = max(1, round((jetzt - vorher_ts) / 60000))
    teile = [f"{'Plus' if delta > 0 else 'Minus'} von {eur(abs(delta))} ({pct(delta / vorher_wert * 100)}) in {min_} Minuten."]
    if haupt:
        z = []
        for x in haupt:
            r = f"{x['name']} ({'Short' if x['short'] else 'Long'} {x['hebel']}x) {'+' if x['beitrag'] >= 0 else '−'}{eur(abs(x['beitrag']))}"
            if x.get("kurs_pct") is not None:
                r += f", Kurs {pct(x['kurs_pct'])}"
            if x["art"] == "geschlossen":
                r += f", geschlossen: {x.get('grund', '')[:60]}"
            z.append(r)
        teile.append("Ausgelöst vor allem durch " + "; ".join(z) + ".")
        if abs(erklaert) < abs(delta) * 0.5:
            teile.append(f"Diese Positionen erklären davon nur {eur(abs(erklaert))}. Der Rest kommt vermutlich von nachgelieferten "
                         "Börsenkursen (Aktien werden nur zu Handelszeiten aktualisiert), Gebühren oder Trades ohne Vergleichswert.")
        x = haupt[0]
        if x.get("kurs_pct") is not None and (x.get("hebel") or 1) >= 5:
            teile.append(f"Der Hebel {x['hebel']}x verstärkt: {pct(x['kurs_pct'])} Kursbewegung wirken wie {pct(x['kurs_pct'] * x['hebel'] * (-1 if x['short'] else 1))} auf den Einsatz.")
    else:
        teile.append("Keine einzelne Position erklärt die Bewegung. Vermutlich nachgelieferte Börsenkurse, Gebühren oder Trades ohne Vergleichswert.")
    if news:
        teile.append("Passende Nachrichten laut KI-Bewertung: " + " ".join(f"{n['name']}: {n['grund'].rstrip('.')}." for n in news[:2]))
    elif N.get("stimmung_grund"):
        teile.append(f"Keine eigene Meldung zu den Werten gefunden. Allgemeine Lage: {str(N['stimmung_grund']).rstrip('.')}.")
    else:
        teile.append("Keine passende Nachricht gefunden, vermutlich eine normale Marktbewegung.")
    return {"ts": jetzt, "von": vorher_ts, "delta": round(delta, 2), "pct": round(delta / vorher_wert * 100, 2),
            "text": " ".join(teile), "treiber": haupt, "news": news[:2]}


def stufe_laden(pfad):
    """Risikostufe aus einstellungen.json (von der App gesetzt), sonst Ausgewogen."""
    try:
        st = str(json.loads(Path(pfad).read_text()).get("stufe", ""))
    except Exception:
        st = ""
    st = st if st in newsmodul.STUFEN else newsmodul.STANDARD_STUFE
    G = newsmodul.STUFEN[st]
    REGELN.update({"stufe": st, "grenzen": G, "anteil": G["anteil"], "max_positionen": G["max_positionen"]})
    return G


def gebuehr(klasse, einsatz):
    """Krypto: Prozent vom Einsatz (wie an Krypto-Börsen). Aktien/ETFs: fester Betrag je Order (wie bei Neobrokern)."""
    if klasse == "krypto":
        return round(max(REGELN["gebuehr_min"], einsatz * REGELN["gebuehr_krypto_pct"] / 100), 2)
    return REGELN["gebuehr_aktie"]


def depotwert(st, m):
    return st["bargeld"] + sum(wert(p, m[p["s"]]["preis"]) if p["s"] in m else p["einsatz"] for p in st["positionen"])


def einsatz_jetzt(st, m):
    """Einsatz für den nächsten Trade: Anteil der Stufe am Depotwert, mindestens min_einsatz,
    höchstens das freie Bargeld (abzüglich Gebühr). 0 = zu wenig Geld."""
    soll = max(REGELN["min_einsatz"], depotwert(st, m) * REGELN["anteil"] / 100)
    frei = st["bargeld"] - gebuehr("krypto", st["bargeld"])
    e = round(min(soll, frei), 2)
    return e if e >= REGELN["min_einsatz"] else 0.0


EREIGNISSE = []  # aufgeräumte Meldungen dieses Laufs für die App: {art, titel, detail, grund}


def ev(art, titel, detail="", grund=""):
    """art: kauf, verkauf, tp, sl, liq, schluss, info"""
    EREIGNISSE.append({"art": art, "titel": titel, "detail": detail, "grund": str(grund or "").strip().rstrip(".")[:220]})


def holen(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (demo-bot)"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


def meine_werte_laden(pfad):
    """Gespeicherte Werte (Suche auf der Seite) zusätzlich handeln."""
    try:
        liste = json.loads(Path(pfad).read_text())
    except Exception:
        return []
    neu = []
    for e in liste[:40]:
        s, typ = e.get("symbol", ""), e.get("typ", "")
        if typ in KLASSEN and s:
            if s not in WERTE:
                WERTE[s] = (e.get("name") or s, typ)
            MEINE.add(s)
            neu.append(s)
    return neu


def eurusd():
    return float(holen("https://query1.finance.yahoo.com/v8/finance/chart/EURUSD=X?interval=1d&range=5d")["chart"]["result"][0]["meta"]["regularMarketPrice"])


def krypto(s, jetzt):
    api = f"https://api.exchange.coinbase.com/products/{s}-EUR"
    k = sorted(holen(f"{api}/candles?granularity=60"), key=lambda x: x[0])  # [t, low, high, open, close, vol]
    preis = float(k[-1][4])
    ref = float(holen(f"{api}/stats")["open"])
    return {"preis": preis, "ref": ref, "offen": True, "kerzen": [[int(x[0]), float(x[1]), float(x[2]), float(x[4])] for x in k]}


FX = {}


def boerse(s, jetzt):
    d = holen(f"https://query1.finance.yahoo.com/v8/finance/chart/{s}?interval=1m&range=1d")["chart"]["result"][0]
    m, q = d["meta"], d["indicators"]["quote"][0]
    w = m.get("currency", "EUR")
    if w == "EUR":
        f = 1.0
    elif w == "USD":
        if "USD" not in FX:
            FX["USD"] = eurusd()
        f = 1 / FX["USD"]
    else:
        raise ValueError(f"Währung {w} wird nicht unterstützt")
    kerzen = [[int(t), float(lo) * f, float(hi) * f, float(c) * f] for t, lo, hi, c in zip(d.get("timestamp", []), q["low"], q["high"], q["close"])
              if c is not None and lo is not None and hi is not None]
    m["regularMarketPrice"] = float(m["regularMarketPrice"]) * f
    m["chartPreviousClose"] = float(m["chartPreviousClose"]) * f
    per = m["currentTradingPeriod"]["regular"]
    jetzt_s = jetzt // 1000
    return {"preis": float(m["regularMarketPrice"]), "ref": float(m["chartPreviousClose"]), "kerzen": kerzen,
            "offen": per["start"] <= jetzt_s < per["end"], "schluss": per["end"], "stand": int(m.get("regularMarketTime", jetzt_s))}


def marktdaten(jetzt):
    m, fehler = {}, []
    for s, (name, klasse) in WERTE.items():
        try:
            d = krypto(s, jetzt) if klasse == "krypto" else boerse(s, jetzt)
        except Exception as e:
            fehler.append(f"{s}: {e}")
            continue
        k = d["kerzen"]
        vor60 = [x for x in k if x[0] <= k[-1][0] - 3600] if k else []
        d["tag"] = (d["preis"] / d["ref"] - 1) * 100
        d["h1"] = (d["preis"] / vor60[-1][3] - 1) * 100 if vor60 else 0.0
        d["klasse"] = klasse
        m[s] = d
    return m, fehler


def eur(v):
    return f"{v:,.2f} €".replace(",", "X").replace(".", ",").replace("X", ".")


def kurs(v):
    return (f"{v:,.2f}" if v >= 1 else f"{v:.5f}").replace(",", "X").replace(".", ",").replace("X", ".") + " €"


def pct(v):
    return f"{v:+.1f} %".replace(".", ",")


def wert(p, preis):
    d = p["menge"] * preis - p["einsatz"] * p["hebel"]
    return max(0.0, p["einsatz"] + (-d if p["short"] else d))


def liq_preis(p):
    exp = p["einsatz"] * p["hebel"]
    return ((exp + p["einsatz"]) if p["short"] else (exp - p["einsatz"])) / p["menge"]


def name(s):
    return WERTE[s][0] if s in WERTE else s


def schliessen(st, p, preis, grund, ts, betrag=None):
    w = wert(p, preis) if betrag is None else betrag
    geb = 0.0 if betrag == 0 else gebuehr(p.get("klasse"), p["einsatz"])
    st["bargeld"] += w - geb
    st["positionen"].remove(p)
    ergebnis = w - p["einsatz"] - geb - p.get("gebuehr_kauf", 1.0)
    st["trades"].append({"ts": ts, "s": p["s"], "aktion": "Geschlossen", "short": p["short"], "hebel": p["hebel"], "kurs": preis,
                         "einsatz": p["einsatz"], "betrag": round(w, 2), "ergebnis": round(ergebnis, 2), "gebuehr": geb, "grund": grund})
    st["zuletzt_geschlossen"][p["s"]] = ts
    return ergebnis


def pruefen(st, m, jetzt):
    """Stop-Loss, Take-Profit, Liquidation, Haltedauer und Börsenschluss, Kerze für Kerze seit dem letzten Lauf."""
    meld = []
    geprueft = st.setdefault("geprueft_bis", {})
    for p in list(st["positionen"]):
        d = m.get(p["s"])
        if not d:
            continue
        ab = max(geprueft.get(p["s"], 0), p["ts"] // 1000)
        fertig = False
        for t, low, high, close in d["kerzen"]:
            if t < ab:
                continue
            schlecht, gut = (high, low) if p["short"] else (low, high)
            ueber = (lambda a, b: a >= b) if p["short"] else (lambda a, b: a <= b)
            sl_naeher = p["sl"] < p["liq"] if p["short"] else p["sl"] > p["liq"]
            if sl_naeher and ueber(schlecht, p["sl"]):
                e = schliessen(st, p, p["sl"], f"Stop-Loss bei {kurs(p['sl'])}", t * 1000)
                meld.append(f"Stop-Loss bei {name(p['s'])}: {eur(e)} inklusive Gebühren.")
                ev("sl", f"Stop-Loss {name(p['s'])}", f"{eur(e)} inklusive Gebühren")
                fertig = True; break
            if ueber(schlecht, p["liq"]):
                schliessen(st, p, p["liq"], "liquidiert, Einsatz verloren", t * 1000, betrag=0.0)
                meld.append(f"{name(p['s'])} wurde liquidiert, der Einsatz von {eur(p['einsatz'])} ist weg.")
                ev("liq", f"{name(p['s'])} liquidiert", f"Einsatz {eur(p['einsatz'])} verloren, Hebel {p['hebel']}x")
                fertig = True; break
            if (gut <= p["tp"]) if p["short"] else (gut >= p["tp"]):
                e = schliessen(st, p, p["tp"], f"Take-Profit bei {kurs(p['tp'])}", t * 1000)
                meld.append(f"Take-Profit bei {name(p['s'])}: +{eur(e)} inklusive Gebühren.")
                ev("tp", f"Take-Profit {name(p['s'])}", f"+{eur(e)} inklusive Gebühren")
                fertig = True; break
        if fertig:
            continue
        halte = p.get("halte_min") or KLASSEN[d["klasse"]]["haltedauer_min"]
        if jetzt - p["ts"] > halte * 60000:
            e = schliessen(st, p, d["preis"], "Haltedauer abgelaufen", jetzt)
            meld.append(f"{name(p['s'])} nach {halte} Minuten geschlossen: {eur(e)}.")
            ev("schluss", f"{name(p['s'])} geschlossen", f"Haltedauer {halte} Min abgelaufen · {eur(e)}")
        elif d["klasse"] != "krypto" and (not d["offen"] or jetzt // 1000 > d["schluss"] - REGELN["schluss_vor_boersenende_min"] * 60):
            e = schliessen(st, p, d["preis"], "vor Börsenschluss geschlossen", jetzt)
            meld.append(f"{name(p['s'])} vor Börsenschluss geschlossen: {eur(e)}.")
            ev("schluss", f"{name(p['s'])} geschlossen", f"vor Börsenschluss · {eur(e)}")
    for s, d in m.items():
        if d["kerzen"]:
            geprueft[s] = d["kerzen"][-1][0] + 60
    return meld


def handelbar(d, jetzt):
    """Krypto immer, Aktien und ETFs nur bei offener Börse und nicht in der letzten halben Stunde."""
    return d["klasse"] == "krypto" or (d["offen"] and jetzt // 1000 <= d["schluss"] - 30 * 60)


def lage_text(st, m, jetzt):
    """Kurze Lagebeschreibung für die KI: Geld, freie Plätze, Kurse, offene Positionen."""
    R = REGELN
    frei = R["max_positionen"] - len(st["positionen"])
    e = einsatz_jetzt(st, m)
    zeilen = [f"Bargeld {st['bargeld']:.2f} €, Depotwert {depotwert(st, m):.2f} €. Einsatz je Trade jetzt {e:.2f} € "
              f"({R['anteil']:.0f} % vom Depot). Gebühr je Order: Krypto {R['gebuehr_krypto_pct']:.2f} % vom Einsatz, "
              f"Aktien und ETFs {R['gebuehr_aktie']:.2f} €. "
              f"Freie Plätze für neue Positionen: {max(0, frei)} von {R['max_positionen']}."]
    if not e:
        zeilen.append("Zu wenig Bargeld für eine neue Position.")
    elif e < R["aktie_ab_einsatz"]:
        zeilen.append(f"Der Einsatz ist kleiner als {R['aktie_ab_einsatz']:.0f} €: Aktien und ETFs lohnen sich wegen der festen Gebühr nicht, "
                      "neue Positionen nur in Krypto.")
    zeilen.append("Werte (Symbol, Name, Art, Kurs, Änderung Tag bzw. 24 Std, Änderung letzte Stunde, handelbar):")
    for s, d in m.items():
        zeilen.append(f"- {s} {name(s)} ({d['klasse']}): {d['preis']:.6g} €, {d['tag']:+.2f} %, 1 Std {d['h1']:+.2f} %, "
                      f"{'handelbar' if handelbar(d, jetzt) else 'gerade nicht handelbar (Börse zu oder kurz vor Schluss)'}")
        try:
            zeilen += analyse.zeile((st.get("analyse") or {}).get(s, {}))
        except Exception:
            pass   # unerwartete Daten eines Werts: dann eben ohne Technik-Zeile
    if st["positionen"]:
        zeilen.append("Offene Positionen:")
        for p in st["positionen"]:
            d = m.get(p["s"])
            preis = d["preis"] if d else p["kurs"]
            g = wert(p, preis) - p["einsatz"]
            zeilen.append(f"- {p['s']}: {'Short' if p['short'] else 'Long'} {p['hebel']}x seit {(jetzt - p['ts']) // 60000} Min, "
                          f"Einstieg {p['kurs']:.6g} €, jetzt {preis:.6g} €, Ergebnis {g:+.2f} € ({g / p['einsatz'] * 100:+.1f} % auf den Einsatz), "
                          f"Stop-Loss {p['sl']:.6g}, Take-Profit {p['tp']:.6g}, Liquidation {p['liq']:.6g}. Grund beim Kauf: {p.get('grund', '-')}")
    else:
        zeilen.append("Keine offenen Positionen.")
    return "\n".join(zeilen)


def zahl_in(v, lo, hi, standard):
    try:
        return max(lo, min(hi, float(v)))
    except (TypeError, ValueError):
        return standard


def ki_handeln(st, m, jetzt, ent, erlaubt=True, rest=None, pause_grund=""):
    """Setzt die KI-Entscheidung um: erst schließen, dann eröffnen. Gibt Meldungen zurück.
    erlaubt=False: Pause durch Handelszeit oder Tageslimit, nur Schließen. rest: so viele Trades sind heute noch erlaubt."""
    R, G = REGELN, REGELN["grenzen"]
    if ent is None:
        if st.get("news", {}).get("quelle", "").startswith("KI"):
            return ["Keine neue KI-Entscheidung in diesem Lauf (die KI wird höchstens alle 15 Minuten gefragt)."]
        return ["Die KI ist gerade nicht erreichbar. Ohne sie eröffne ich nichts Neues und überwache nur Stop-Loss, Take-Profit und Haltedauer."]
    meld = []
    for z in ent.get("schliessen", []):
        sym = str(z.get("symbol", "")).upper()
        p = next((x for x in st["positionen"] if x["s"].upper() == sym), None)
        d = m.get(p["s"]) if p else None
        if not p or not d or not (d["klasse"] == "krypto" or d["offen"]):
            continue
        e = schliessen(st, p, d["preis"], f"KI: {str(z.get('grund', ''))[:120]}", jetzt)
        meld.append(f"{name(p['s'])} auf KI-Entscheidung geschlossen: {eur(e)}. Grund: {str(z.get('grund', ''))[:120]}")
        ev("verkauf", f"{name(p['s'])} verkauft", f"KI-Entscheidung · {eur(e)}", z.get("grund", ""))
    ideen = ent.get("eroeffnen", []) if erlaubt else []
    if not erlaubt and ent.get("eroeffnen"):
        meld.append(f"KI-Ideen für neue Trades nicht umgesetzt: Pause, {pause_grund}.")
        ev("info", "Pause: keine neuen Trades", pause_grund)
    for o in ideen:
        if rest is not None and rest <= 0:
            meld.append("Weitere KI-Ideen übersprungen: dein Tageslimit für Trades ist erreicht.")
            ev("info", "Tageslimit erreicht", "Weitere KI-Ideen übersprungen")
            break
        sym = str(o.get("symbol", "")).upper()
        s = next((x for x in m if x.upper() == sym), None)
        if not s or any(p["s"] == s for p in st["positionen"]):
            continue
        d = m[s]
        if not handelbar(d, jetzt):
            meld.append(f"{name(s)} wollte die KI handeln, die Börse ist aber zu.")
            ev("info", f"{name(s)} nicht gehandelt", "Börse geschlossen")
            continue
        einsatz = einsatz_jetzt(st, m)
        if d["klasse"] != "krypto" and 0 < einsatz < R["aktie_ab_einsatz"]:
            meld.append(f"{name(s)} übersprungen: bei {eur(einsatz)} Einsatz frisst die feste Gebühr von {eur(R['gebuehr_aktie'])} zu viel.")
            ev("info", f"{name(s)} nicht gehandelt", f"Einsatz {eur(einsatz)} zu klein für Aktien/ETFs")
            continue
        geb = gebuehr(d["klasse"], einsatz)
        if d["klasse"] != "krypto" and einsatz + geb > st["bargeld"]:
            einsatz = round(st["bargeld"] - geb, 2)  # feste Gebühr passt sonst nicht mehr ins Bargeld
        if einsatz < R["min_einsatz"] or (d["klasse"] != "krypto" and einsatz < R["aktie_ab_einsatz"]):
            meld.append(f"{name(s)} übersprungen: zu wenig Bargeld für einen sinnvollen Einsatz.")
            ev("info", f"{name(s)} nicht gehandelt", "zu wenig Bargeld")
            continue
        if len(st["positionen"]) >= R["max_positionen"] or not einsatz or st["bargeld"] < einsatz + geb:
            meld.append("Weitere KI-Ideen übersprungen: keine freien Plätze oder zu wenig Spielgeld.")
            ev("info", "Weitere KI-Ideen übersprungen", "keine freien Plätze oder zu wenig Spielgeld")
            break
        short = o.get("richtung") == "short"
        h = int(round(zahl_in(o.get("hebel"), G["hebel_min"], G["hebel_max"], 1)))
        sl = zahl_in(o.get("stop_loss_pct"), G["sl_min"], G["sl_max"], 1.0)
        tp = zahl_in(o.get("take_profit_pct"), G["tp_min"], G["tp_max"], 2.0)
        halte = int(zahl_in(o.get("haltedauer_min"), G["halte_min"], G["halte_max"], 120))
        grund = f"KI: {str(o.get('grund', '')).strip().rstrip('.')[:160]}"
        preis = d["preis"]
        p = {"s": s, "name": name(s), "klasse": d["klasse"], "meine": s in MEINE, "short": short, "hebel": h, "einsatz": einsatz, "gebuehr_kauf": geb,
             "kurs": preis, "menge": einsatz * h / preis, "ts": jetzt, "halte_min": halte, "grund": grund,
             "sl": preis * (1 + sl / 100 if short else 1 - sl / 100), "tp": preis * (1 - tp / 100 if short else 1 + tp / 100)}
        p["liq"] = liq_preis(p)
        st["bargeld"] -= einsatz + geb
        st["positionen"].append(p)
        if rest is not None:
            rest -= 1
        st["trades"].append({"ts": jetzt, "s": s, "aktion": "Eröffnet", "short": short, "hebel": h, "kurs": preis, "einsatz": einsatz,
                             "betrag": einsatz, "gebuehr": geb, "grund": grund})
        richtung = "Short (Wette auf fallende Kurse)" if short else "Long (Wette auf steigende Kurse)"
        meld.append(f"{richtung} {name(s)} {h}x eröffnet, {eur(einsatz)} Einsatz zu {kurs(preis)}. {grund}. "
                    f"Stop-Loss {kurs(p['sl'])}, Take-Profit {kurs(p['tp'])}, spätestens nach {halte} Minuten.")
        ev("kauf", f"{'Short' if short else 'Long'} {name(s)} {h}x",
           f"{eur(einsatz)} zu {kurs(preis)} · Stop-Loss {kurs(p['sl'])} · Take-Profit {kurs(p['tp'])} · max. {halte} Min", o.get("grund", ""))
    if not meld:
        meld.append("Die KI sieht gerade keinen Anlass zu handeln. " + st.get("news", {}).get("plan", ""))
        ev("info", "Kein neuer Trade", "Die KI sieht gerade keinen Anlass", st.get("news", {}).get("plan", ""))
    return meld


def main():
    pfad = Path(sys.argv[1] if len(sys.argv) > 1 else "state.json")
    jetzt = int(time.time() * 1000)
    st = json.loads(pfad.read_text()) if pfad.exists() and pfad.stat().st_size > 2 else None
    if len(sys.argv) > 4:  # Startkapital des Depots (nur für ein neues Depot wichtig)
        try:
            REGELN["startkapital"] = round(max(5.0, min(100000.0, float(sys.argv[4]))), 2)
        except ValueError:
            pass
    if not st:
        st = {"start": REGELN["startkapital"], "bargeld": REGELN["startkapital"], "positionen": [], "trades": [], "verlauf": [],
              "zuletzt_geschlossen": {}, "beginn": jetzt, "laeufe": 0}
    if not isinstance(st.get("geprueft_bis"), dict):
        st["geprueft_bis"] = {}
    meine_werte_laden(sys.argv[2] if len(sys.argv) > 2 else "meine_werte.json")
    G = stufe_laden(sys.argv[3] if len(sys.argv) > 3 else "einstellungen.json")
    for p in st["positionen"]:  # offene Positionen weiter verfolgen, auch wenn der Wert entfernt wurde
        if p["s"] not in WERTE:
            WERTE[p["s"]] = (p.get("name", p["s"]), p.get("klasse", "aktie"))
    L = limit_laden(sys.argv[3] if len(sys.argv) > 3 else "einstellungen.json")
    vorher_ts = st["verlauf"][-1][0] if st.get("verlauf") else None
    vorher_wert = st["verlauf"][-1][1] if st.get("verlauf") else None
    pv, pk = st.get("pos_werte") or {}, st.get("pos_kurse") or {}
    m, fehler = marktdaten(jetzt)
    try:
        fehler += analyse.aktualisieren(st, {s: WERTE[s] for s in m}, jetzt)
    except Exception as e:
        fehler.append(f"Analyse: {e}")
    meld = pruefen(st, m, jetzt)
    lg = limit_lage(st, L, jetzt)
    # Ende der Handelszeit: auf Wunsch alles schließen, was gerade handelbar ist
    if lg["art"] == "zeit" and L["schliessen"]:
        for p in list(st["positionen"]):
            d = m.get(p["s"])
            if d and (d["klasse"] == "krypto" or d["offen"]):
                e = schliessen(st, p, d["preis"], "Handelszeit vorbei", jetzt)
                meld.append(f"{name(p['s'])} geschlossen, weil deine Handelszeit vorbei ist: {eur(e)}.")
                ev("schluss", f"{name(p['s'])} geschlossen", f"Handelszeit vorbei · {eur(e)}")
        lg = limit_lage(st, L, jetzt)
    ent = None
    if lg["pause"] and not st["positionen"]:
        # Pause und nichts offen: die KI gar nicht erst fragen (spart Kosten)
        meld.append(f"Pause: {lg['grund']}. Ich eröffne nichts Neues.")
        ev("info", "Pause", lg["grund"])
    else:
        lage = lage_text(st, m, jetzt)
        G_lauf = G
        if lg["pause"]:
            lage += (f"\nWICHTIG: Neue Positionen sind gerade gesperrt ({lg['grund']}). "
                     "Entscheide nur, ob offene Positionen geschlossen werden sollen. eroeffnen bleibt leer.")
            G_lauf = {**G, "pflicht": False}
        elif lg["rest_trades"] is not None:
            lage += f"\nTageslimit des Nutzers: heute noch höchstens {lg['rest_trades']} neue Trade(s)."
        try:
            ent = newsmodul.aktualisieren(st, {s: WERTE[s] for s in m}, jetzt, lage, bool(st["positionen"]), G_lauf)
        except Exception as e:
            fehler.append(f"News: {e}")
        meld += ki_handeln(st, m, jetzt, ent, erlaubt=not lg["pause"], rest=lg["rest_trades"], pause_grund=lg["grund"])
    lg = limit_lage(st, L, jetzt)
    st["limit"] = {"einstellung": L, **lg}
    try:
        meld += gewinn_sichern(st, m, L, jetzt)
    except Exception as e:
        fehler.append(f"Gewinn sichern: {e}")
    # Vermögen = Depot + gesicherter Gewinn (so bleibt die Kurve beim Sichern gleich)
    gesamt = st["bargeld"] + st.get("gesichert", 0) + sum(wert(p, m[p["s"]]["preis"]) if p["s"] in m else p["einsatz"] for p in st["positionen"])
    try:
        sw = schwankung_erklaeren(st, m, jetzt, vorher_ts, vorher_wert, gesamt, pv, pk) if vorher_wert else None
        if sw:
            st["schwankungen"] = (st.get("schwankungen") or [])[-59:] + [sw]
            meld.append("Starke Schwankung: " + sw["text"])
    except Exception as e:
        fehler.append(f"Schwankung: {e}")
    # Werte der Positionen für den Vergleich im nächsten Lauf merken
    st["pos_werte"] = {p["s"]: round(wert(p, m[p["s"]]["preis"]), 4) for p in st["positionen"] if p["s"] in m}
    st["pos_kurse"] = {p["s"]: m[p["s"]]["preis"] for p in st["positionen"] if p["s"] in m}
    st["verlauf"].append([jetzt, round(gesamt, 2)])
    st["verlauf"] = st["verlauf"][-3000:]
    st["trades"] = st["trades"][-300:]
    st["laeufe"] = st.get("laeufe", 0) + 1
    st["aktualisiert"] = jetzt
    st["notiz"] = " ".join(meld)
    if not EREIGNISSE and meld:
        ev("info", meld[0][:90])
    st["ereignisse"] = EREIGNISSE[:12]
    REGELN["einsatz"] = einsatz_jetzt(st, m) if m else REGELN.get("einsatz", 0)
    st["regeln"] = REGELN
    st["werte"] = {s: {"name": n, "klasse": k, "meine": s in MEINE} for s, (n, k) in WERTE.items()}
    st["eurusd"] = FX.get("USD")
    alt = st.get("markt", {})
    st["markt"] = {**alt, **{s: {"preis": d["preis"], "tag": round(d["tag"], 3), "h1": round(d["h1"], 3), "offen": d["offen"],
                                 "stand": d.get("stand", jetzt // 1000), "kurve": [round(x[3], 6) for x in d["kerzen"] if x[0] >= d["kerzen"][-1][0] - 3600][-60:]}
                             for s, d in m.items() if d["klasse"] != "krypto"}}
    for s, d in m.items():
        if d["klasse"] == "krypto":
            st["markt"][s] = {"preis": d["preis"], "tag": round(d["tag"], 3), "h1": round(d["h1"], 3), "offen": True}
    st["fehler"] = fehler
    pfad.write_text(json.dumps(st, ensure_ascii=False, separators=(",", ":")))
    print(time.strftime("%Y-%m-%d %H:%M:%S"), f"Gesamt {gesamt:.2f} €, Bargeld {st['bargeld']:.2f} €, offen {len(st['positionen'])}")
    print(st["notiz"])
    for f in fehler:
        print("FEHLER", f)


if __name__ == "__main__":
    main()
