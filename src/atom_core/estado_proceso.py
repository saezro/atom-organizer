"""Estado vivo de los procesos largos (organizar, subir resultado, subir crudos).

El front pinta el progreso con eventos (`atom:progress`, `atom:resultado`, `atom:cloud`),
pero un evento perdido o una pestaña recién montada no sabe nada. Aquí se guarda una
FOTO del estado en el `user_data_dir` para que `proceso_actual` la devuelva siempre, y
para que, si la app muere a medias, al volver se vea «interrumpido» y no un proceso fantasma.

- Escritura atómica (`tmp` + `os.replace`), como mucho cada `INTERVALO_S` o al cambiar de
  fase / de estado.
- Al crear `EstadoProceso`, todo proceso que el fichero dé por «en_curso» está huérfano
  (el proceso que lo escribía ya no existe) y pasa a `interrumpido`.
- Un fichero ilegible no se pisa en silencio: se aparta como `.corrupto-<ts>` y se avisa.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)

NOMBRE_FICHERO = "estado_proceso.json"
INTERVALO_S = 2.0

ORGANIZAR = "organizar"
RESULTADO = "resultado"
CRUDOS = "crudos"
PROCESOS = (ORGANIZAR, RESULTADO, CRUDOS)

EN_CURSO = "en_curso"
TERMINADO = "terminado"
INCOMPLETA = "incompleta"
ERROR = "error"
CANCELADO = "cancelado"
INTERRUMPIDO = "interrumpido"

# Canal de evento (`atom:progress`...) -> proceso al que pertenece.
CANAL_PROCESO = {"atom:progress": ORGANIZAR, "atom:resultado": RESULTADO, "atom:cloud": CRUDOS}


def _ruta_defecto() -> Path:
    from atom_core.google_auth import user_data_dir
    return user_data_dir() / NOMBRE_FICHERO


def _num(v, defecto=0):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else defecto


def _nuevo(proceso: str, ahora: float) -> dict:
    return {"proceso": proceso, "estado": EN_CURSO, "fase": "", "hechos": 0, "total": 0,
            "por_pb": [], "fichero_actual": "", "eta": None, "mbps": None, "fallidas": 0,
            "mensaje": "", "motivo": "", "ok": None, "inicio": ahora, "ts": ahora}


class EstadoProceso:
    def __init__(self, ruta: Path | None = None, *, reloj=time.monotonic, ahora=time.time) -> None:
        self._ruta = Path(ruta) if ruta is not None else _ruta_defecto()
        self._reloj = reloj
        self._ahora = ahora
        self._lock = threading.Lock()
        self._procesos: dict[str, dict] = {}
        self._ultimo_guardado = -1e9
        self._sucio = False
        self.avisos: list[str] = []
        self._cargar_huerfanos()

    # -- persistencia -----------------------------------------------------
    def _cargar_huerfanos(self) -> None:
        try:
            crudo = self._ruta.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except OSError as exc:
            self.avisos.append(f"No se pudo leer el estado de procesos ({exc}).")
            logger.warning("estado_proceso: no se pudo leer %s: %s", self._ruta, exc)
            return
        try:
            datos = json.loads(crudo)
            procesos = datos["procesos"]
            if not isinstance(procesos, dict):
                raise ValueError("`procesos` no es un objeto")
        except (ValueError, KeyError, TypeError) as exc:
            apartado = self._ruta.with_name(f"{self._ruta.name}.corrupto-{int(self._ahora())}")
            try:
                os.replace(self._ruta, apartado)
                self.avisos.append(f"El estado de procesos estaba corrupto ({exc}); se guardó como {apartado.name}.")
            except OSError as exc2:
                self.avisos.append(f"El estado de procesos está corrupto y no se pudo apartar: {exc2}")
            logger.error("estado_proceso: fichero corrupto %s: %s", self._ruta, exc)
            return
        cambiado = False
        for nombre, p in procesos.items():
            if not isinstance(p, dict):
                continue
            if p.get("estado") == EN_CURSO:
                p["estado"] = INTERRUMPIDO
                p["mensaje"] = "La aplicación se cerró con este proceso en curso."
                cambiado = True
            self._procesos[nombre] = p
        if cambiado:
            self._sucio = True
            self._guardar(forzar=True)

    def _guardar(self, forzar: bool = False) -> None:
        """Escribe la foto si toca (`forzar` o pasaron `INTERVALO_S`). Llamar con `_lock`."""
        t = self._reloj()
        if not forzar and t - self._ultimo_guardado < INTERVALO_S:
            self._sucio = True
            return
        tmp = self._ruta.with_suffix(self._ruta.suffix + ".tmp")
        try:
            self._ruta.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(json.dumps({"ts": self._ahora(), "procesos": self._procesos},
                                   ensure_ascii=False, indent=2, default=str))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self._ruta)
            self._ultimo_guardado = t
            self._sucio = False
        except OSError as exc:
            self._sucio = True
            logger.warning("estado_proceso: no se pudo guardar %s: %s", self._ruta, exc)

    def volcar(self) -> None:
        """Escribe lo pendiente ya (p. ej. al cerrar)."""
        with self._lock:
            if self._sucio:
                self._guardar(forzar=True)

    # -- lectura ----------------------------------------------------------
    def snapshot(self) -> dict:
        with self._lock:
            return {"ts": self._ahora(),
                    "procesos": {k: json.loads(json.dumps(v, default=str)) for k, v in self._procesos.items()},
                    "avisos": list(self.avisos)}

    # -- eventos ----------------------------------------------------------
    def actualizar(self, canal: str, detalle: dict) -> None:
        """Traduce un evento del canal a la foto. Nunca lanza: es accesorio de la UI."""
        proceso = CANAL_PROCESO.get(canal)
        if proceso is None or not isinstance(detalle, dict):
            return
        try:
            with self._lock:
                antes = self._procesos.get(proceso)
                clave_antes = (antes or {}).get("estado"), (antes or {}).get("fase")
                p = self._aplicar(proceso, detalle)
                if p is None:
                    return
                p["ts"] = self._ahora()
                cambio = (p["estado"], p["fase"]) != clave_antes
                self._guardar(forzar=cambio)
        except Exception:  # noqa: BLE001 - nunca frena al proceso real
            logger.exception("estado_proceso: no se pudo registrar el evento de %s", canal)

    def _actual(self, proceso: str, nuevo: bool = False) -> dict:
        p = self._procesos.get(proceso)
        if nuevo or p is None or p.get("estado") != EN_CURSO:
            p = _nuevo(proceso, self._ahora())
            self._procesos[proceso] = p
        return p

    def _aplicar(self, proceso: str, d: dict) -> dict | None:
        kind = d.get("kind")
        if proceso == ORGANIZAR:
            return self._aplicar_organizar(kind, d)
        if proceso == RESULTADO:
            return self._aplicar_resultado(kind, d)
        return self._aplicar_crudos(kind, d)

    def _aplicar_organizar(self, kind, d) -> dict | None:
        data = d.get("data")
        if kind == "plan":
            p = self._actual(ORGANIZAR, nuevo=True)
            p["fase"] = "plan"
            if d.get("job_id"):
                p["job_id"] = d["job_id"]
            return p
        if kind == "phase" and isinstance(data, dict):
            p = self._actual(ORGANIZAR)
            p["fase"] = str(data.get("name") or p["fase"])
            p["fase_indice"], p["fase_total"] = data.get("index"), data.get("total")
            return p
        if kind == "stats" and isinstance(data, dict):
            p = self._actual(ORGANIZAR)
            if data.get("phase_name"):
                p["fase"] = str(data["phase_name"])
            if "done" in data or "total" in data:
                p["hechos"], p["total"] = int(_num(data.get("done"))), int(_num(data.get("total")))
            if isinstance(data.get("por_pb"), list):
                p["por_pb"] = data["por_pb"]
            return p
        if kind == "done":
            p = self._procesos.get(ORGANIZAR) or self._actual(ORGANIZAR)
            dd = data if isinstance(data, dict) else {}
            status = dd.get("status")
            if dd.get("cancelled") or status == "cancelled":
                p["estado"] = CANCELADO
            elif status == "error" or (dd.get("error") and not status):
                p["estado"] = ERROR
                p["mensaje"] = str(dd.get("error") or dd.get("mensaje") or "")
            else:
                p["estado"] = TERMINADO
            return p
        if kind == "error":
            p = self._procesos.get(ORGANIZAR) or self._actual(ORGANIZAR)
            p["estado"], p["mensaje"] = ERROR, str(d.get("text") or "")
            return p
        return None

    def _aplicar_resultado(self, kind, d) -> dict | None:
        if kind == "start":
            p = self._actual(RESULTADO, nuevo=True)
            p["fase"] = "iniciando"
            return p
        if kind == "estado":
            p = self._actual(RESULTADO)
            u, r = d.get("urgentes") or {}, d.get("resto") or {}
            normal = d.get("modo") == "normal"
            p["fase"] = str(d.get("etapa") or d.get("fase") or p["fase"])
            p["hechos"] = int(_num(u.get("hechos")) + (_num(r.get("hechos")) if normal else 0))
            p["total"] = int(_num(u.get("total")) + (_num(r.get("total")) if normal else 0))
            p["por_pb"] = d.get("por_pb") if isinstance(d.get("por_pb"), list) else p["por_pb"]
            p["fichero_actual"] = str(d.get("fichero_actual") or "")
            p["eta"], p["mbps"] = d.get("eta"), d.get("mbps")
            p["fallidas"] = int(_num(d.get("fallidas")))
            p["bytes_done"], p["bytes_total"] = d.get("bytes_done"), d.get("bytes_total")
            if d.get("prefix"):
                p["prefix"] = d["prefix"]
            return p
        if kind == "done":
            if d.get("continua"):
                return self._procesos.get(RESULTADO)
            p = self._procesos.get(RESULTADO) or self._actual(RESULTADO)
            p["ok"] = bool(d.get("ok"))
            if isinstance(d.get("por_pb"), list) and d["por_pb"]:
                p["por_pb"] = d["por_pb"]  # estado FINAL verificado contra el bucket
            if d.get("cancelled"):
                p["estado"] = CANCELADO
            elif d.get("ok"):
                p["estado"] = TERMINADO
            else:
                p["estado"], p["motivo"] = INCOMPLETA, str(d.get("motivo") or "")
            return p
        if kind == "error":
            p = self._procesos.get(RESULTADO) or self._actual(RESULTADO)
            texto = str(d.get("text") or "")
            if p.get("estado") == INCOMPLETA:
                # Un error posterior a un `done` incompleto NO borra el «incompleto»: el motivo
                # sigue siendo lo que falta; el error se añade al mensaje.
                p["mensaje"] = f"{p.get('mensaje')} | {texto}" if p.get("mensaje") else texto
            else:
                p["estado"], p["mensaje"] = ERROR, texto
            return p
        return None

    def _aplicar_crudos(self, kind, d) -> dict | None:
        if d.get("scope"):  # subida de estadillo: no es la subida de crudos
            return None
        if kind == "start":
            p = self._actual(CRUDOS, nuevo=True)
            p["total"] = int(_num(d.get("files")))
            p["fase"] = "subiendo"
            if d.get("prefix"):
                p["prefix"] = d["prefix"]
            return p
        if kind == "stats":
            p = self._actual(CRUDOS)
            p["hechos"], p["total"] = int(_num(d.get("files_done"))), int(_num(d.get("files_total"), p["total"]))
            p["fichero_actual"] = str(d.get("fichero_actual") or "")
            p["eta"], p["mbps"] = d.get("eta"), d.get("mbps")
            p["fallidas"] = int(_num(d.get("fallidas")))
            p["bytes_done"], p["bytes_total"] = d.get("bytes_done"), d.get("bytes_total")
            return p
        if kind == "done":
            p = self._procesos.get(CRUDOS) or self._actual(CRUDOS)
            if d.get("cancelled"):
                p["estado"] = CANCELADO
            elif d.get("ok"):
                p["estado"] = TERMINADO
            else:
                p["estado"] = INCOMPLETA
                p["motivo"] = f"{int(_num(d.get('failed_total')))} objetos fallaron."
            p["ok"] = bool(d.get("ok"))
            return p
        if kind == "error":
            p = self._procesos.get(CRUDOS) or self._actual(CRUDOS)
            p["estado"], p["mensaje"] = ERROR, str(d.get("text") or "")
            return p
        return None
