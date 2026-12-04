"""Chart-Lage, Volumen, Indikatoren und Unternehmenszahlen für die KI-Entscheidung.

Quellen (kostenlos, ohne Konto):
  Krypto: Coinbase-Kerzen (Stunde und Tag, mit Volumen)
  Aktien und ETFs: Yahoo Finance Chart (Stunde und Tag, mit Volumen)
  Unternehmenszahlen (nur Aktien): Yahoo Finance quoteSummary
Ergebnisse werden in state["analyse"] zwischengespeichert, damit nicht jeder 5-Minuten-Lauf alles neu lädt:
Stunden-Indikatoren alle 15 Minuten, Tages-Indikatoren alle 6 Stunden, Unternehmenszahlen einmal am Tag.
Fehlt eine Quelle, fehlt nur diese Angabe; der Bot läuft weiter. Nach einem Fehler wird dieser Teil
eine Stunde lang nicht erneut versucht, und der ganze Schritt hat ein Zeitbudget von 75 Sekunden.
"""
import http.cookiejar
import json
import urllib.parse
import urllib.request

STUNDE_ALLE_MS = 15 * 60000
TAG_ALLE_MS = 6 * 3600000
ZAHLEN_ALLE_MS = 24 * 3600000
UA = {"User-Agent": "Mozilla/5.0 (demo-bot)"}


def _json(url, opener=None, zeit=20):
    req = urllib.request.Request(url, headers=UA)
    with (opener.open(req, timeout=zeit) if opener else urllib.request.urlopen(req, timeout=zeit)) as r:
        return json.loads(r.read())


# ---------- Kerzen: Liste von (zeit_s, hoch, tief, schluss, volumen), alt nach neu ----------

def kerzen_krypto(s, sek):
    roh = _json(f"https://api.exchange.coinbase.com/products/{s}-EUR/candles?granularity={sek}")
    # Coinbase: [zeit, tief, hoch, eröffnung, schluss, volumen], neu zuerst
    return sorted((int(x[0]), float(x[2]), float(x[1]), float(x[4]), float(x[5])) for x in roh)


def kerzen_boerse(s, intervall, spanne):
    d = _json(f"https://query1.finance.yahoo.com/v8/finance/chart/{s}?interval={intervall}&range={spanne}")["chart"]["result"][0]
    q = d["indicators"]["quote"][0]
    return [(int(t), float(h), float(lo), float(c), float(v or 0))
            for t, h, lo, c, v in zip(d.get("timestamp", []), q["high"], q["low"], q["close"], q["volume"])
            if None not in (h, lo, c)]


# ---------- Indikatoren ----------

def sma(werte, n):
    return sum(werte[-n:]) / n if len(werte) >= n else None


def ema_reihe(werte, n):
    if len(werte) < n:
        return []
    k, e = 2 / (n + 1), sum(werte[:n]) / n
    out = [e]
    for w in werte[n:]:
        e = w * k + e * (1 - k)
        out.append(e)
    return out


def rsi(werte, n=14):
    """RSI nach Wilder (wie auf Charts und Börsenseiten): Start mit dem Schnitt der ersten n Änderungen,
    danach geglättet (alt * (n-1) + neu) / n."""
    if len(werte) <= n:
        return None
    d = [b - a for a, b in zip(werte, werte[1:])]
    auf = sum(max(x, 0) for x in d[:n]) / n
    ab = sum(max(-x, 0) for x in d[:n]) / n
    for x in d[n:]:
        auf = (auf * (n - 1) + max(x, 0)) / n
        ab = (ab * (n - 1) + max(-x, 0)) / n
    if ab == 0:
        return 100.0
    return 100 - 100 / (1 + auf / ab)


def macd(werte):
    """MACD 12/26/9: Histogramm jetzt und davor (Vorzeichenwechsel = Kreuzung)."""
    e12, e26 = ema_reihe(werte, 12), ema_reihe(werte, 26)
    if len(e26) < 10:
        return None
    linie = [a - b for a, b in zip(e12[-len(e26):], e26)]
    signal = ema_reihe(linie, 9)
    if len(signal) < 2:
        return None
    return linie[-1] - signal[-1], linie[-2] - signal[-2]


