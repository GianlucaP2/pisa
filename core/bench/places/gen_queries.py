"""Writes queries.json (fixed, synthetic). Kept so the file can be regenerated and reviewed; the checked-in
JSON is what a run reads."""

import json
from pathlib import Path

CITIES = {
    "florence": {"en": "Florence", "it": "Firenze", "lat": 43.771, "lon": 11.256},
    "rome": {"en": "Rome", "it": "Roma", "lat": 41.903, "lon": 12.496},
    "milan": {"en": "Milan", "it": "Milano", "lat": 45.464, "lon": 9.19},
}
KINDS = {
    "breakfast": ("breakfast", "colazione"),
    "lunch": ("lunch", "pranzo"),
    "aperitivo": ("aperitivo", "aperitivo"),
    "dinner": ("dinner", "cena"),
    "bar": ("bar", "bar"),
    "pharmacy": ("pharmacy", "farmacia"),
    "museum": ("museum", "museo"),
}


def build() -> dict[str, object]:
    queries = [
        {
            "id": f"{city}-{kind}-{lang}",
            "city": city,
            "kind": kind,
            "lang": lang,
            "text": f"{words[0 if lang == 'en' else 1]} {'in' if lang == 'en' else 'a'} {names[lang]}",
        }
        for lang in ("en", "it")
        for city, names in CITIES.items()
        for kind, words in KINDS.items()
    ]
    return {"radius_m": 3000, "cities": CITIES, "queries": queries}


if __name__ == "__main__":
    out = Path(__file__).with_name("queries.json")
    out.write_text(json.dumps(build(), indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
