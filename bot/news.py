"""Nachrichten lesen und bewerten.

Quellen (kostenlos, ohne Konto):
  Welt und Wirtschaft: BBC World, BBC Business, Tagesschau, CNBC Top News
  Krypto: CoinDesk
  Je beobachtetem Wert: Yahoo Finance (Meldungen zum Kürzel)
Dazu bekommt sie je Wert Chart-Lage, Volumen, Indikatoren und bei Aktien Unternehmenszahlen (analyse.py).
Entscheidung: Claude (Anthropic-API, Schlüssel als GitHub-Secret ANTHROPIC_API_KEY, Modell über
KI_MODELL einstellbar) liest die Schlagzeilen zusammen mit Kursen, Bargeld und offenen Positionen und
entscheidet frei: welche Werte gekauft (Long) oder leerverkauft (Short) werden, mit welchem Hebel,
Stop-Loss, Take-Profit und welcher Haltedauer, und welche offenen Positionen geschlossen werden.
Dazu bewertet es je betroffenem Wert die Nachrichtenlage (-1 bis +1, Sicherheit, Grund).
Ohne KI greift eine einfache Wortliste, die nur anzeigt und nie handelt. Ergebnis in state["news"].
"""
import email.utils
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

FEEDS = {
    "BBC World": "https://feeds.bbci.co.uk/news/world/rss.xml",
    "BBC Business": "https://feeds.bbci.co.uk/news/business/rss.xml",
    "Tagesschau": "https://www.tagesschau.de/xml/rss2/",
    "CNBC": "https://www.cnbc.com/id/100003114/device/rss/rss.html",
    "CoinDesk": "https://www.coindesk.com/arc/outboundfeeds/rss/",
}
MAX_ALTER_H = 6          # ältere Meldungen ignorieren
KI_ABSTAND_MIN = 15      # höchstens alle 15 Minuten die KI fragen (Freikontingent)
KI_MODELL = os.environ.get("KI_MODELL") or "claude-haiku-5-5"

POS = r"\b(beat|beats|surge|surges|soar|soars|jump|jumps|rall(y|ies)|record|upgrade|upgraded|raises? guidance|strong demand|approval|approved|buyback|profit rises|rekord|steigt|gewinnsprung|übertrifft|hochgestuft)\b"
NEG = r"\b(falls?|drops?|slides?|sinks?|declines?|down \d|miss|misses|plunge|plunges|slump|slumps|tumble|tumbles|crash|downgrade|downgraded|cuts? guidance|lawsuit|probe|investigation|recall|fraud|hack|hacked|bankrupt|layoffs?|sanction|ban|warns?|sinkt|einbruch|verlust|herabgestuft|klage|ermittlung)\b"


def holen(url, daten=None, kopf=None, zeit=20):
    req = urllib.request.Request(url, data=daten, headers={"User-Agent": "Mozilla/5.0 (trading-demo)", **(kopf or {})})
    with urllib.request.urlopen(req, timeout=zeit) as r:
        return r.read()


def schlagzeilen(werte, jetzt_s):
    """Liste von Meldungen: {id, titel, quelle, ts, bezug (Symbol oder '')}."""
    out, gesehen = [], set()

    def neu(titel, quelle, ts, bezug="", link=""):
        titel = re.sub(r"\s+", " ", titel or "").strip()
        key = re.sub(r"\W", "", titel.lower())[:80]
        if not titel or key in gesehen or jetzt_s - ts > MAX_ALTER_H * 3600:
            return
        gesehen.add(key)
        out.append({"id": key[:40], "titel": titel[:200], "quelle": quelle, "ts": int(ts), "bezug": bezug, "link": link if link.startswith("https://") else ""})

    for name, url in FEEDS.items():
        try:
            root = ET.fromstring(holen(url))
            for it in root.findall(".//item")[:30]:
                d = it.findtext("pubDate")
                ts = email.utils.parsedate_to_datetime(d).timestamp() if d else jetzt_s
                neu(it.findtext("title"), name, ts, "", it.findtext("link") or "")
        except Exception:
            continue
    for s, (name, klasse) in werte.items():
        q = s.replace(".DE", "") if klasse != "krypto" else f"{s}-USD"
        if s.endswith(".DE"):
            q = name  # deutsche Kürzel liefern bei Yahoo kaum News, der Name schon
        try:
            d = json.loads(holen(f"https://query1.finance.yahoo.com/v1/finance/search?q={urllib.request.quote(q)}&newsCount=4&quotesCount=0"))
            for n in d.get("news", []):
                neu(n.get("title"), n.get("publisher", "Yahoo"), n.get("providerPublishTime", jetzt_s), s, n.get("link", ""))
        except Exception:
            continue
    return sorted(out, key=lambda x: -x["ts"])