def bollinger_b(werte, n=20):
    """%B: 0 = unteres Band, 1 = oberes Band (2 Standardabweichungen)."""
    if len(werte) < n:
        return None
    w = werte[-n:]
    m = sum(w) / n
    sd = (sum((x - m) ** 2 for x in w) / n) ** 0.5
    return None if sd == 0 else (werte[-1] - (m - 2 * sd)) / (4 * sd)


def atr_pct(kerzen, n=14):
    if len(kerzen) <= n:
        return None
    tr = []
    for (_, h0, l0, c0, _), (_, h, lo, c, _) in zip(kerzen[-n - 1:-1], kerzen[-n:]):
        tr.append(max(h - lo, abs(h - c0), abs(lo - c0)))
    return sum(tr) / n / kerzen[-1][3] * 100


def stunden_auswertung(k, mit_volumen):
    c = [x[3] for x in k]
    if len(c) < 30:
        return {}
    m = macd(c)
    out = {"rsi_1h": rsi(c), "bb_1h": bollinger_b(c)}
    if m:
        out["macd_1h"] = "steigt" if m[0] > m[1] else "fällt"
        if m[0] > 0 >= m[1]:
            out["macd_1h"] = "Kaufsignal (Kreuzung nach oben)"
        elif m[0] < 0 <= m[1]:
            out["macd_1h"] = "Verkaufssignal (Kreuzung nach unten)"
    # Volumen (nur Krypto, dort gibt es 24 Stundenkerzen am Tag): letzte 24 Std gegen den Schnitt der Tage davor
    if mit_volumen and len(k) >= 96:
        jetzt = sum(x[4] for x in k[-24:])
        bloecke = [sum(x[4] for x in k[i:i + 24]) for i in range(len(k) - 48, -1, -24)]
        bloecke = [b for b in bloecke if b > 0]
        if jetzt > 0 and bloecke:
            out["vol_24h"] = jetzt / (sum(bloecke) / len(bloecke))
    return out


def tages_auswertung(k, klasse):
    c = [x[3] for x in k]
    if len(c) < 30:
        return {}
    p = c[-1]
    out = {"rsi_1d": rsi(c), "atr_1d": atr_pct(k)}
    # 1 Woche, 1 Monat, 3 Monate: Krypto in Kalendertagen, Börse in Handelstagen
    schritte = (7, 30, 90) if klasse == "krypto" else (5, 21, 63)
    for n, name in zip(schritte, ("chg_1w", "chg_1m", "chg_3m")):
        if len(c) > n:
            out[name] = (p / c[-1 - n] - 1) * 100
    for n in (20, 50, 200):
        s = sma(c, n)
        if s:
            out[f"sma{n}"] = (p / s - 1) * 100   # Abstand zum Durchschnitt in Prozent
    jahr = k[-365:] if klasse == "krypto" else k[-252:]
    hoch, tief = max(x[1] for x in jahr), min(x[2] for x in jahr)
    out["vom_hoch"] = (p / hoch - 1) * 100
    out["vom_tief"] = (p / tief - 1) * 100
    # Coinbase liefert höchstens 300 Tageskerzen: dann ehrlich "300 Tage" statt "52 Wochen"
    out["spanne"] = "52W" if (klasse != "krypto" and len(jahr) >= 240) or len(jahr) >= 360 else f"{len(jahr)}T"
    # Börse: Volumen des letzten vollständigen Handelstags gegen den 20-Tage-Schnitt davor
    # (der laufende Tag würde mittags schwaches Volumen vortäuschen). Krypto hat dafür vol_24h.
    if klasse != "krypto" and len(k) >= 23:
        vol = [x[4] for x in k[-22:-2] if x[4] > 0]
        if vol and k[-2][4] > 0:
            out["vol_vortag"] = k[-2][4] / (sum(vol) / len(vol))
    return out


# ---------- Unternehmenszahlen (Yahoo quoteSummary braucht Cookie und Crumb) ----------

_YAHOO = {}


