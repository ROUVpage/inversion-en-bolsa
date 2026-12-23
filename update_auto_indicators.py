from __future__ import annotations

import argparse
import json
import math
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
TARGET = ROOT / "auto_indicators.json"
TEMPLATE = ROOT / "auto_indicators.json"


def load_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise SystemExit(f"Archivo no encontrado: {path}") from error
    except json.JSONDecodeError as error:
        raise SystemExit(f"JSON inválido en {path}: {error}") from error
    if not isinstance(payload, dict):
        raise SystemExit(f"El contenido raíz de {path} debe ser un objeto JSON.")
    return payload


def required_keys(template: dict[str, Any]) -> set[str]:
    indicators = template.get("indicators")
    if not isinstance(indicators, dict):
        raise SystemExit("auto_indicators.json no contiene 'indicators' como objeto.")
    return set(indicators)


def is_valid_value(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, bool):
        return True
    if isinstance(value, (int, float)):
        return not isinstance(value, bool) and math.isfinite(float(value))
    return isinstance(value, str) and bool(value.strip())


def atomic_write(path: Path, payload: dict[str, Any]) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, path)


def update_once(source_path: Path) -> dict[str, Any]:
    template = load_json(TEMPLATE)
    source = load_json(source_path)
    source_indicators = source.get("indicators")
    if not isinstance(source_indicators, dict):
        raise SystemExit("La fuente debe contener 'indicators' como objeto.")

    keys = required_keys(template)
    missing = sorted(keys - set(source_indicators))
    if missing:
        raise SystemExit("Faltan indicadores autorizados: " + ", ".join(missing))

    invalid = sorted(key for key in keys if not is_valid_value(source_indicators[key]))
    if invalid:
        raise SystemExit("Indicadores sin valor válido: " + ", ".join(invalid))

    extra = sorted(set(source_indicators) - keys)
    if extra:
        raise SystemExit("Indicadores no reconocidos: " + ", ".join(extra))

    provenance = source.get("provenance")
    if not isinstance(provenance, dict):
        provenance = {}

    generated_at = datetime.now(timezone.utc).isoformat()
    payload = {
        "_comment": "Generado automáticamente por update_auto_indicators.py. No editar manualmente.",
        "generated_at": generated_at,
        "source_generated_at": source.get("generated_at"),
        "provenance": provenance,
        "indicators": {key: source_indicators[key] for key in template["indicators"]},
    }
    atomic_write(TARGET, payload)
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="Actualiza auto_indicators.json desde una fuente JSON autorizada.")
    parser.add_argument("--source", default="authorized_indicators.json", help="Fuente autorizada con indicadores y provenance.")
    parser.add_argument("--interval", type=float, default=30, help="Segundos entre actualizaciones; 0 ejecuta una vez.")
    args = parser.parse_args()

    source_path = (ROOT / args.source).resolve() if not Path(args.source).is_absolute() else Path(args.source)
    if args.interval <= 0:
        payload = update_once(source_path)
        print(f"Actualizado {TARGET} a las {payload['generated_at']}")
        return

    while True:
        try:
            payload = update_once(source_path)
            print(f"[{datetime.now().isoformat()}] Actualizado {TARGET}")
        except (SystemExit, OSError) as error:
            print(f"[{datetime.now().isoformat()}] NO ACTUALIZADO: {error}")
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