SCHEMA = {
    "type": "object",
    "properties": {
        "stimmung": {"type": "number"},
        "stimmung_grund": {"type": "string"},
        "werte": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string"},
                "score": {"type": "number"},
                "sicherheit": {"type": "number"},
                "grund": {"type": "string"},
                "meldungen": {"type": "array", "items": {"type": "integer"}},
            },
            "required": ["symbol", "score", "sicherheit", "grund", "meldungen"],
            "additionalProperties": False,
        }},
        "plan": {"type": "string"},
        "schliessen": {"type": "array", "items": {
            "type": "object",
            "properties": {"symbol": {"type": "string"}, "grund": {"type": "string"}},
            "required": ["symbol", "grund"],
            "additionalProperties": False,
        }},
        "eroeffnen": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string"},
                "richtung": {"type": "string", "enum": ["long", "short"]},
                "hebel": {"type": "integer"},
                "stop_loss_pct": {"type": "number"},
                "take_profit_pct": {"type": "number"},
                "haltedauer_min": {"type": "integer"},
                "grund": {"type": "string"},
            },
            "required": ["symbol", "richtung", "hebel", "stop_loss_pct", "take_profit_pct", "haltedauer_min", "grund"],
            "additionalProperties": False,
        }},
    },
    "required": ["stimmung", "stimmung_grund", "werte", "plan", "schliessen", "eroeffnen"],
    "additionalProperties": False,
}

# Drei Risikostufen, in der App wählbar. Innerhalb der Leitplanken der Stufe entscheidet die KI frei.
STUFEN = {
    "vorsichtig": {"name": "Vorsichtig", "hebel_min": 1, "hebel_max": 3, "sl_min": 0.2, "sl_max": 3.0, "tp_min": 0.2, "tp_max": 8.0,
                   "halte_min": 30, "halte_max": 1440, "einsatz": 100.0, "max_positionen": 2,
                   "text": "Handle nur bei sehr klaren, frischen Nachrichten mit hoher Sicherheit. Lieber gar nicht handeln als unsicher. "
                           "Niedriger Hebel, enger Stop-Loss, Kapitalerhalt geht vor Gewinn."},
    "ausgewogen": {"name": "Ausgewogen", "hebel_min": 1, "hebel_max": 10, "sl_min": 0.2, "sl_max": 8.0, "tp_min": 0.2, "tp_max": 20.0,
                   "halte_min": 15, "halte_max": 1440, "einsatz": 150.0, "max_positionen": 4,
                   "text": "Handle bei klaren Nachrichten mit spürbarem Einfluss. Wähle den Hebel passend zur Sicherheit, "
                           "Chance und Risiko sollen in einem vernünftigen Verhältnis stehen."},
    "mutig": {"name": "Mutig", "hebel_min": 1, "hebel_max": 100, "sl_min": 0.1, "sl_max": 20.0, "tp_min": 0.1, "tp_max": 50.0,
              "halte_min": 10, "halte_max": 1440, "einsatz": 200.0, "max_positionen": 6,
              "text": "Du darfst auch auf mittelstarke Nachrichten setzen und hohe Hebel nutzen, wenn du überzeugt bist. "
                      "Größere Schwankungen und Verluste sind in Ordnung, gesucht sind große Chancen."},
    "extrem": {"name": "Extrem", "hebel_min": 20, "hebel_max": 100, "sl_min": 0.1, "sl_max": 5.0, "tp_min": 0.2, "tp_max": 50.0,
               "halte_min": 10, "halte_max": 720, "einsatz": 100.0, "max_positionen": 8, "ki_abstand_min": 0, "pflicht": True,
               "text": "Extrem-Modus: Du handelst in jedem Lauf. Solange Plätze frei und Geld da ist, eröffnest du mindestens eine neue "
                       "Position, auch bei schwachen oder nur leicht positiven oder negativen Nachrichten. Jede erkennbare Tendenz reicht, "
                       "notfalls entscheidet die Kursbewegung der letzten Stunde über die Richtung. Nutze hohe Hebel ab 20x. "
                       "Verluste und Liquidationen sind Teil des Spiels."},
}
STANDARD_STUFE = "ausgewogen"