def _yahoo_sitzung():
    if "opener" not in _YAHOO:
        jar = http.cookiejar.CookieJar()
        op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        try:
            op.open(urllib.request.Request("https://fc.yahoo.com", headers=UA), timeout=15)
        except Exception:
            pass   # antwortet mit 404, setzt aber das Cookie
        req = urllib.request.Request("https://query1.finance.yahoo.com/v1/test/getcrumb", headers=UA)
        with op.open(req, timeout=15) as r:
            _YAHOO["crumb"] = r.read().decode().strip()
        _YAHOO["opener"] = op
    return _YAHOO["opener"], _YAHOO["crumb"]


def _roh(feld):
    return feld.get("raw") if isinstance(feld, dict) else feld


def unternehmenszahlen(s):
    op, crumb = _yahoo_sitzung()
    module = "summaryDetail,defaultKeyStatistics,financialData,calendarEvents"
    url = (f"https://query1.finance.yahoo.com/v10/finance/quoteSummary/{urllib.parse.quote(s)}"
           f"?modules={module}&crumb={urllib.parse.quote(crumb)}")
    r = _json(url, op)["quoteSummary"]["result"][0]
    sd, ks, fd = r.get("summaryDetail", {}), r.get("defaultKeyStatistics", {}), r.get("financialData", {})
    termine = (r.get("calendarEvents", {}).get("earnings", {}) or {}).get("earningsDate") or []
    z = {
        "kgv": _roh(sd.get("trailingPE")), "kgv_erwartet": _roh(sd.get("forwardPE")),
        "marktwert": _roh(sd.get("marketCap")), "dividende": _roh(sd.get("dividendYield")),
        "umsatz_wachstum": _roh(fd.get("revenueGrowth")), "gewinn_wachstum": _roh(fd.get("earningsGrowth")),
        "marge": _roh(fd.get("profitMargins")), "verschuldung": _roh(fd.get("debtToEquity")),
        "empfehlung": fd.get("recommendationKey"), "kursziel": _roh(fd.get("targetMeanPrice")),
        "analysten": _roh(fd.get("numberOfAnalystOpinions")), "waehrung": sd.get("currency"),
        "quartalszahlen": _roh(termine[0]) if termine else None, "beta": _roh(ks.get("beta")),
    }
    return {k: v for k, v in z.items() if v not in (None, "", "none")}


# ---------- Zwischenspeicher und Text für die KI ----------

ZEITBUDGET_S = 75        # danach Rest überspringen: Stop-Loss-Prüfung und Trades dürfen nicht warten
FEHLER_SPERRE_MS = 3600000


def _teil(a, jetzt, kurz, alle_ms, abruf, fehler, s):
    """Ein Teil (h = Stunde, d = Tag, z = Zahlen): nur wenn fällig und nicht durch einen Fehler gesperrt."""
    if jetzt - a.get(f"ts_{kurz}", 0) < alle_ms or jetzt - a.get(f"err_{kurz}", 0) < FEHLER_SPERRE_MS:
        return
    try:
        a.update(abruf())
        a[f"ts_{kurz}"] = jetzt
        a.pop(f"err_{kurz}", None)
    except Exception as e:
        a[f"err_{kurz}"] = jetzt
        fehler.append(f"Analyse {s} ({kurz}): {str(e)[:120]}")


def aktualisieren(st, werte, jetzt):
    """werte: {symbol: (name, klasse)}. Schreibt st['analyse'] und gibt Fehlermeldungen zurück."""
    import time
    start = time.monotonic()
    alt = st.get("analyse") or {}
    neu, fehler, uebersprungen = {}, [], 0
    for s, (_, klasse) in werte.items():
        a = dict(alt.get(s) or {})
        if time.monotonic() - start > ZEITBUDGET_S:
            uebersprungen += 1
        else:
            krypto = klasse == "krypto"

            def stunde():
                k = kerzen_krypto(s, 3600) if krypto else kerzen_boerse(s, "1h", "1mo")
                return {**{x: None for x in ("rsi_1h", "bb_1h", "macd_1h", "vol_24h")}, **stunden_auswertung(k, krypto)}

            def tag():
                k = kerzen_krypto(s, 86400) if krypto else kerzen_boerse(s, "1d", "1y")
                return {"vol_1d": None, **tages_auswertung(k, klasse)}

            _teil(a, jetzt, "h", STUNDE_ALLE_MS, stunde, fehler, s)
            _teil(a, jetzt, "d", TAG_ALLE_MS, tag, fehler, s)
            if klasse == "aktie":
                _teil(a, jetzt, "z", ZAHLEN_ALLE_MS, lambda: {"zahlen": unternehmenszahlen(s)}, fehler, s)
        neu[s] = {k: (round(v, 3) if isinstance(v, float) else v) for k, v in a.items() if v is not None}
    if uebersprungen:
        fehler.append(f"Analyse: Zeitbudget erreicht, {uebersprungen} Werte diesmal nicht aufgefrischt")
    st["analyse"] = neu
    return fehler


