"""Flits-instellingen: beheerd vanuit de Flash-website (retained MQTT), lokaal bewaard.

De grenzen hieronder zijn de veiligheidsgrens (< 3 flitsen/s, fotosensitiviteit) en
gelden ongeacht wat de website stuurt. Pas verhogen na een meting op de lamp.
"""

import json
import math
import os
from dataclasses import asdict, dataclass

TOPIC = "flash/settings"
APPLIED_TOPIC = "flash/settings/applied"
CACHE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "flash_settings.json")

LIMITS = {                          # veld: (min, max, type)
    "flashSpeed":    (1, 230, int),     # DMX-rate (230 + 0.5s = ~2 flitsen)
    "flashLevel":    (1, 255, int),     # flits-intensiteit
    "flashDuration": (0.1, 0.5, float), # s dat de dimmer-gate open staat
    "cooldown":      (1.0, 60.0, float),  # s globaal minimum tussen flitsen
    "dedupWindow":   (1.0, 60.0, float),  # s zelfde (feed, trackId) negeren
}


@dataclass(frozen=True)
class Settings:
    flashSpeed: int = 230
    flashLevel: int = 255
    flashDuration: float = 0.5
    cooldown: float = 1.0
    dedupWindow: float = 10.0
    flashEnabled: bool = True     # uit = lamp blijft donker, tickets lopen apart


def parse(data):
    """Valideer alles-of-niets; ValueError bij een ontbrekende of onveilige waarde."""
    if not isinstance(data, dict):
        raise ValueError("geen object")
    values = {}
    for key, (low, high, kind) in LIMITS.items():
        value = data.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{key} is geen getal")
        if not math.isfinite(value) or not low <= value <= high:
            raise ValueError(f"{key}={value} buiten {low}-{high}")
        if kind is int and value != int(value):
            raise ValueError(f"{key}={value} is geen geheel getal")
        values[key] = kind(value)
    # Optioneel: een oudere website stuurt het veld niet -> flits blijft aan.
    enabled = data.get("flashEnabled", True)
    if not isinstance(enabled, bool):
        raise ValueError("flashEnabled is geen boolean")
    values["flashEnabled"] = enabled
    return Settings(**values)


def load(path=CACHE_FILE):
    """Laatst bewaarde geldige instellingen, anders de defaults."""
    try:
        with open(path) as f:
            return parse(json.load(f))
    except FileNotFoundError:
        return Settings()
    except (OSError, ValueError) as e:
        print(f"flits-cache genegeerd ({e}); defaults actief", flush=True)
        return Settings()


def save(settings, path=CACHE_FILE):
    """Atomair wegschrijven, zodat stroomuitval geen half bestand achterlaat."""
    tmp = f"{path}.tmp"
    with open(tmp, "w") as f:
        json.dump(asdict(settings), f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
