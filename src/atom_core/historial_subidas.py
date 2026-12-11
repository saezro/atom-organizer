"""Historial append-only de subidas terminadas (`historial_subidas.jsonl`).

Una línea JSON por run terminado (no se pisa la anterior, a diferencia de `estado_proceso.json`):
fecha (Europe/Madrid), tipo, inspección/prefijo, destino, estado por PB con contadores y
estado global. Vive junto al resto de datos del usuario (`%APPDATA%\\ATOM-Organizer` en Windows).
Rotación simple: se conservan las últimas `MAX_LINEAS`. Un fallo al escribir NO se silencia:
`registrar` lanza `OSError` y quien la llama lo avisa a la UI.
"""
from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

NOMBRE_FICHERO = "historial_subidas.jsonl"
MAX_LINEAS = 500
_MADRID = ZoneInfo("Europe/Madrid")
_lock = threading.Lock()


def _ruta_defecto() -> Path:
    from atom_core.google_auth import user_data_dir
    return user_data_dir() / NOMBRE_FICHERO


def ahora_madrid(ahora: datetime | None = None) -> str:
    return (ahora or datetime.now(_MADRID)).astimezone(_MADRID).isoformat(timespec="seconds")


def entrada_de_resumen(resumen, *, tipo: str, inspeccion_id, destino, ahora: datetime | None = None,
                       error: str = "") -> dict:
    """Línea del historial a partir de un `ResumenResultado` (o solo `error` si no hubo resumen)."""
    if resumen is None:
        return {"fecha": ahora_madrid(ahora), "tipo": tipo, "inspeccion_id": inspeccion_id,
                "prefijo": "", "destino": str(destino), "estado": "error", "motivo": error,
                "por_pb": []}
    por_pb = [{"pb": g.get("pb"), "estado": g.get("estado"),
               "ficheros_hechos": g.get("ficheros_hechos", 0), "ficheros_total": g.get("ficheros_total", 0),
               "fallidas": g.get("fallidas", 0), "pendientes": g.get("pendientes", 0),
               "distintos": g.get("distintos", 0), "sin_intentar": g.get("sin_intentar", 0), "motivo_par": g.get("motivo_par", ""),
               "bytes_done": g.get("bytes_done", 0),
               "bytes_total": g.get("bytes_total", 0)} for g in resumen.por_pb]
    return {"fecha": ahora_madrid(ahora), "tipo": tipo, "inspeccion_id": inspeccion_id,
            "prefijo": resumen.prefijo, "destino": str(destino), "estado": resumen.estado,
            "motivo": "" if resumen.ok else resumen.motivo_incompleto(),
            "verificado": bool(resumen.verificado and not resumen.truncado), "por_pb": por_pb}


def registrar(entrada: dict, ruta: Path | None = None, *, max_lineas: int = MAX_LINEAS) -> None:
    """Añade una línea y recorta a las últimas `max_lineas`. Lanza `OSError` si no puede."""
    ruta = Path(ruta) if ruta is not None else _ruta_defecto()
    linea = json.dumps(entrada, ensure_ascii=False, default=str)
    with _lock:
        ruta.parent.mkdir(parents=True, exist_ok=True)
        with open(ruta, "a", encoding="utf-8") as f:
            f.write(linea + "\n")
            f.flush()
            os.fsync(f.fileno())
        lineas = ruta.read_text(encoding="utf-8").splitlines()
        if len(lineas) > max_lineas:
            tmp = ruta.with_suffix(ruta.suffix + ".tmp")
            tmp.write_text("\n".join(lineas[-max_lineas:]) + "\n", encoding="utf-8")
            os.replace(tmp, ruta)


def leer(limite: int = 20, ruta: Path | None = None) -> tuple[list[dict], list[str]]:
    """`(runs más recientes primero, avisos)`. Líneas ilegibles se saltan CON aviso; falta de fichero = vacío."""
    ruta = Path(ruta) if ruta is not None else _ruta_defecto()
    try:
        lineas = ruta.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return [], []
    except OSError as exc:
        return [], [f"No se pudo leer el historial de subidas: {exc}"]
    out: list[dict] = []
    malas = 0
    for ln in lineas:
        if not ln.strip():
            continue
        try:
            out.append(json.loads(ln))
        except json.JSONDecodeError:
            malas += 1
    avisos = [f"{malas} línea(s) ilegibles en el historial de subidas."] if malas else []
    return list(reversed(out[-limite:])), avisos