def _p(v, stellen=1):
    return f"{v:+.{stellen}f} %"


def _gross(v):
    for grenze, einheit in ((1e12, "Bio."), (1e9, "Mrd."), (1e6, "Mio.")):
        if abs(v) >= grenze:
            return f"{v / grenze:.1f} {einheit}"
    return f"{v:.0f}"


def zeile(a):
    """Eine kompakte Zeile Technik (und bei Aktien eine Zeile Zahlen) für den Lagetext."""
    t = []
    ch = [f"{n} {_p(a[k])}" for k, n in (("chg_1w", "1 Woche"), ("chg_1m", "1 Monat"), ("chg_3m", "3 Monate")) if k in a]
    if ch:
        t.append("Verlauf " + ", ".join(ch))
    sm = [f"SMA{n} {_p(a[f'sma{n}'])}" for n in (20, 50, 200) if f"sma{n}" in a]
    if sm:
        t.append("Abstand zu " + ", ".join(sm))
    if "vom_hoch" in a:
        sp = a.get("spanne", "52W")
        t.append(f"{sp}-Hoch {_p(a['vom_hoch'])}, {sp}-Tief {_p(a['vom_tief'])}")
    r = [f"{n} {a[k]:.0f}" for k, n in (("rsi_1h", "1h"), ("rsi_1d", "1T")) if k in a]
    if r:
        t.append("RSI " + " / ".join(r))
    if "macd_1h" in a:
        t.append(f"MACD 1h {a['macd_1h']}")
    if "bb_1h" in a:
        t.append(f"Bollinger %B 1h {a['bb_1h']:.2f}")
    if "atr_1d" in a:
        t.append(f"ATR {a['atr_1d']:.1f} %/Tag")
    v = [f"{n} {a[k]:.1f}x Schnitt" for k, n in (("vol_24h", "letzte 24 Std"), ("vol_vortag", "letzter Handelstag")) if k in a]
    if v:
        t.append("Volumen " + ", ".join(v))
    out = ["  Technik: " + "; ".join(t)] if t else []
    z = a.get("zahlen") or {}
    if z:
        u = []
        if "kgv" in z or "kgv_erwartet" in z:
            u.append("KGV " + " / erwartet ".join(f"{z[k]:.1f}" for k in ("kgv", "kgv_erwartet") if k in z))
        if "marktwert" in z:
            u.append(f"Börsenwert {_gross(z['marktwert'])} {z.get('waehrung', '')}".rstrip())
        for k, n in (("umsatz_wachstum", "Umsatz"), ("gewinn_wachstum", "Gewinn")):
            if k in z:
                u.append(f"{n} {_p(z[k] * 100)} ggü. Vorjahr")
        if "marge" in z:
            u.append(f"Marge {z['marge'] * 100:.1f} %")
        if "verschuldung" in z:
            u.append(f"Schulden/Eigenkapital {z['verschuldung']:.0f} %")
        if "dividende" in z:
            u.append(f"Dividende {z['dividende'] * 100:.1f} %")
        if "empfehlung" in z:
            u.append(f"Analysten: {z['empfehlung']}" + (f" ({z['analysten']:.0f})" if "analysten" in z else "")
                     + (f", Kursziel {z['kursziel']:.2f} {z.get('waehrung', '')}".rstrip() if "kursziel" in z else ""))
        if "quartalszahlen" in z:
            import datetime
            tag = datetime.datetime.fromtimestamp(z["quartalszahlen"], tz=datetime.timezone.utc)
            u.append("nächste Quartalszahlen " + tag.strftime("%d.%m.%Y"))
        if "beta" in z:
            u.append(f"Beta {z['beta']:.2f}")
        out.append("  Zahlen: " + "; ".join(u))
    return out
