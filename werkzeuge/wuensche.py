"""Holt Speicher-Wünsche aus der App ab und übernimmt sie in meine_werte.json.

Die Seite schickt jeden Klick auf „Speichern“ oder „Entfernen“ als kleine Nachricht an
ntfy.sh (kein Konto nötig). Dieses Skript läuft vor jedem Bot-Lauf, liest die Nachrichten der
letzten 12 Stunden in zeitlicher Reihenfolge und wendet sie an. Mehrfaches Anwenden ergibt
dasselbe Ergebnis, deshalb braucht es keinen Merker, welche Nachricht schon verarbeitet ist.

Jede Nachricht wird streng geprüft: Aktien und ETFs müssen in universum.json stehen,
Krypto muss bei Coinbase in Euro handelbar sein. Höchstens 40 Werte.

  python werkzeuge/wuensche.py
Außerdem die Risikostufe des Bots ({"aktion": "risiko", "stufe": "vorsichtig"|"ausgewogen"|"mutig"|"extrem"}),
gespeichert in einstellungen.json. Die letzte Nachricht gewinnt.
Außerdem Handelszeit und Tageslimits ({"aktion": "limit", "zeit_an", "von", "bis", "max_trades", "stopp_gewinne",
"tagesziel", "verlustgrenze", "schliessen", "sichern_ab"}), gespeichert unter "limit". Auch hier gewinnt die letzte Nachricht.
Mehrere Depots: risiko- und limit-Nachrichten tragen "depot" (fehlt = Hauptdepot) und landen in
einstellungen-<id>.json. {"aktion": "depot_neu", "id": "d" + 6 Zeichen, "name", "start"} legt ein Depot in depots.json an,
{"aktion": "depot_loeschen", "id"} entfernt es (nie das Hauptdepot). Höchstens 4 Depots.
Schreibt meine_werte.json und einstellungen.json nur bei Änderungen und gibt dann 'geaendert=1' in GITHUB_OUTPUT aus.
"""
import json
import os
import re
import urllib.request
from pathlib import Path

import depots as depotmodul

KANAL = "trading-demo-2851473014d96c49"
DATEI = Path("meine_werte.json")
EINSTELLUNGEN = Path("einstellungen.json")
STUFEN = ("vorsichtig", "ausgewogen", "mutig", "extrem")
UNIVERSUM = Path("universum.json")
MAX = 40