def ki_bewerten(meldungen, werte, lage="", G=None):
    """Claude bewertet die Schlagzeilen und entscheidet über Trades. Braucht ANTHROPIC_API_KEY (GitHub-Secret), sonst None."""
    if not os.environ.get("ANTHROPIC_API_KEY") or not meldungen:
        return None
    try:
        import anthropic
    except ImportError:
        print("KI: Paket anthropic fehlt")
        return None
    liste = "\n".join(f"{i}. [{m['quelle']}{', zu ' + m['bezug'] if m['bezug'] else ''}] {m['titel']}" for i, m in enumerate(meldungen[:60]))
    werte_txt = ", ".join(f"{s} ({n})" for s, (n, _) in werte.items())
    G = G or STUFEN[STANDARD_STUFE]
    prompt = (
        "Du bist der Händler eines Demo-Trading-Bots, der nur mit Spielgeld handelt (kein echtes Geld). Du entscheidest "
        "komplett selbst, auf Grundlage der Nachrichten, der Chart-Lage, des Volumens, der Indikatoren und bei Aktien der "
        "Unternehmenszahlen: welche Werte du kaufst (long) oder "
        "leerverkaufst (short), mit welchem Hebel, wo Stop-Loss und Take-Profit liegen, wie lange du höchstens hältst und "
        "welche offenen Positionen du jetzt schließt. "
        + ("" if G.get("pflicht") else "Nichts zu tun ist ausdrücklich erlaubt, wenn weder Nachrichten noch Chart-Lage einen klaren Anlass geben.")
        + "\n\n"
        f"Risikostufe, die der Nutzer gewählt hat: {G['name']}. {G['text']}\n\n"
        f"Lage:\n{lage}\n\n"
        f"Schlagzeilen (Nummer, Quelle, Bezug):\n{liste}\n\n"
        "Regeln für deine Antwort:\n"
        f"- hebel ganzzahlig von {G['hebel_min']} bis {G['hebel_max']}. Bedenke: Bei Hebel x ist der Einsatz weg, wenn der Kurs "
        "um 100/x Prozent gegen dich läuft (Liquidation). Stop-Loss sollte davor liegen.\n"
        f"- stop_loss_pct und take_profit_pct sind Kursbewegungen in Prozent (Stop-Loss {G['sl_min']} bis {G['sl_max']}, "
        f"Take-Profit {G['tp_min']} bis {G['tp_max']}). haltedauer_min von {G['halte_min']} bis {G['halte_max']}.\n"
        "- Eröffne nur Werte, die laut Lage handelbar sind, die nicht schon offen sind, und höchstens so viele, wie Plätze frei sind. "
        "Ordne eroeffnen nach Überzeugung, die stärkste Idee zuerst.\n"
        "- schliessen nur für offene Positionen, wenn die Nachrichtenlage dagegen spricht oder der Grund weggefallen ist.\n"
        "- So nutzt du die Lage-Daten je Wert: Verlauf und Abstand zu den Durchschnitten (SMA20/50/200) zeigen den Trend. "
        "RSI über 70 heißt überkauft, unter 30 überverkauft. MACD zeigt das Momentum, Bollinger %B nahe 1 oder 0 den Rand der "
        "üblichen Schwankung. Volumen über 1,5x Schnitt bestätigt eine Bewegung, schwaches Volumen macht sie unsicher. "
        "ATR ist die typische Tagesschwankung: einen Stop-Loss deutlich unterhalb davon reißt schon normales Rauschen. "
        "Bei Aktien zählen KGV, Wachstum, Marge, Analystenmeinung und ob bald Quartalszahlen kommen (dann springt der Kurs oft). "
        + ("Nutze die Daten vor allem für Richtung, Hebel und Stop-Loss.\n" if G.get("pflicht") else
           "Eine gute Idee hat einen Anlass in den Nachrichten oder ein klares Chartsignal und widerspricht den anderen Daten nicht.\n") +
        "- Bekannte, schon eingepreiste Nachrichten gewichtest du schwächer. Weltnachrichten (Zinsen, Kriege, Zölle) wirken "
        "auf Indizes, ETFs und Krypto.\n"
        "- werte: Nachrichtenlage je betroffenem Wert, score -1 (sehr negativ) bis 1 (sehr positiv), sicherheit 0 bis 1, "
        "meldungen sind die Nummern der Schlagzeilen. stimmung ist die allgemeine Marktstimmung von -1 bis 1.\n"
        "- plan: ein bis zwei Sätze, was du jetzt tust und warum. Alle Gründe kurz und auf Deutsch."
    )
    try:
        client = anthropic.Anthropic(max_retries=2, timeout=90.0)
        r = client.messages.create(
            model=KI_MODELL,
            max_tokens=8000,
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
            messages=[{"role": "user", "content": prompt}],
        )
    except anthropic.AuthenticationError:
        print("KI: API-Schlüssel ungültig")
        return None
    except anthropic.RateLimitError:
        print("KI: Limit erreicht, später erneut")
        return None
    except anthropic.APIStatusError as e:
        print("KI-Fehler", e.status_code, str(e.message)[:200])
        return None
    except anthropic.APIConnectionError:
        print("KI: keine Verbindung")
        return None
    if r.stop_reason != "end_turn":
        print("KI: unvollständige Antwort,", r.stop_reason)
        return None
    text = next((b.text for b in r.content if b.type == "text"), "")
    try:
        return json.loads(text)
    except ValueError:
        print("KI: Antwort kein JSON")
        return None


