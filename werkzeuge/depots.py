"""Liste der Spielgeld-Depots (depots.json, von der App über wuensche.py gepflegt).

Gibt je Depot eine Zeile aus:  id|statedatei|einstellungsdatei|startkapital
Das Hauptdepot nutzt weiter state.json und einstellungen.json, alle anderen eigene Dateien.

  python werkzeuge/depots.py
"""
import json
import re
from pathlib import Path

DATEI = Path("depots.json")
HAUPT = {"id": "haupt", "name": "Hauptdepot", "start": 1000.0}
MAX = 4


def dateien(depot_id):
    if depot_id == "haupt":
        return "state.json", "einstellungen.json"
    return f"state-{depot_id}.json", f"einstellungen-{depot_id}.json"


def laden():
    try:
        roh = json.loads(DATEI.read_text())
    except Exception:
        roh = []
    liste = [dict(HAUPT)]
    for d in roh if isinstance(roh, list) else []:
        if not isinstance(d, dict):
            continue
        i = str(d.get("id", ""))
        if i == "haupt" or not re.fullmatch(r"d[a-z0-9]{6}", i) or any(x["id"] == i for x in liste):
            continue
        try:
            start = round(max(10.0, min(100000.0, float(d.get("start")))), 2)
        except (TypeError, ValueError):
            continue
        name = re.sub(r"[^\w .,&()+€'/-]", "", str(d.get("name", "")))[:30].strip() or f"Depot {start:.0f} €"
        liste.append({"id": i, "name": name, "start": start})
    return liste[:MAX]


if __name__ == "__main__":
    for d in laden():
        st, ei = dateien(d["id"])
        print(f"{d['id']}|{st}|{ei}|{d['start']}")