def holen(url):
    req = urllib.request.Request(url, headers={"User-Agent": "trading-demo-bot"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read().decode("utf-8", "replace")


def limit_pruefen(e):
    """Nur bekannte Felder mit gültigen Werten übernehmen. Ungültige Uhrzeit: ganze Nachricht verwerfen."""
    L = {"zeit_an": bool(e.get("zeit_an")), "schliessen": bool(e.get("schliessen"))}
    for k in ("von", "bis"):
        v = str(e.get(k, ""))
        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", v):
            return None
        L[k] = v
    try:
        L["max_trades"] = max(0, min(50, int(e.get("max_trades") or 0)))
        L["stopp_gewinne"] = max(0, min(20, int(e.get("stopp_gewinne") or 0)))
        L["tagesziel"] = round(max(0.0, min(10000.0, float(e.get("tagesziel") or 0))), 2)
        L["verlustgrenze"] = round(max(0.0, min(10000.0, float(e.get("verlustgrenze") or 0))), 2)
        L["sichern_ab"] = round(max(0.0, min(1000000.0, float(e.get("sichern_ab") or 0))), 2)
    except (TypeError, ValueError):
        return None
    return L


def nachrichten():
    zeilen = holen(f"https://ntfy.sh/{KANAL}/json?poll=1&since=12h").splitlines()
    out = []
    for z in zeilen:
        try:
            n = json.loads(z)
            if n.get("event") == "message":
                out.append((n["time"], n["id"], json.loads(n["message"])))
        except (ValueError, KeyError, TypeError):
            continue
    return sorted(out, key=lambda x: (x[0], x[1]))


def main():
    uni = {x[0]: x for x in json.loads(UNIVERSUM.read_text())} if UNIVERSUM.exists() else {}
    krypto_ok = {}
    liste = json.loads(DATEI.read_text()) if DATEI.exists() else []
    vorher = json.dumps(liste)
    dep = depotmodul.laden()
    dep_vorher = json.dumps(dep)
    E, E_vorher = {}, {}   # Einstellungen je Depot-ID, erst bei Bedarf geladen

    def einst_von(i):
        if i not in E:
            pfad = Path(depotmodul.dateien(i)[1])
            try:
                E[i] = json.loads(pfad.read_text())
            except Exception:
                E[i] = {}
            E_vorher[i] = json.dumps(E[i], sort_keys=True)
        return E[i]

    log = []
    for zeit, _, e in nachrichten():
        if not isinstance(e, dict):
            continue
        a = e.get("aktion")
        if a == "depot_neu":
            i = str(e.get("id", ""))
            if re.fullmatch(r"d[a-z0-9]{6}", i) and not any(d["id"] == i for d in dep) and len(dep) < depotmodul.MAX:
                try:
                    start = round(max(10.0, min(100000.0, float(e.get("start")))), 2)
                except (TypeError, ValueError):
                    continue
                name = re.sub(r"[^\w .,&()+€'/-]", "", str(e.get("name", "")))[:30].strip() or f"Depot {start:.0f} €"
                dep.append({"id": i, "name": name, "start": start})
                log.append(f"Depot neu: {name} ({start:.2f} €)")
            continue
        if a == "depot_loeschen":
            i = str(e.get("id", ""))
            if i != "haupt" and any(d["id"] == i for d in dep):
                dep = [d for d in dep if d["id"] != i]
                log.append(f"Depot gelöscht: {i}")
            continue
        if a in ("risiko", "limit"):
            i = str(e.get("depot") or "haupt")
            if not any(d["id"] == i for d in dep):
                continue
            einst = einst_von(i)
            if a == "risiko":
                if e.get("stufe") in STUFEN and zeit >= einst.get("seit", 0):
                    E[i] = {**einst, "stufe": e["stufe"], "seit": zeit}
            elif zeit >= einst.get("limit_seit", 0):
                L = limit_pruefen(e)
                if L is not None:
                    E[i] = {**einst, "limit": L, "limit_seit": zeit}
            continue
        aktion, sym, typ = str(e.get("aktion", "")), str(e.get("symbol", "")).upper().strip(), str(e.get("typ", ""))
        if aktion not in ("hinzufuegen", "entfernen") or typ not in ("aktie", "etf", "krypto"):
            continue
        if typ == "krypto":
            if not re.fullmatch(r"[A-Z0-9]{2,10}", sym):
                continue
            if sym not in krypto_ok:
                try:
                    p = json.loads(holen(f"https://api.exchange.coinbase.com/products/{sym}-EUR"))
                    krypto_ok[sym] = p.get("status") == "online" and not p.get("trading_disabled")
                except Exception:
                    krypto_ok[sym] = False
            if not krypto_ok[sym]:
                continue
            name, boerse = re.sub(r"[^\w .,&()+'/-]", "", str(e.get("name", "")))[:60].strip() or sym, "Coinbase"
        else:
            u = uni.get(sym)
            if not u or u[2] != typ:
                continue
            name, boerse = u[1], u[3]  # Name und Börse aus der eigenen Liste, nicht aus der Nachricht
        drin = any(x["symbol"] == sym for x in liste)
        if aktion == "hinzufuegen" and not drin:
            if len(liste) >= MAX:
                log.append(f"voll, {sym} nicht übernommen")
                continue
            liste.append({"symbol": sym, "name": name, "typ": typ, "boerse": boerse})
            log.append(f"+ {sym}")
        elif aktion == "entfernen" and drin:
            liste = [x for x in liste if x["symbol"] != sym]
            log.append(f"- {sym}")
    einst_neu = False
    for i, einst in E.items():
        if json.dumps(einst, sort_keys=True) != E_vorher[i]:
            Path(depotmodul.dateien(i)[1]).write_text(json.dumps(einst, ensure_ascii=False, indent=1) + "\n")
            log.append(f"Einstellungen {i}: Stufe {einst.get('stufe', '-')}, Limit {einst.get('limit', '-')}")
            einst_neu = True
    if json.dumps(dep) != dep_vorher:
        depotmodul.DATEI.write_text(json.dumps([d for d in dep if d["id"] != "haupt"], ensure_ascii=False, indent=1) + "\n")
        einst_neu = True
    geaendert = json.dumps(liste) != vorher
    if geaendert:
        DATEI.write_text(json.dumps(liste, ensure_ascii=False, indent=1) + "\n")
    if geaendert or einst_neu:
        if os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a") as f:
                f.write("geaendert=1\n")
    print("Wünsche:", ", ".join(log) if log else "keine neuen", "| Liste:", ", ".join(x["symbol"] for x in liste) or "leer")


if __name__ == "__main__":
    main()
