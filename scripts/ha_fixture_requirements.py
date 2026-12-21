"""Vypsat přesné závislosti testovacích fixture z nainstalovaného HA."""

from __future__ import annotations

import json
import re
from importlib.util import find_spec
from pathlib import Path


def fixture_requirements(ha_root: Path) -> tuple[str, ...]:
    """Převzít frontend a Bluetooth z manifestů právě testované verze HA.

    Fixture pytestu inicializují Bluetooth i u integrací bez této funkce.
    Pokud manifest neudává jeden přesný pin, ukončíme výběr před instalací.
    Tím pip nemůže dosadit novější vydání s jiným rozhraním.
    """
    requirements = []
    for component, package in (
        ("frontend", "home-assistant-frontend"),
        ("bluetooth", "habluetooth"),
    ):
        manifest = ha_root / "components" / component / "manifest.json"
        declared = json.loads(manifest.read_text(encoding="utf-8"))["requirements"]
        exact_pin = rf"{re.escape(package)}==[0-9][A-Za-z0-9.+!_-]*"
        matches = [item for item in declared if re.fullmatch(exact_pin, item)]
        if len(matches) != 1:
            raise ValueError(f"{manifest}: expected one exact pin for {package}")
        requirements.append(matches[0])
    return tuple(requirements)


def main() -> None:
    """Vytisknout seznam ve formátu pip requirements až po ověření obou pinů."""
    homeassistant = find_spec("homeassistant")
    if homeassistant is None or homeassistant.origin is None:
        raise SystemExit("Install the tested Home Assistant version first")
    print(*fixture_requirements(Path(homeassistant.origin).parent), sep="\n")


if __name__ == "__main__":
    main()
