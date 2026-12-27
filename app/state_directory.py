from __future__ import annotations

import os
import json
import logging
from pathlib import Path


STATE_FILE_TYPES = {
    "automatic_state.json": dict,
    "daily_state.json": dict,
    "auto_indicators.json": dict,
    "breaking_news.json": dict,
    "paper_execution.json": dict,
    "trades_log.json": list,
    "simulation_account.json": dict,
    ".finnhub_calendar_block.json": dict,
}
CRITICAL_STATE_FILES = frozenset({"automatic_state.json", "daily_state.json"})


def state_directory(root: Path) -> Path:
    configured = (
        os.getenv("APP_STATE_DIR", "").strip()
        or os.getenv("STATE_DIR", "").strip()
        or os.getenv("RAILWAY_VOLUME_MOUNT_PATH", "").strip()
    )
    if not configured:
        return root
    directory = Path(configured)
    if not directory.is_absolute() or not directory.is_dir():
        raise RuntimeError("La ruta de estado debe ser absoluta y apuntar a un directorio existente.")
    return directory


def read_state(path: Path, expected_type: type) -> object | None:
    def reject_constant(value: str) -> None:
        raise ValueError(f"Constante JSON no válida: {value}")

    try:
        payload = json.loads(path.read_text(encoding="utf-8"), parse_constant=reject_constant)
    except FileNotFoundError:
        return None
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as error:
        raise ValueError(f"{path.name} contiene JSON inválido.") from error
    if not isinstance(payload, expected_type):
        raise ValueError(f"{path.name} tiene una estructura JSON no válida.")
    return payload


def validate_state_directory(directory: Path) -> set[str]:
    missing = set()
    for name, expected_type in STATE_FILE_TYPES.items():
        if read_state(directory / name, expected_type) is None:
            missing.add(name)
            logging.getLogger(__name__).warning("Archivo de estado ausente: %s", name)
    return missing