def wortliste(meldungen, werte):
    werte_out = {}
    for m in meldungen:
        if not m["bezug"]:
            continue
        # Verb am Satzanfang zählt, "after huge rally" usw. nicht: nur die ersten 8 Wörter
        kopf = " ".join(m["titel"].split()[:8])
        p, n = len(re.findall(POS, kopf, re.I)), len(re.findall(NEG, kopf, re.I))
        if p == n:
            continue
        w = werte_out.setdefault(m["bezug"], {"symbol": m["bezug"], "score": 0.0, "sicherheit": 0.4, "grund": "", "meldungen": []})
        w["score"] = max(-1, min(1, w["score"] + (0.35 if p > n else -0.35)))
        w["grund"] = f"Schlagzeile: {m['titel'][:90]}"
    return {"stimmung": 0, "stimmung_grund": "Ohne KI bewertet (Wortliste).", "werte": list(werte_out.values())}


def aktualisieren(st, werte, jetzt, lage="", positionen_offen=False, G=None):
    """Holt Meldungen, lässt die KI höchstens alle 15 Minuten entscheiden, schreibt st['news'].
    Gibt die frische KI-Entscheidung zurück (dict) oder None, wenn diesmal keine neue vorliegt."""
    jetzt_s = jetzt // 1000
    alt = st.get("news", {})
    meldungen = schlagzeilen(werte, jetzt_s)
    bekannt = set(alt.get("gelesen", []))
    neue = [m for m in meldungen if m["id"] not in bekannt]
    news = {**alt, "meldungen": meldungen[:40], "stand": jetzt}
    ki_zuletzt_ok = alt.get("quelle", "").startswith("KI")
    abstand = (G or {}).get("ki_abstand_min", KI_ABSTAND_MIN)
    faellig = jetzt - alt.get("bewertet", 0) >= abstand * 60000 or not ki_zuletzt_ok
    entscheidung = None
    # Spätestens stündlich fragen, auch ohne neue Schlagzeilen: sonst würde ein reines Chartsignal nie gesehen
    stuendlich = jetzt - alt.get("bewertet", 0) >= 60 * 60000
    if (neue or positionen_offen or not ki_zuletzt_ok or stuendlich or (G or {}).get("pflicht")) and faellig:
        erg = ki_bewerten(meldungen[:60], werte, lage, G)
        if erg:
            entscheidung = {"schliessen": erg.get("schliessen", []), "eroeffnen": erg.get("eroeffnen", [])}
        quelle = f"KI ({KI_MODELL})" if erg else "Wortliste"
        erg = erg or wortliste(meldungen, werte)
        sig = {}
        for w in erg.get("werte", []):
            s = str(w.get("symbol", "")).upper()
            if s not in werte:
                continue
            try:
                sc, si = max(-1.0, min(1.0, float(w.get("score", 0)))), max(0.0, min(1.0, float(w.get("sicherheit", 0))))
            except (TypeError, ValueError):
                continue
            idx = [i for i in w.get("meldungen", []) if isinstance(i, int) and 0 <= i < len(meldungen)]
            sig[s] = {"score": round(sc, 2), "sicherheit": round(si, 2), "grund": str(w.get("grund", ""))[:200], "ts": jetzt,
                      "titel": [meldungen[i]["titel"] for i in idx[:3]]}
        # Signale älter als 3 Stunden verfallen, neue überschreiben
        bisher = {s: v for s, v in alt.get("signale", {}).items() if jetzt - v["ts"] < 3 * 3600000}
        news.update({"signale": {**bisher, **sig}, "bewertet": jetzt, "quelle": quelle,
                     "stimmung": erg.get("stimmung", 0), "stimmung_grund": str(erg.get("stimmung_grund", ""))[:200],
                     "plan": str(erg.get("plan", ""))[:300] if entscheidung else "Ohne KI handelt der Bot nicht neu, er überwacht nur Stop-Loss, Take-Profit und Haltedauer.",
                     "gelesen": list({m["id"] for m in meldungen} | bekannt)[-400:]})
    else:
        news["signale"] = {s: v for s, v in alt.get("signale", {}).items() if jetzt - v["ts"] < 3 * 3600000}
    st["news"] = news
    return entscheidung
