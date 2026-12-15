"""Apply del organizado: escribe las imágenes desde el manifiesto.

Recorre el manifiesto (Tarea 1) y materializa lo que el índice (Tarea 3) ya
decidió sobre cada fila: nombre, ángulo de giro, recorte y rutas de salida.
Este módulo NO decide nada — si lo hiciera, apply e índice podrían discrepar
sobre qué le toca a una imagen.

Hoy una RGB pasa por ~3 ciclos decode+encode (compresión, recorte, rotación)
más una copia y un move. Aquí se abre UNA sola vez y se escribe directo a su
carpeta final: `_escribir_salidas_de_fila` reutiliza
`pipeline._procesar_y_guardar_imagen` (Tarea 4, correcciones §3) para el
original y su `_CROP`, sobre el MISMO objeto `Image` abierto.

Preparado para que la Tarea 5 (térmicas) añada `aplicar_termicas` a este
mismo fichero sin refactor: `_AforoDinamico` es el mismo mecanismo de
aforo adaptativo que usará el `ThreadPoolExecutor` de las térmicas.
"""
from __future__ import annotations

import atexit
import io
import csv
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import deque
from concurrent.futures import CancelledError, ProcessPoolExecutor, ThreadPoolExecutor, wait as _esperar_futuros
from concurrent.futures.process import BrokenProcessPool
from typing import Any, Mapping

import external_tools
import dji_worker_pool
import pipeline
import utils
from atom_core import almacen as almacen_mod
from atom_core import cancelacion
from atom_core import indice as indice_mod
from atom_core import lectura_segura
from atom_core import perfil_rgb
from atom_core import rgb_gpu
from atom_core import rust_bridge

#: MB que se le presupone a un item de RGB para el reporte al controlador
#: adaptativo. Si no se puede leer el tamaño real del origen (p. ej. se
#: borró entre el índice y el apply), no se revienta el run por eso.
_MB_POR_DEFECTO_SI_FALLA_STAT = 0.0

#: Prefijo del canal `progress_callback` (texto) que `atom_core.organize`
#: intercepta y convierte en `emit("stats", {...})` — ver
#: `organize.STATS_APPLY_PREFIX`. Ni `aplicar_rgb` ni `aplicar_termicas`
#: tienen acceso al `emit` real de `organize.run_task` (solo reciben las tres
#: señales de siempre: log/percent/summary), así que la métrica viaja como
#: una línea de texto reconocible por el mismo canal que ya usa `_PHASE_PREFIX`
#: para las fases — no se inventa un cuarto canal.
STATS_APPLY_PREFIX = "---> STATS_APPLY: "

#: Marcador estructurado de errores de FASE (JSON), emitido por el canal de log
#: al cerrar `aplicar_rgb`/`aplicar_termicas`. La fuente es el manifiesto
#: (estado 'fallido'), no un texto: `organize.run_task` lo usa como fuente
#: principal del estado rojo de la fase. Campos: fase, n_fallos, n_total,
#: n_hechas, rutas (hasta `MAX_RUTAS_MARCADOR`), rutas_truncadas, csv.
STATS_ERRORES_PREFIX = "---> STATS_ERRORES: "
# Marcador (canal de log) con las TIFF que no quedaron verticales: JSON {"rutas": [...]}.
# `organize.run_task` lo intercepta y lo lleva al `done` como `tiff_no_verticales`.
STATS_TIFF_NO_VERT_PREFIX = "---> STATS_TIFF_NO_VERTICALES: "
MAX_RUTAS_MARCADOR = 200
NOMBRE_CARPETA_LOGS_APPLY = "LOGS"

#: Cada cuántas filas completadas se re-emite la métrica de velocidad. Mismo
#: criterio que `progress_stats.IMAGE_EMIT_EVERY`: un `emit` por imagen
#: inundaría el puente Python->JS; re-emitir cada 10 (y siempre en la última)
#: es gratis y sigue siendo "en vivo" a efectos de UI.
_EMITIR_STATS_CADA = 10


class _EmisorProgreso:
    """Emisor de la barra de progreso que solo habla cuando el porcentaje
    ENTERO cambia.

    `progress_bar.emit` cruza el puente Qt (señal entre hilos) y en la UI
    repinta; emitirlo una vez por imagen son miles de señales para 100
    valores distintos. Las stats de texto ya se throttlean con
    `_EMITIR_STATS_CADA`; esto es lo mismo para la barra."""

    def __init__(self, progress_bar) -> None:
        self._progress_bar = progress_bar
        self._lock = threading.Lock()
        self._ultimo = -1

    def emit(self, porcentaje: int) -> None:
        with self._lock:
            if porcentaje == self._ultimo:
                return
            self._ultimo = porcentaje
        self._progress_bar.emit(porcentaje)

#: Nº de completadas que entran en la media móvil de velocidad. Una media
#: GLOBAL desde el arranque de la fase miente en cuanto el ritmo cambia
#: (arranque en frío, mezcla de imágenes grandes/pequeñas); una ventana corta
#: de las últimas N sigue al ritmo real sin ser tan nerviosa como "la última
#: comparada con la penúltima".
_VENTANA_VELOCIDAD = 20


def _ahora_velocidad() -> float:
    """Reloj del medidor de img/s, aparte para que un test lo falsee sin contar las
    llamadas a `time.monotonic` de la lectura con plazo (`_ejecutar_con_limite`)."""
    return time.monotonic()


class _MedidorVelocidad:
    """Imágenes/segundo sobre una VENTANA MÓVIL de las últimas completadas.

    Sin al menos 2 muestras que abarquen algo de tiempo (> 0s) no hay
    velocidad fiable, y por tanto tampoco ETA: se devuelve `None` antes que
    un ETA absurdo (p. ej. infinito o negativo) — decisión explícita del
    contrato de eventos (ver LEDGER-metricas-progreso.md)."""

    def __init__(self, ventana: int = _VENTANA_VELOCIDAD) -> None:
        self._marcas: deque[float] = deque(maxlen=ventana)

    def registrar(self, ahora: float | None = None) -> None:
        self._marcas.append(ahora if ahora is not None else _ahora_velocidad())

    def img_por_segundo(self) -> float | None:
        if len(self._marcas) < 2:
            return None
        transcurrido = self._marcas[-1] - self._marcas[0]
        if transcurrido <= 0:
            return None
        return (len(self._marcas) - 1) / transcurrido

    def eta_segundos(self, pendientes: int) -> int | None:
        velocidad = self.img_por_segundo()
        if not velocidad or pendientes <= 0:
            return None
        return round(pendientes / velocidad)


class _ContadorRotacion:
    """Cuenta ACUMULADA del run de cuántas imágenes se giraron 270°, 90° o
    ninguna, para la línea "Rotación: N giradas 270° · M sin girar" de la UI
    (`ProgressModal.jsx`, `rotLine`). El motor viejo la sacaba con un regex
    sobre su propio texto de log (`progress_stats.py`); el motor
    plan-apply gira inline por fila (`_transpose_para_angulo`) y no deja ese
    rastro de texto, así que aquí es donde hay que llevar la cuenta.

    A propósito NO se reinicia entre fases: `aplicar_rgb` y `aplicar_termicas`
    reciben la MISMA instancia (`phases.py`) para que el total sobreviva al
    cambio de fase — la línea de rotación se pinta durante y después de todo
    el proceso, no solo de la fase RGB. Un `threading.Lock` propio porque se
    incrementa desde los mismos callbacks concurrentes que ya tocan
    `resultado`/`completadas` en ambas funciones (varios workers a la vez)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rot270 = 0
        self._rot90 = 0
        self._rot_none = 0

    def registrar(self, angulo: int) -> None:
        with self._lock:
            if angulo == 270:
                self._rot270 += 1
            elif angulo == 90:
                self._rot90 += 1
            else:
                self._rot_none += 1

    def valores(self) -> dict:
        with self._lock:
            return {
                "rot270": self._rot270,
                "rot90": self._rot90,
                "rot_none": self._rot_none,
            }


def _emitir_stats_apply(progress_callback, fase: str, done: int, total: int,
                        rgb: int, termica: int, medidor: "_MedidorVelocidad",
                        contador_rotacion: "_ContadorRotacion", fallidas: int = 0) -> None:
    """Empaqueta y emite la métrica de velocidad de una fase del apply.
    Formato ver `STATS_APPLY_PREFIX`. `fallidas` = contador aparte de filas
    fallidas (ya incluidas en `done`); no entra en img/s ni en la ETA."""
    velocidad = medidor.img_por_segundo()
    payload = {
        "fase": fase,
        "done": done,
        "total": total,
        "rgb": rgb,
        "termica": termica,
        "fallidas": fallidas,
        "img_por_segundo": round(velocidad, 2) if velocidad is not None else None,
        "eta_segundos": medidor.eta_segundos(total - done),
    }
    payload.update(contador_rotacion.valores())
    progress_callback.emit(STATS_APPLY_PREFIX + json.dumps(payload))


def _tamano_mb(ruta: str) -> float:
    try:
        return os.path.getsize(ruta) / (1024 * 1024)
    except OSError:
        return _MB_POR_DEFECTO_SI_FALLA_STAT


def _mb_de_fila(fila: Mapping[str, Any]) -> float:
    """MB del origen para el controlador. Usa `bytes_origen` del índice/manifiesto
    (ya conocido, y verificado contra el tamaño real en la lectura) y solo hace
    `stat` por ruta si la fila no lo trae: en DriveFS cada `stat` es otra ida al montaje."""
    try:
        conocido = int(fila["bytes_origen"] or 0)
    except (KeyError, TypeError, ValueError):
        conocido = 0
    return conocido / (1024 * 1024) if conocido > 0 else _tamano_mb(fila["ruta_origen"])


def _es_gcs(ruta) -> bool:
    return almacen_mod.es_uri_gcs(str(ruta))


def _tamano_ruta(ruta: str) -> int:
    """Tamaño en bytes de una salida/origen, local o `gs://` (por metadatos del
    blob, sin descargar)."""
    if _es_gcs(ruta):
        return almacen_mod.tamano_de(ruta)
    return os.path.getsize(ruta)


def _parcial_para(destino: str) -> str:
    """Temporal del `destino`. Local: `ruta_parcial` junto al destino (como
    siempre, mismo volumen para el `os.replace`). `gs://`: un temporal LOCAL con
    la misma extensión (PIL decide el formato por ella); lo que llega al bucket
    se publica entero desde ahí, así que en el bucket nunca hay un `.parcial`."""
    if not _es_gcs(destino):
        return ruta_parcial(destino)
    return ruta_parcial(os.path.join(tempfile.gettempdir(), os.path.basename(destino)))


def _publicar_parcial(parcial: str, destino: str) -> None:
    """Deja el `parcial` ya verificado en `destino`. Local: `os.replace`
    (atómico, igual que antes). `gs://`: subida del objeto (se finaliza entero o
    no existe; `AlmacenGCS.publicar` comprueba tamaño/md5 y borra una subida
    corrupta) y se borra el temporal local."""
    if not _es_gcs(destino):
        os.replace(parcial, destino)
        return
    try:
        almacen_mod.publicar_en(parcial, destino)
    finally:
        if os.path.exists(parcial):
            os.remove(parcial)


def _transpose_para_angulo(angulo: int, pipeline_mod) -> "int | None":
    """Mapea el ángulo de giro (0/90/270, criterio horario) a la constante de
    PIL con la que hay que llamar a `transpose`. PIL gira en sentido
    ANTIhorario: un giro de 90 se corrige con `ROTATE_270` y al revés — es
    el MISMO mapeo que ya usa `pipeline.py` para RGB (`pipeline.py:2075-2091`)
    y para térmicas (`pipeline.py:3214-3216`); si divergiera aquí, la imagen
    saldría del revés.
    """
    if angulo == 90:
        return pipeline_mod.Image.ROTATE_270
    if angulo == 270:
        return pipeline_mod.Image.ROTATE_90
    return None


#: Calidad JPEG del `_CROP` cuando la fila NO se gira. La del Organizer
#: original (`RGBCropping`): distinta de `compress_level` (que es la del
#: original sin recortar) y distinta de `_ROTATION_JPEG_QUALITY` (que es la
#: que pisa a AMBAS salidas — original y `_CROP` — cuando la fila sí se gira).
_CROP_JPEG_QUALITY = 75


def _caja_recorte_termico(ancho: int, alto: int, pct: float) -> tuple[int, int, int, int]:
    """Caja de recorte centrado del `_CROP` de RGB, en proporción 5:4 — la
    de la térmica — igual que hacía el Organizer original (`RGBCropping`),
    en vez del recorte simétrico (misma proporción que la RGB) que llegó a
    tener el motor plan-apply antes de esta corrección.

    `pct` es la fracción (0-1, NO porcentaje) que decide el ancho de la
    caja: `cw = ancho * pct`. El alto NO es `alto * pct` — sale de imponer
    la proporción 5:4 sobre ese mismo ancho (`ch = cw / 1.25`), que es la
    proporción real de la térmica DJI (640x512 = 5:4). Ambas dimensiones se
    fuerzan a PAR (si salen impares, +1) antes de centrar: un recorte de
    ancho/alto impar deja el centrado ligeramente asimétrico en el spinbox
    del Organizer original, y esta función replica ese comportamiento
    exacto, no lo que "debería" ser matemáticamente.

    Caso de referencia (Correcciones §4, replicar el Organizer original):
    8000x6000, pct=0.70 -> (1200, 760, 6800, 5240) — caja de 5600x4480.
    """
    cw = int(round(ancho * pct, 6))
    if cw % 2:
        cw += 1
    ch = int(round(cw / 1.25, 6))
    if ch % 2:
        ch += 1
    left = (ancho - cw) // 2
    top = (alto - ch) // 2
    return (left, top, left + cw, top + ch)


SUFIJO_PARCIAL = ".parcial"
_RE_PARCIAL_UNICO = re.compile(r"\.parcial\.\d+-[0-9a-f]{8}$")

_NS_XMP_APP1 = b"http://ns.adobe.com/xap/1.0/\x00"
# Longitud de segmento = 2 bytes (campo longitud) + payload, máx. 65535.
_MAX_XMP_APP1 = 65535 - 2 - len(_NS_XMP_APP1)


class XmpDemasiadoGrandeError(ValueError):
    """El bloque XMP no cabe en un segmento APP1 (~64 KB). Error visible, nunca
    se descarta el XMP en silencio."""


def validar_bloque_xmp(bloque_xmp: bytes) -> bytes:
    if len(bloque_xmp) > _MAX_XMP_APP1:
        raise XmpDemasiadoGrandeError(
            f"El bloque XMP ({len(bloque_xmp)} B) supera el máximo de un segmento "
            f"APP1 ({_MAX_XMP_APP1} B)")
    return bloque_xmp


def verificar_parcial(parcial: str) -> None:
    """Decodifica el `.parcial` entero y exige tamaño > 0 antes del `os.replace`.
    Lanza si está vacío o no decodifica."""
    from PIL import Image
    if os.path.getsize(parcial) <= 0:
        raise OSError(f"El temporal {parcial} está vacío")
    with Image.open(parcial) as im:
        im.load()


_MIN_JPEG_BYTES = 100


def verificar_salida_rust(ruta: str, ancho: int, alto: int, modo: str = "RGB") -> None:
    """Verificación barata (sin decode) de una salida de Rust, leída de disco:
    tamaño > 0 y razonable, SOI `FFD8`, EOI `FFD9` y cabecera con las dimensiones
    y el modo esperados. Lanza `OSError` si algo no cuadra (mismo flujo de fallo
    que `verificar_parcial`)."""
    from PIL import Image
    tam = os.path.getsize(ruta)
    if tam <= 0:
        raise OSError(f"El temporal {ruta} está vacío")
    if tam < _MIN_JPEG_BYTES or tam > ancho * alto * 3 + (1 << 20):
        raise OSError(f"El temporal {ruta} tiene un tamaño irrazonable ({tam} B para {ancho}x{alto})")
    with open(ruta, "rb") as fh:
        cabeza = fh.read(2)
        fh.seek(-2, os.SEEK_END)
        cola = fh.read(2)
    if cabeza != b"\xff\xd8":
        raise OSError(f"El temporal {ruta} no empieza por SOI (FFD8)")
    if cola != b"\xff\xd9":
        raise OSError(f"El temporal {ruta} no termina en EOI (FFD9): truncado")
    with Image.open(ruta) as im:  # solo cabecera, sin `load()`
        if im.size != (ancho, alto) or im.mode != modo:
            raise OSError(
                f"El temporal {ruta} mide {im.size} modo {im.mode}; se esperaba "
                f"{(ancho, alto)} modo {modo}")


def insertar_xmp_app1(parcial: str, destino_tmp: str, bloque_xmp: bytes) -> None:
    """Escribe en `destino_tmp` (una sola apertura `wb`) el JPEG de `parcial` con
    el XMP como segmento APP1 justo tras SOI/APP0/APP1-Exif iniciales. Nunca
    reabre un fichero en `ab`."""
    validar_bloque_xmp(bloque_xmp)
    with open(parcial, "rb") as fh:
        datos = fh.read()
    if datos[:2] != b"\xff\xd8":
        raise ValueError("El temporal no es un JPEG (falta SOI)")
    pos = 2
    while pos + 4 <= len(datos) and datos[pos] == 0xFF and datos[pos + 1] in (0xE0, 0xE1):
        pos += 2 + int.from_bytes(datos[pos + 2:pos + 4], "big")
    carga = _NS_XMP_APP1 + bloque_xmp
    segmento = b"\xff\xe1" + (len(carga) + 2).to_bytes(2, "big") + carga
    with open(destino_tmp, "wb") as fh:
        fh.write(datos[:pos] + segmento + datos[pos:])


def ruta_parcial(destino: str) -> str:
    """Nombre del temporal atómico de `destino`: `<raíz>.parcial.<pid>-<uuid><ext>`.
    Único por intento (pid + uuid corto): en el montaje de Drive un `.parcial`
    reutilizado entre intentos acababa corrupto. `es_nombre_parcial` sigue
    reconociéndolo (la raíz acaba en `.parcial.<sufijo>`)."""
    raiz, extension = os.path.splitext(destino)
    return f"{raiz}{SUFIJO_PARCIAL}.{os.getpid()}-{uuid.uuid4().hex[:8]}{extension}"


def es_nombre_parcial(nombre: str) -> bool:
    """True si `nombre` es el resultado de `ruta_parcial` (`X.parcial.JPG`)."""
    raiz, _ext = os.path.splitext(nombre)
    if raiz.endswith(SUFIJO_PARCIAL) and len(raiz) > len(SUFIJO_PARCIAL):
        return True
    # Formato único por intento: `X.parcial.<pid>-<uuid8>`.
    return _RE_PARCIAL_UNICO.search(raiz) is not None


def limpiar_parciales_huerfanos(carpeta: str, excluir: tuple = (), log=None) -> int:
    """Borra los `*.parcial.*` que un kill duro dejó en `carpeta` (recursivo).
    Solo ficheros regulares (sin seguir symlinks), nunca carpetas ni nada
    fuera de `carpeta`; salta las subcarpetas de primer nivel en `excluir`.
    Un fallo al borrar se avisa y se sigue. Devuelve el nº borrado."""
    import logging
    log = log or logging.getLogger(__name__)
    borrados = 0
    if not carpeta or not os.path.isdir(carpeta):
        return 0
    for raiz, dirs, ficheros in os.walk(carpeta, followlinks=False):
        if os.path.abspath(raiz) == os.path.abspath(carpeta):
            dirs[:] = [d for d in dirs if d not in excluir]
        for nombre in ficheros:
            if not es_nombre_parcial(nombre):
                continue
            ruta = os.path.join(raiz, nombre)
            try:
                if os.path.islink(ruta) or not os.path.isfile(ruta):
                    continue
                os.remove(ruta)
                borrados += 1
            except OSError as exc:
                log.warning("No se pudo borrar el parcial huérfano %s: %s", ruta, exc)
    return borrados


def _guardar_atomico(img, destino: str, transpose, crop_box, calidad: int,
                      pipeline_mod, etapa_encode: str = "encode_original",
                      bloque_xmp: bytes | None = None) -> None:
    """Guarda `img` (con el crop/giro que le toque) en `destino` escribiendo
    primero a `<destino>.parcial` y renombrando con `os.replace`. Un fallo a
    mitad de un `save()` (disco lleno, JPEG corrupto al escribir, lo que
    sea) no puede dejar un fichero truncado en la carpeta de entrega: o el
    `.parcial` desaparece, o `destino` queda completo. Nunca un intermedio.

    `etapa_encode` distingue en `perfil_rgb` si este guardado es el
    original o el `_CROP` (`"encode_original"` / `"encode_crop"`); el
    `os.replace` final se mide aparte, en la etapa genérica `"escritura"`
    (instrumentación OPT-IN, no-op si `perfil_rgb.ACTIVO` es `False`).
    """
    carpeta = os.path.dirname(destino)
    if carpeta and not _es_gcs(destino):
        os.makedirs(carpeta, exist_ok=True)
    # `.parcial` va ANTES de la extensión real (`DJI_0001.parcial.JPG`), no
    # después (`DJI_0001.JPG.parcial`): PIL decide el formato de guardado
    # por la extensión del nombre de fichero (`ImageProcessConfig` no tiene
    # parámetro `format`, y no se toca `pipeline.py` para añadirlo — ver
    # reutilización obligatoria) y `<algo>.parcial` sin extensión reconocida
    # revienta con `ValueError: unknown file extension: .parcial`.
    parcial = _parcial_para(destino)
    cfg_escritura = pipeline_mod.ImageProcessConfig(
        output_path=parcial,
        quality=calidad,
        crop_box=crop_box,
        rotate_degrees=transpose,
    )
    parcial_xmp = None
    try:
        if bloque_xmp:
            validar_bloque_xmp(bloque_xmp)
        with perfil_rgb.medir(etapa_encode):
            pipeline_mod._procesar_y_guardar_imagen(img, cfg_escritura)
        if bloque_xmp:
            # `PIL.Image.save` no re-adjunta el XMP de DJI (gimbal, altitud
            # relativa): sin esto el location.csv sale con esas columnas a 0.
            # Se inserta como APP1 en cabecera con UNA escritura `wb` a otro
            # temporal: reabrir en `ab` corrompía el JPG en el montaje de Drive.
            parcial_xmp = _parcial_para(destino)
            insertar_xmp_app1(parcial, parcial_xmp, bloque_xmp)
            os.remove(parcial)
            parcial, parcial_xmp = parcial_xmp, None
        verificar_parcial(parcial)
    except Exception:
        for ruta in (parcial, parcial_xmp):
            if ruta and os.path.exists(ruta):
                os.remove(ruta)
        raise
    try:
        with perfil_rgb.medir("escritura"):
            _publicar_parcial(parcial, destino)
    except Exception:
        if os.path.exists(parcial):
            os.remove(parcial)
        raise


def _bloque_xmp_de_bytes(datos: bytes) -> bytes | None:
    """Mismo criterio que `exif.extraer_bloque_xmp_crudo` pero sobre bytes ya
    verificados (sin releer el origen). `None` si no hay bloque o está incompleto."""
    texto = datos.decode("latin-1")
    inicio = texto.find("<x:xmpmeta")
    if inicio == -1:
        return None
    fin = texto.find("</x:xmpmeta", inicio)
    if fin == -1:
        return None
    return texto[inicio:fin + 12].encode("latin-1")


#: Plazo por intento de la lectura del origen RGB (s). Configurable con
#: `ORGANIZER_TIMEOUT_LECTURA_RGB_S`. Caso 2026-11-25 (DriveFS `G:\`): 7 workers
#: bloqueados 545-577 s en el `read` y fallo conjunto con os error 1450.
TIMEOUT_LECTURA_RGB_S = 60.0
#: Esperas entre intentos (s): 3 intentos usan las 2 primeras; la tercera queda
#: por si se sube `INTENTOS_LECTURA_RGB`.
BACKOFF_LECTURA_RGB_S = (2.0, 5.0, 10.0)
INTENTOS_LECTURA_RGB = 3
_WINERROR_NO_SYSTEM_RESOURCES = 1450


class LecturaRgbTimeout(OSError):
    """La lectura del origen RGB no respondió dentro del plazo."""


def _plazo_lectura_rgb() -> float:
    bruto = os.environ.get("ORGANIZER_TIMEOUT_LECTURA_RGB_S")
    if bruto:
        try:
            valor = float(bruto)
        except ValueError:
            valor = 0.0
        if valor > 0:
            return valor
        logging.getLogger(__name__).warning(
            "ORGANIZER_TIMEOUT_LECTURA_RGB_S=%r no es válido; se usa %s s",
            bruto, TIMEOUT_LECTURA_RGB_S)
    return TIMEOUT_LECTURA_RGB_S


def _es_error_transitorio_lectura(exc: BaseException) -> bool:
    """Timeout propio o `ERROR_NO_SYSTEM_RESOURCES` (1450) del SO, venga como
    `winerror`, como `[Errno 22]` + 1450 o solo en el texto (`os error 1450`)."""
    if isinstance(exc, LecturaRgbTimeout):
        return True
    if not isinstance(exc, OSError):
        return False
    if getattr(exc, "winerror", None) == _WINERROR_NO_SYSTEM_RESOURCES:
        return True
    texto = str(exc)
    return "os error 1450" in texto or (exc.errno == 22 and "1450" in texto)


def _dormir_reintento(segundos: float) -> None:
    time.sleep(segundos)


def _leer_con_plazo(ruta: str, bytes_origen: int) -> bytes:
    """Una lectura bajo plazo: va en un hilo daemon vigilado por
    `indice._ejecutar_con_limite` (mismo mecanismo que índice/validación). Un
    `open/read` colgado no se puede cancelar: el hilo se abandona."""
    plazo = _plazo_lectura_rgb()
    resultado = indice_mod._ejecutar_con_limite(
        [ruta], lambda r: lectura_segura.leer_completo(r, bytes_origen=bytes_origen),
        1, plazo, None, plazo)[0]
    if resultado is indice_mod._VENCIDO:
        raise LecturaRgbTimeout(f"timeout lectura RGB: sin respuesta tras {plazo:g} s ({ruta})")
    return resultado


def _leer_rgb_con_reintento(ruta: str, bytes_origen: int) -> bytes:
    """Lectura RGB con plazo y hasta `INTENTOS_LECTURA_RGB` intentos en errores
    transitorios (timeout, os error 1450), con backoff y WARNING en cada
    reintento. Agotados los intentos (o error no transitorio) se relanza el error
    REAL: la fila queda `fallido` con su motivo."""
    log = logging.getLogger(__name__)
    for intento in range(1, INTENTOS_LECTURA_RGB + 1):
        try:
            return _leer_con_plazo(ruta, bytes_origen)
        except Exception as exc:  # noqa: BLE001
            if not _es_error_transitorio_lectura(exc):
                raise
            if intento >= INTENTOS_LECTURA_RGB:
                log.warning("lectura RGB %s: intento %d/%d fallido (%s: %s); sin más reintentos",
                            ruta, intento, INTENTOS_LECTURA_RGB, type(exc).__name__, exc)
                raise
            espera = BACKOFF_LECTURA_RGB_S[min(intento - 1, len(BACKOFF_LECTURA_RGB_S) - 1)]
            log.warning("lectura RGB %s: intento %d/%d fallido (%s: %s); reintento en %g s",
                        ruta, intento, INTENTOS_LECTURA_RGB, type(exc).__name__, exc, espera)
            _dormir_reintento(espera)
    raise AssertionError("inalcanzable")  # pragma: no cover


def _leer_origen_verificado(fila: Mapping[str, Any], bytes_origen: int) -> bytes:
    """Lectura verificada del origen RGB (DriveFS puede dar lecturas cortas sin
    error del SO): PIL/Rust decodifican desde bytes completos, nunca desde el
    fichero a medias. Un JPEG sin cola válida se rechaza con `OSError`. Con plazo
    y reintento en errores transitorios (`_leer_rgb_con_reintento`)."""
    datos_origen = _leer_rgb_con_reintento(
        fila["ruta_origen"], fila.get("bytes_origen") or bytes_origen)
    if (os.path.splitext(fila["ruta_origen"])[1].lower() in (".jpg", ".jpeg")
            and not lectura_segura.jpeg_integro_por_cola(datos_origen)):
        # Sin decode extra: si hay EOI en la cola útil, el `img.load()` de
        # abajo (decode que ya se hace) detecta un truncado real.
        raise OSError("JPEG truncado en origen (cola a ceros/sin EOI): "
                      + fila["ruta_origen"])
    return datos_origen


def _escribir_salidas_de_fila_rust(rs, fila: Mapping[str, Any], cfg, pipeline_mod) -> str:
    """Misma fila que `_escribir_salidas_de_fila` con la fase Rust `rgb`: Python
    lee y valida (`lectura_segura`), calcula `exif_bytes` (cabecera, sin decode),
    `bloque_xmp`, la caja y las rutas `.parcial`; `atom_rs.rgb_procesar` hace
    decode + crop + giro + encode x2 (modo a, paridad byte-idéntica con Pillow) sin GIL; luego
    Python inserta el XMP, verifica y publica cada salida como siempre (`_CROP`
    primero). Un error en cualquier punto no deja ningún `.parcial`."""
    nombre = os.path.basename(fila["ruta_origen"])
    try:
        bytes_origen = int(fila.get("bytes_origen") or 0) or _tamano_ruta(fila["ruta_origen"])
    except Exception:  # noqa: BLE001 — gs:// puede dar errores del SDK, no solo OSError
        bytes_origen = 0
    modo = "a"  # único modo: bytes idénticos a Pillow

    with perfil_rgb.medir_imagen(nombre, bytes_origen):
        angulo = fila["angulo_giro"] or 0
        calidad_original = pipeline_mod._ROTATION_JPEG_QUALITY if angulo else cfg.compress_level
        calidad_crop = pipeline_mod._ROTATION_JPEG_QUALITY if angulo else _CROP_JPEG_QUALITY
        ruta_crop = fila["ruta_salida_crop"]
        ruta_original = fila["ruta_salida_original"]

        with perfil_rgb.medir("lectura"):
            datos_origen = _leer_origen_verificado(fila, bytes_origen)
            # Solo la cabecera (sin decode): tamaño, modo y EXIF serializado como
            # lo haría `img.save(exif=img.getexif())`.
            img = pipeline_mod.Image.open(io.BytesIO(datos_origen))
            try:
                # Cualquier modo/formato (RGB, L, CMYK, TIFF, PNG): Rust decide; un modo
                # que Pillow tampoco escribe como JPEG sale como OSError de fila.
                ancho, alto = img.size
                modo_origen = img.mode  # Rust conserva el modo del origen (L, CMYK, RGB)
                exif_bytes = img.getexif().tobytes()
                # COM del origen: Pillow lo copia en crop/transpose y lo escribe en el save.
                comentario = img.info.get("comment")
                if isinstance(comentario, str):
                    comentario = comentario.encode("utf-8")
            finally:
                img.close()
            bloque_xmp = _bloque_xmp_de_bytes(datos_origen)
        if bloque_xmp:
            validar_bloque_xmp(bloque_xmp)  # antes de escribir nada, como `_guardar_atomico`
        # `pct_recorte` None con `_CROP` = centinela «sin recorte»: copia íntegra.
        caja = (None if not ruta_crop or fila["pct_recorte"] is None else
                _caja_recorte_termico(ancho, alto, fila["pct_recorte"]))
        # Caja parcial o totalmente fuera de la imagen: Rust rellena como `Image.crop`.

        for destino in (ruta_crop, ruta_original):
            if destino and not _es_gcs(destino):
                carpeta = os.path.dirname(destino)
                if carpeta:
                    os.makedirs(carpeta, exist_ok=True)
        parcial_crop = _parcial_para(ruta_crop) if ruta_crop else None
        parcial_original = _parcial_para(ruta_original)
        # Temporales vivos: se borran todos si algo falla antes de publicarlos.
        vivos = {p for p in (parcial_crop, parcial_original) if p}
        try:
            try:
                stats = rs.rgb_procesar(
                    datos_origen, exif_bytes, caja, angulo, calidad_original, calidad_crop,
                    parcial_original, parcial_crop, modo, comentario, bloque_xmp or None)
            except BaseException as exc:  # noqa: BLE001
                # `pyo3_runtime.PanicException` hereda de BaseException: un panic de Rust
                # es un fallo visible de ESTA fila, nunca tumba el run ni va a Pillow.
                if type(exc).__name__ == "PanicException":
                    raise rust_bridge.PanicRust(f"panic de Rust: {exc}") from exc
                traducida = rust_bridge.traducir_error(exc)
                if traducida is exc:
                    raise
                raise traducida from exc
            perfil_rgb.sumar("decode", stats.ms_decode / 1000.0)
            perfil_rgb.sumar("encode_original", stats.ms_encode_orig / 1000.0)
            perfil_rgb.sumar("encode_crop", stats.ms_encode_crop / 1000.0)

            escritas: list[str] = []
            for parcial, destino, dims in (
                    (parcial_crop, ruta_crop, (stats.ancho_crop, stats.alto_crop)),
                    (parcial_original, ruta_original, (stats.ancho_orig, stats.alto_orig))):
                if not destino:
                    continue
                # XMP ya insertado por Rust (APP1 tras el EXIF): sin releer ni reescribir.
                verificar_salida_rust(parcial, *dims, modo=modo_origen)
                with perfil_rgb.medir("escritura"):
                    _publicar_parcial(parcial, destino)
                vivos.discard(parcial)
                escritas.append(destino)
        finally:
            for ruta in vivos:
                if os.path.exists(ruta):
                    os.remove(ruta)

    return "; ".join(f"{ruta}:{_tamano_ruta(ruta)}" for ruta in escritas)


def _escribir_salidas_de_fila(fila: Mapping[str, Any], cfg, pipeline_mod) -> str:
    """Punto de entrada de una fila RGB: siempre Rust (`_escribir_salidas_de_fila_rust`).
    Sin `atom_rs` válido, `exigir` lanza `RustNoDisponible`; sin retroceso a Pillow por
    fila: el error de Rust es el error de la fila."""
    rs = rust_bridge.exigir("rgb")
    return _escribir_salidas_de_fila_rust(rs, fila, cfg, pipeline_mod)


#: Recreaciones máximas del pool RGB tras un `BrokenProcessPool` antes de bajar
#: a 1 worker (la última ronda multi-worker es siempre la de 1).
_MAX_RECREACIONES_POOL_RGB = 3

def _kwargs_pool_rgb(workers: int) -> dict:
    """Argumentos del `ProcessPoolExecutor` RGB: contexto `spawn` (el de la app
    de escritorio, ver `utils._contexto_multiproceso`). Sin `max_tasks_per_child`:
    en 3.11 reciclar workers puede colgar el pool (gh-115634)."""
    return {"max_workers": max(1, workers), "mp_context": utils._contexto_multiproceso()}


def _trabajo_fila(fila: dict, cfg) -> str:
    """Función de MÓDULO, picklable: es la que se manda al
    `ProcessPoolExecutor`. No recibe el módulo `pipeline` como argumento —
    un módulo no es picklable (`TypeError: cannot pickle 'module' object`,
    comprobado) — así que usa el `pipeline` importado a nivel de fichero,
    que un proceso hijo `spawn` reimporta solo con reimportar este módulo,
    igual que hace `pipeline.process_one_image` con sus propios workers.
    """
    return _escribir_salidas_de_fila(fila, cfg, pipeline)


def _trabajo_fila_local(fila: dict, cfg, entrada_local: str, carpeta_salida: str) -> list:
    """Variante del trabajo RGB para el pipeline unificado (`apply_pipeline`): lee
    del fichero YA descargado (`entrada_local`) y deja las salidas en
    `carpeta_salida` (local); la subida la hace otra etapa. Función de módulo,
    picklable. Devuelve `[(destino_final, ruta_local), ...]` en el orden de
    escritura de siempre (`_CROP` primero, luego el original)."""
    f = dict(fila)
    f["ruta_origen"] = entrada_local
    salidas = []
    for clave in ("ruta_salida_crop", "ruta_salida_original"):
        destino = f.get(clave)
        if not destino:
            continue
        local = os.path.join(carpeta_salida, clave + "_" + os.path.basename(destino))
        f[clave] = local
        salidas.append((destino, local))
    _escribir_salidas_de_fila(f, cfg, pipeline)
    return salidas


def _es_error_por_cierre(exc: BaseException) -> bool:
    """`executor.submit` tras `shutdown` (cierre de la app): la fila no se envió."""
    return isinstance(exc, (RuntimeError, CancelledError)) and (
        isinstance(exc, CancelledError) or "cannot schedule new futures" in str(exc))


class _AforoDinamico:
    """Envoltorio sobre un `threading.Semaphore` cuyo número de permisos
    puede crecer o encogerse en caliente, siguiendo a
    `controlador.trabajadores`. Un semáforo normal solo sabe crecer (con
    `release()` de más); para encogerlo hay que "comerse" un permiso sin
    devolverlo la próxima vez que se libera uno — eso es lo que hace
    `ajustar()` cuando el nuevo objetivo es menor que el actual.
    """

    def __init__(self, permisos_iniciales: int, reloj=time.monotonic) -> None:
        permisos_iniciales = max(1, permisos_iniciales)
        self._semaforo = threading.Semaphore(permisos_iniciales)
        self._lock = threading.Lock()
        self._objetivo = permisos_iniciales
        self._en_circulacion = permisos_iniciales

        # --- Telemetría de aprovechamiento --------------------------------
        # Se integra el número de tareas EN VUELO a lo largo del tiempo
        # (`_area`, en worker·segundo). La media de esa integral dividida
        # entre el máximo del pool es el "% del potencial" que se reporta al
        # acabar la fase: es lo único que distingue "tardó 20 min con el pool
        # lleno" (trabajo real) de "tardó 20 min con 1 en vuelo" (la
        # regresión de la 3.4.81). Coste: dos restas por imagen.
        self._reloj = reloj
        self._t0 = reloj()
        self._t_ultimo = self._t0
        self._en_vuelo = 0
        self._pico = 0
        self._area = 0.0

    def _acumular(self, delta: int) -> None:
        """Cierra el tramo de tiempo con el nº de tareas en vuelo actual y
        aplica el cambio. Se llama con `_lock` tomado."""
        ahora = self._reloj()
        self._area += self._en_vuelo * (ahora - self._t_ultimo)
        self._t_ultimo = ahora
        self._en_vuelo += delta
        if self._en_vuelo > self._pico:
            self._pico = self._en_vuelo

    def resumen(self, maximo: int) -> dict:
        """Foto del aprovechamiento hasta este instante."""
        with self._lock:
            self._acumular(0)
            segundos = max(self._t_ultimo - self._t0, 1e-9)
            media = self._area / segundos
        return {
            "segundos": self._t_ultimo - self._t0,
            "media": media,
            "pico": self._pico,
            "maximo": maximo,
            "potencial_pct": (media / maximo * 100) if maximo else 0.0,
        }

    def adquirir(self) -> bool:
        """Toma un permiso. Espera en tramos de 1 s comprobando la cancelación:
        devuelve False (sin permiso tomado) si se cancela el run mientras espera."""
        while not self._semaforo.acquire(timeout=1):
            if cancelacion.cancelado():
                return False
        with self._lock:
            self._acumular(+1)
        return True

    def liberar(self) -> None:
        with self._lock:
            self._acumular(-1)
            if self._en_circulacion > self._objetivo:
                # Encogiendo: este permiso no vuelve al semáforo.
                self._en_circulacion -= 1
                return
        self._semaforo.release()

    def ajustar(self, nuevo_objetivo: int) -> None:
        nuevo_objetivo = max(1, nuevo_objetivo)
        with self._lock:
            crecimiento = nuevo_objetivo - self._objetivo
            self._objetivo = nuevo_objetivo
            if crecimiento > 0:
                self._en_circulacion += crecimiento
                for _ in range(crecimiento):
                    self._semaforo.release()
            elif crecimiento < 0:
                # Encoger YA con los permisos libres (si no, un aforo grande
                # heredado de otra ronda seguiría dejando entrar a todos).
                # La deuda que quede se salda en `liberar`.
                while self._en_circulacion > self._objetivo and self._semaforo.acquire(blocking=False):
                    self._en_circulacion -= 1


def _formatear_duracion(segundos: float) -> str:
    """`312.4` -> `5 min 12 s`. Para el resumen de fase: los minutos son la
    unidad en la que el responsable mide el organizado, no los segundos."""
    segundos = max(0.0, segundos)
    if segundos < 60:
        return f"{segundos:.1f} s"
    minutos, resto = divmod(int(round(segundos)), 60)
    if minutos < 60:
        return f"{minutos} min {resto:02d} s"
    horas, minutos = divmod(minutos, 60)
    return f"{horas} h {minutos:02d} min {resto:02d} s"


def _emitir_resumen_fase(progress_callback, fase: str, unidad: str, total: int,
                         resumen: dict, hechas: int | None = None) -> None:
    """Línea de cierre de una fase paralela: cuánto tardó y cuánto del
    paralelismo disponible se llegó a usar de verdad. Es el diagnóstico de
    campo que faltaba en la 3.4.81: con `1,0 de 14 = 7 % del potencial` la
    regresión se ve de un vistazo en el log del usuario, sin instrumentar
    nada ni pedirle el PC."""
    segundos = resumen["segundos"]
    # img/s solo con las filas `hecho` (si el llamador las da); los fallos van aparte.
    procesadas = total if hechas is None else hechas
    velocidad = procesadas / segundos if segundos > 0 else 0.0
    detalle = (f"{total} imagen(es)" if hechas is None else
               f"{hechas} hecha(s) de {total} ({total - hechas} fallida(s)/sin hacer)")
    progress_callback.emit(
        f"\n[paralelismo] {fase}: {detalle} en "
        f"{_formatear_duracion(segundos)} — {velocidad:.1f} img/s — "
        f"media {resumen['media']:.1f} {unidad} en vuelo "
        f"(pico {resumen['pico']}, máximo {resumen['maximo']}) = "
        f"{resumen['potencial_pct']:.0f} % del potencial.\n"
    )


def _emitir_resumen_perfil_rgb(progress_callback) -> None:
    """Cierre de la instrumentación OPT-IN de `perfil_rgb`: no-op si
    `ORGANIZER_PERFIL_RGB` no está definida. Con la env var activa, relee el
    CSV ya escrito (una fila por imagen, de ambos caminos: secuencial y
    pool) y loguea la media de cada etapa."""
    try:
        _emitir_resumen_perfil_rgb_impl(progress_callback)
    except Exception as exc:  # un fallo de perfil nunca aborta la fase
        logging.getLogger(__name__).warning("perfil_rgb: resumen omitido: %s", exc,
                                            exc_info=True)


def _emitir_resumen_perfil_rgb_impl(progress_callback) -> None:
    resumen = perfil_rgb.resumen()
    if resumen is None:
        return
    medias = resumen["medias"]
    descartadas = resumen.get("filas_descartadas", 0)
    if descartadas:
        progress_callback.emit(f"\n[perfil_rgb] {descartadas} fila(s) incompleta(s) descartada(s)\n")
    progress_callback.emit(
        f"\n[perfil_rgb] {resumen['n_imagenes']} imagen(es) — medias (s): "
        f"lectura={medias['t_lectura']:.4f} decode={medias['t_decode']:.4f} "
        f"encode_original={medias['t_encode_original']:.4f} "
        f"encode_crop={medias['t_encode_crop']:.4f} "
        f"thumbnail={medias['t_thumbnail']:.4f} "
        f"escritura={medias['t_escritura']:.4f} total={medias['t_total']:.4f}\n"
    )


def _aplicar_rgb_impl(manifiesto, cfg, pipeline_mod, progress_callback, progress_bar,
                progress_summarize, controlador=None,
                contador_rotacion: "_ContadorRotacion | None" = None) -> dict:
    """Recorre el manifiesto y escribe las salidas RGB pendientes.

    Reanudable por construcción: solo toca filas en estado 'pendiente'
    (`manifiesto.pendientes()`), así que una fila 'hecha' de un run anterior
    no se reabre ni se reescribe — un segundo `aplicar_rgb` sobre el mismo
    manifiesto es gratis.

    Sin `controlador` corre en secuencial, en el mismo proceso: es el
    camino que usan los tests (deterministas, sin dependencias de
    multiproceso) y el que se activa automáticamente si el índice no ha
    entregado ninguno — nunca revienta por falta de uno.

    Con `controlador`, el trabajo (CPU-bound: decode/encode) va a un
    `ProcessPoolExecutor` con el número de tareas en vuelo limitado por un
    `_AforoDinamico` que sigue a `controlador.trabajadores`; el pool en sí
    NO se redimensiona nunca (un `ProcessPoolExecutor` no se puede
    redimensionar), solo el aforo con el que se le echa trabajo.

    Returns:
    --------
    dict con "hecho" y "fallido": cuántas filas de RGB acabaron en cada
    estado en esta pasada.
    """
    progress_summarize.emit("---> SUBPROCESO: Imágenes RGB")

    # `RGB_Extra` cuenta como RGB aquí: en el motor viejo
    # `iterate_folders_for_rgb_cropping` (pipeline.py:4003) recorre TODO el
    # árbol de salida salvo `TERMICA`, así que las imágenes del tercer grupo
    # de sufijos también se comprimen/recortan igual que las RGB normales
    # (`Pipeline.iterate_folders`, pipeline.py:2829, comparte el mismo flag
    # `compress_checked`). Dejarlas fuera de este filtro las dejaría
    # 'pendiente' para siempre y `cierre.verificar` las reportaría como run
    # interrumpido sin haberlo estado.
    filas = [dict(fila) for fila in manifiesto.pendientes(origen=getattr(cfg, "input_folder", None))
            if fila["tipo"] in indice_mod.TIPOS_RGB]
    antes_del_veto = len(filas)
    filas = _vetar_sobrescrituras(manifiesto, filas, progress_callback)
    filas = _validar_jpeg_origen(manifiesto, filas, progress_callback)
    # Las vetadas ya quedaron 'fallido' en el manifiesto: cuentan como fallidas.
    resultado = {"hecho": 0, "fallido": antes_del_veto - len(filas)}
    total = len(filas)
    if total == 0:
        return resultado

    # Instrumentación OPT-IN (`ORGANIZER_PERFIL_RGB`): la cabecera la escribe
    # SOLO el proceso padre (aquí), nunca los workers — si la escribiera cada
    # worker del pool se duplicaría una vez por proceso.
    perfil_rgb.escribir_cabecera()

    # Sin instancia compartida (llamada suelta, tests) se crea una propia:
    # solo importa que `aplicar_rgb` y `aplicar_termicas` del MISMO run
    # reciban la misma (ver `_ContadorRotacion`).
    if contador_rotacion is None:
        contador_rotacion = _ContadorRotacion()

    # Velocidad/ETA de esta fase (ver `_MedidorVelocidad`): un único medidor
    # compartido por el camino secuencial y el paralelo, porque `_cerrar_fila`
    # es el ÚNICO punto por el que pasa cada fila completada en AMBOS caminos.
    medidor_velocidad = _MedidorVelocidad()
    # Los contadores de `resultado` los tocan el hilo principal (camino
    # secuencial) o el hilo de gestión del pool (camino paralelo, vía
    # `add_done_callback`). Un lock los deja a salvo de cualquier cambio
    # futuro en quién llama, y su coste es nulo frente al de la imagen.
    lock_resultado = threading.Lock()

    def _cerrar_fila(fila: dict, verificacion=None, error: Exception = None) -> None:
        contador_rotacion.registrar(fila["angulo_giro"] or 0)
        if error is not None:
            manifiesto.marcar_fallida(fila["id"], str(error))
            # Cada fallo RGB deja su línea en el log con el motivo real: antes
            # solo constaba en el manifiesto y el log salía limpio.
            progress_callback.emit(
                "\nERROR procesando {0}: {1}: {2}\n".format(
                    fila["ruta_origen"], type(error).__name__, error))
            with lock_resultado:
                resultado["fallido"] += 1
        else:
            manifiesto.marcar_hecha(
                fila["id"], None if verificacion is None else str(verificacion))
            with lock_resultado:
                resultado["hecho"] += 1
            # img/s y ETA SOLO con filas `hecho`: un fallo instantáneo (o tras
            # 500 s de espera) no es avance (caso 2026-11-25: «404 img/s»).
            medidor_velocidad.registrar()
        with lock_resultado:
            completadas = resultado["hecho"] + resultado["fallido"] - (antes_del_veto - total)
            fallidas_fase = resultado["fallido"] - (antes_del_veto - total)
        if completadas % _EMITIR_STATS_CADA == 0 or completadas == total:
            _emitir_stats_apply(progress_callback, "Imágenes RGB", completadas, total,
                               rgb=completadas, termica=0, medidor=medidor_velocidad,
                               contador_rotacion=contador_rotacion, fallidas=fallidas_fase)
        if controlador is not None:
            controlador.registrar(mb=_mb_de_fila(fila))
            controlador.revisar()

    if rgb_gpu.activo():
        rgb_gpu.aplicar(filas, cfg, pipeline_mod, sys.modules[__name__], _cerrar_fila,
                        lambda fila: _escribir_salidas_de_fila(fila, cfg, pipeline_mod),
                        progress_bar, progress_callback)
        _emitir_resumen_perfil_rgb(progress_callback)
        return resultado
    if (os.environ.get("ORGANIZER_RGB_GPU") == "1" and rgb_gpu._ESTADO.get("error")
            and not rgb_gpu._ESTADO.get("error_logueado")):
        rgb_gpu._ESTADO["error_logueado"] = True
        progress_callback.emit(
            f"\n[gpu] ORGANIZER_RGB_GPU=1 pero no se pudo activar GPU: "
            f"{rgb_gpu._ESTADO['error']}\n")

    if controlador is None:
        for indice, fila in enumerate(filas, start=1):
            # Punto seguro: entre filas. La fila en curso ya terminó y quedó
            # marcada; las siguientes siguen 'pendiente' para el relanzamiento.
            cancelacion.comprobar()
            try:
                verificacion = _escribir_salidas_de_fila(fila, cfg, pipeline_mod)
            except Exception as exc:
                _cerrar_fila(fila, error=exc)
            else:
                _cerrar_fila(fila, verificacion=verificacion)
            progress_bar.emit(int(indice / total * 100))
        _emitir_resumen_perfil_rgb(progress_callback)
        return resultado

    # --- Camino paralelo -----------------------------------------------
    aforo = _AforoDinamico(controlador.trabajadores)
    lock_progreso = threading.Lock()
    estado_progreso = {"completadas": 0}
    emisor = _EmisorProgreso(progress_bar)
    progress_callback.emit(
        f"\n[paralelismo] Imágenes RGB: {controlador.trabajadores} proceso(s) en "
        f"vuelo (máximo {controlador.maximo}), {total} imagen(es).\n"
    )

    lock_rotas = threading.Lock()
    # Filas cuya tarea se perdió porque el POOL murió (worker matado por el SO:
    # RAM, antivirus...), no porque la imagen diera una excepción Python. No se
    # cierran: se reencolan en un pool nuevo. `culpables` = las que tenían su
    # futuro en vuelo cuando se rompió (con 1 worker y 1 permiso, solo la que
    # mató al worker); `sin_enviar` = las que ni llegaron a enviarse.
    rotas = {"culpables": [], "sin_enviar": []}
    techo = {"workers": controlador.maximo}

    def _al_terminar(fila: dict, futuro) -> None:
        # TODO el cuerpo va en try/finally: `concurrent.futures` se TRAGA las
        # excepciones de un callback (solo las loguea), así que si
        # `_cerrar_fila` lanza (sqlite ocupada tras agotar el busy_timeout, un
        # emit, el controlador) y el permiso no vuelve al semáforo, nada
        # aborta: el aforo va perdiendo capacidad en silencio hasta que
        # `aforo.adquirir()` se bloquea para siempre y el run queda colgado.
        # Es el mismo patrón que `_con_aforo` en las térmicas.
        cerrada = True
        try:
            try:
                verificacion = futuro.result()
            except BrokenProcessPool:
                cerrada = False
                with lock_rotas:
                    rotas["culpables"].append(fila)
            except CancelledError:
                # Futuro cancelado por el cierre del pool: no es un fallo de la
                # imagen; sin marcar nada, la fila sigue 'pendiente'.
                cerrada = False
            except Exception as exc:
                _cerrar_fila(fila, error=exc)
            else:
                _cerrar_fila(fila, verificacion=verificacion)
        finally:
            try:
                aforo.ajustar(min(controlador.trabajadores, techo["workers"]))
            finally:
                aforo.liberar()
            if cerrada:
                with lock_progreso:
                    estado_progreso["completadas"] += 1
                    emisor.emit(int(estado_progreso["completadas"] / total * 100))

    def _ronda(pendientes: list, workers: int) -> bool:
        """Una pasada con un pool nuevo de `workers` procesos. Devuelve True si
        se canceló. Deja en `rotas` lo que el pool roto no llegó a hacer."""
        techo["workers"] = workers
        aforo.ajustar(min(controlador.trabajadores, workers))
        with ProcessPoolExecutor(**_kwargs_pool_rgb(workers)) as executor:
            futuros = []
            for fila in pendientes:
                if cancelacion.cancelado():
                    return _cerrar_ronda(executor, futuros, True)
                if not aforo.adquirir():  # cancelado esperando aforo (sin permiso)
                    return _cerrar_ronda(executor, futuros, True)
                if cancelacion.cancelado():  # se canceló mientras esperaba aforo
                    aforo.liberar()
                    return _cerrar_ronda(executor, futuros, True)
                try:
                    futuro = executor.submit(_trabajo_fila, fila, cfg)
                except BrokenProcessPool:
                    # Pool roto: esta fila no llegó a enviarse, no es culpable.
                    aforo.liberar()
                    with lock_rotas:
                        rotas["sin_enviar"].append(fila)
                    continue
                except Exception as exc:
                    aforo.liberar()
                    if _es_error_por_cierre(exc):
                        # El pool se cerró (cierre de la app): la fila NO falló,
                        # no llegó a enviarse. Queda 'pendiente' para el próximo
                        # run y se corta la ronda (las demás darían lo mismo).
                        progress_callback.emit(
                            "\n[AVISO] Imágenes RGB: el pool se cerró; las filas no "
                            "enviadas quedan pendientes (no fallidas).\n")
                        return _cerrar_ronda(executor, futuros, True)
                    # Sin futuro no habrá callback: hay que cerrar la fila (el
                    # permiso ya está devuelto).
                    _cerrar_fila(fila, error=exc)
                    continue
                futuro.add_done_callback(
                    lambda futuro, fila=fila: _al_terminar(fila, futuro))
                futuros.append(futuro)
            return _cerrar_ronda(executor, futuros, False)

    def _cerrar_ronda(executor, futuros: list, cancelado_: bool) -> bool:
        # Las filas ya en vuelo terminan (escritura atómica) y se marcan solas
        # en `_al_terminar`; las no enviadas quedan 'pendiente'.
        _esperar_futuros(futuros)
        return cancelado_

    cancelado = False
    pendientes = list(filas)
    workers = max(1, controlador.maximo)
    recreaciones = 0
    rondas_sin_avance = 0
    while pendientes:
        rotas["culpables"].clear()
        rotas["sin_enviar"].clear()
        cancelado = _ronda(pendientes, workers)
        # Orden estable: lo no enviado y los culpables vuelven en el orden original.
        ids_rotos = {f["id"] for f in rotas["culpables"]} | {f["id"] for f in rotas["sin_enviar"]}
        if cancelado or not ids_rotos:
            break
        restantes = [f for f in pendientes if f["id"] in ids_rotos]
        avanzo = len(restantes) < len(pendientes)
        rondas_sin_avance = 0 if avanzo else rondas_sin_avance + 1
        error_pool = BrokenProcessPool(
            "un proceso de la fase RGB murió de forma abrupta (posible falta de RAM)")
        if workers == 1 and rotas["culpables"]:
            # Sola en vuelo con 1 worker: es la imagen que mata al proceso.
            # Se marca fallida y se sigue con el resto en un pool nuevo.
            ids_culpables = {f["id"] for f in rotas["culpables"]}
            for fila in rotas["culpables"]:
                _cerrar_fila(fila, error=error_pool)
                with lock_progreso:
                    estado_progreso["completadas"] += 1
                    emisor.emit(int(estado_progreso["completadas"] / total * 100))
            restantes = [f for f in restantes if f["id"] not in ids_culpables]
            progress_callback.emit(
                f"\n[paralelismo] Imágenes RGB: {len(ids_culpables)} imagen(es) "
                f"matan al proceso aun solas; marcadas como fallidas. Se sigue "
                f"con {len(restantes)} en un pool nuevo (1 proceso).\n")
            rondas_sin_avance = 0
        if workers == 1 and not rotas["culpables"] and rondas_sin_avance >= _MAX_RECREACIONES_POOL_RGB:
            # Pool de 1 que se rompe sin ni siquiera atribuir culpable (p. ej.
            # no arranca): reintentar más no sirve. Se agotan las rondas.
            for fila in restantes:
                _cerrar_fila(fila, error=error_pool)
                with lock_progreso:
                    estado_progreso["completadas"] += 1
                    emisor.emit(int(estado_progreso["completadas"] / total * 100))
            restantes = []
        if restantes and workers > 1:
            recreaciones += 1
            workers = 1 if recreaciones >= _MAX_RECREACIONES_POOL_RGB else max(1, workers // 2)
        if restantes:
            progress_callback.emit(
                f"\n[paralelismo] Imágenes RGB: el pool de procesos murió; "
                f"recreación {recreaciones}, {workers} proceso(s), "
                f"{len(restantes)} imagen(es) reencoladas.\n")
        pendientes = restantes

    if cancelado:
        raise cancelacion.RunCancelado()
    _emitir_resumen_fase(progress_callback, "Imágenes RGB", "proceso(s)", total,
                         aforo.resumen(controlador.maximo), hechas=resultado["hecho"])
    _emitir_resumen_perfil_rgb(progress_callback)
    return resultado


# --- Térmicas: dji_irp + metadatos -----------------------------------------
# Las térmicas no son CPU del intérprete: son espera a dos procesos externos
# (dji_irp/libdirp.so para el TIFF, exiftool para el EXIF). Por eso van en
# ThreadPoolExecutor, no en procesos.


# Calidad histórica del giro del JPG térmico. Ya no se usa (la T JPG se copia
# byte a byte); se conserva la constante por si algún import externo la referencia.
_CALIDAD_GIRO_JPG_TERMICO = 95


def _copiar_jpg_destino(origen: str, destino: str, angulo: int = 0) -> None:
    """Publica el JPG térmico en su ruta final de forma atómica
    (`<raíz>.parcial<ext>` + `os.replace`), SIEMPRE byte a byte con `copy2`.

    Decisión de Rodrigo (2026-10-08): la T JPG (R-JPEG DJI M30T con bloque
    radiométrico) nunca se gira, recomprime ni recibe XMP: re-guardar con PIL
    destruye el payload radiométrico y graba corrupción. `angulo` se acepta por
    compatibilidad con el llamador pero se ignora; el TIFF y la RGB (W) siguen
    su propio camino y su giro.
    """
    if _es_gcs(destino):
        # El `origen` es el R-JPEG en staging local: se sube tal cual (byte a
        # byte, sin giro ni recompresión); el objeto aparece entero o no existe.
        almacen_mod.publicar_en(origen, destino)
        return
    carpeta = os.path.dirname(destino)
    if carpeta:
        os.makedirs(carpeta, exist_ok=True)
    parcial = ruta_parcial(destino)
    try:
        shutil.copy2(origen, parcial)
    except Exception:
        if os.path.exists(parcial):
            os.remove(parcial)
        raise
    os.replace(parcial, destino)


def _copiar_jpg_termico(ruta_origen: str, rjpeg_local: str, destino: str) -> str:
    """Deja el `*_T.JPG` en `destino`. Origen y destino `gs://`: `rewrite`
    server-side con `if_generation_match=0` y md5 contra el origen (sin bajar ni
    subir bytes; ya existe con el mismo md5 = idéntico sin error; con otro md5 =
    `ChoqueDestino`, nunca se sobrescribe). Si no, el camino de siempre byte a byte
    desde el staging local. NUNCA toca ni recodifica el R-JPEG ni su radiometría.
    Devuelve `"copiado"`/`"identico"`."""
    if _es_gcs(ruta_origen) and _es_gcs(destino):
        return almacen_mod.copiar_servidor(ruta_origen, destino)
    _copiar_jpg_destino(rjpeg_local, destino)
    return "copiado"


def _publicar_tiff_girado(ruta_staging: str, destino: str, angulo: int,
                          ya_girado: bool = False) -> None:
    """Mueve el TIFF recién convertido (`ruta_staging`, sin girar: ver
    `_convertir_una_termica`) a su ruta final, girándolo si el ángulo del
    manifiesto lo pide. El giro usa el MISMO mapeo de `_transpose_para_angulo`
    que RGB (invariante nº1: TIFF y JPG del mismo vuelo comparten ángulo) y
    guarda con `quality=96, subsampling=0`, igual que `rotate_tiff_image`
    (`pipeline.py:2309`) — no se mejora la calidad del motor viejo por
    sorpresa. Sin giro, el TIFF se mueve tal cual, byte a byte, como
    `convert_dji_image_to_tif` lo dejó (nunca se reabre sin necesidad).

    `ya_girado=True` (fase Rust `termica`): el conversor ya entregó el TIFF
    girado con `angulo` (ver `_convertir_una_termica`), así que se mueve tal
    cual, sin reabrirlo con PIL. Los bytes son los mismos que daría el giro PIL.

    Escritura atómica: `<raíz>.parcial<ext>` + `os.replace`, igual que el
    resto de salidas de este módulo."""
    carpeta = os.path.dirname(destino)
    if carpeta:
        os.makedirs(carpeta, exist_ok=True)
    parcial = ruta_parcial(destino)
    transpose = None if ya_girado else _transpose_para_angulo(angulo, pipeline)
    try:
        if transpose is None:
            shutil.copy2(ruta_staging, parcial)
        else:
            img = pipeline.Image.open(ruta_staging)
            try:
                girada = img.transpose(transpose)
                try:
                    girada.save(parcial, quality=96, subsampling=0)
                finally:
                    girada.close()
            finally:
                img.close()
    except Exception:
        if os.path.exists(parcial):
            os.remove(parcial)
        raise
    os.replace(parcial, destino)


class ExiftoolNoDisponible(RuntimeError):
    """exiftool no arranca o muere antes de contestar nada: fallo masivo, no de
    una imagen. Aborta la fase con un error claro en vez de marcar cada fila."""


def _timeout_exif_s() -> float:
    return float(os.environ.get("ATOM_EXIF_TIMEOUT_S", "120") or 120)


class _MuerteAlArrancar(RuntimeError):
    """Un proceso exiftool murió antes de contestar nada (reintentable)."""


class _PoolExiftool:
    """Pool de procesos `exiftool -stay_open` reutilizables desde los hilos de
    conversión. Cada hilo reserva un hueco (semáforo de `procesos`), toma un
    proceso libre o crea uno, le manda UN par (`-tagsfromfile src dst
    -overwrite_original_in_place`) y espera `{ready}`. El resultado es POR
    IMAGEN. Un watchdog mata el proceso si no contesta en `timeout` s (la fila
    falla y el proceso se descarta). Rutas locales (staging) siempre.
    `comando` (argv) permite sustituir el ejecutable en tests."""

    def __init__(self, exiftool_exe: str, procesos: int, timeout: float | None = None,
                 comando: "list[str] | None" = None) -> None:
        self._exiftool_exe = exiftool_exe
        self._comando = comando
        self._libres: "queue.Queue" = queue.Queue()
        self._todos: list = []
        self._lock = threading.Lock()
        self._max = max(1, procesos)
        self._huecos = threading.Semaphore(self._max)
        self._timeout = _timeout_exif_s() if timeout is None else timeout
        self._cerrado = False
        self._alguna_vez_ok = False
        self.fatal: "str | None" = None
        # Arranque robusto: el primer proceso va en serie (el exiftool.exe PAR
        # se autoextrae en %TEMP% una sola vez) y un arranque fallido se reintenta.
        self._calentamiento = threading.Lock()
        self._esperas_arranque = (0.5, 1.0, 2.0)

    def _nuevo(self):
        if self._comando is not None:
            argv = list(self._comando)
        else:
            exe = (self._exiftool_exe if sys.platform == "win32"
                   else external_tools.resolve_tool("exiftool"))
            argv = [exe]
        try:
            proc = subprocess.Popen(
                argv + ["-stay_open", "True", "-@", "-"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        except OSError as exc:
            self.fatal = f"No se pudo arrancar exiftool ({exc})."
            raise ExiftoolNoDisponible(self.fatal) from exc
        with self._lock:
            self._todos.append(proc)
        proc._contesto = False  # por proceso: True al ver su primer {ready
        return proc

    def _tomar(self):
        # Con el hueco reservado, si no hay libre es que todos los procesos
        # existentes están en manos de OTROS titulares (< max): crear no supera max.
        try:
            return self._libres.get_nowait()
        except queue.Empty:
            return self._nuevo()

    def copiar(self, src: str, dst: str) -> None:
        if self.fatal:
            raise ExiftoolNoDisponible(self.fatal)
        if self._cerrado:
            raise RuntimeError("el pool de exiftool está cerrado")
        self._huecos.acquire()
        try:
            self._copiar_con_hueco(src, dst)
        finally:
            self._huecos.release()

    def _copiar_con_hueco(self, src: str, dst: str) -> None:
        if self._alguna_vez_ok:
            self._intentar_con_reintentos(src, dst)
            return
        with self._calentamiento:
            if self.fatal:
                raise ExiftoolNoDisponible(self.fatal)
            self._intentar_con_reintentos(src, dst)

    def _intentar_con_reintentos(self, src: str, dst: str) -> None:
        """Reintenta con espera creciente (0.5/1/2 s) si un proceso exiftool muere antes de contestar, sea el primero o uno nuevo. Si se agotan los intentos: con el pool sin ninguna respuesta correcta es fatal (ExiftoolNoDisponible con exit code y salida); con el pool ya sano solo falla esa fila (RuntimeError)."""
        esperas = self._esperas_arranque
        for intento in range(len(esperas) + 1):
            try:
                self._intentar(src, dst)
                return
            except _MuerteAlArrancar as exc:
                logging.getLogger(__name__).warning(
                    "exiftool murió al arrancar (intento %d/%d): %s",
                    intento + 1, len(esperas) + 1, exc)
                if intento >= len(esperas):
                    if self._alguna_vez_ok:  # pool sano: falla solo esta fila
                        raise RuntimeError(str(exc)) from exc
                    self.fatal = "exiftool terminó nada más arrancar sin contestar ({0} intentos): {1}".format(
                        len(esperas) + 1, exc)
                    raise ExiftoolNoDisponible(self.fatal) from exc
                time.sleep(esperas[intento])

    def _intentar(self, src: str, dst: str) -> None:
        proc = self._tomar()
        bueno = False
        salida: list = []
        matado_por_timeout = threading.Event()

        def _vencio() -> None:
            matado_por_timeout.set()
            self._matar(proc)

        watchdog = threading.Timer(self._timeout, _vencio)
        watchdog.daemon = True
        watchdog.start()
        try:
            orden = "-charset\nfilename=utf8\n-tagsfromfile\n{0}\n-overwrite_original_in_place\n{1}\n-execute\n".format(src, dst)
            try:
                proc.stdin.write(orden.encode("utf-8"))
                proc.stdin.flush()
            except (OSError, ValueError):
                pass  # el readline de abajo ve el EOF y lo reporta
            while True:
                linea = proc.stdout.readline()
                if not linea:
                    if not proc._contesto and matado_por_timeout.is_set():
                        # Colgado sin contestar nunca: es un arranque fallido.
                        cola = " | ".join(t for t in salida if t)[-500:]
                        raise _MuerteAlArrancar(
                            "timeout de {0:g} s sin respuesta; salida: {1}".format(
                                self._timeout, cola or "(vacía)"))
                    if not proc._contesto and not matado_por_timeout.is_set():
                        try:
                            codigo = proc.wait(timeout=2)
                        except Exception:
                            codigo = proc.poll()
                        cola = " | ".join(t for t in salida if t)[-500:]
                        raise _MuerteAlArrancar("exit code {0}; salida: {1}".format(
                            codigo, cola or "(vacía)"))
                    raise RuntimeError(
                        "exiftool terminó inesperadamente o no contestó en {0:g} s copiando "
                        "metadatos a {1}".format(self._timeout, dst))
                texto = linea.decode("utf-8", "replace").strip()
                pos = texto.find("{ready")
                if pos >= 0:
                    proc._contesto = True
                    if texto[:pos].strip():
                        salida.append(texto[:pos].strip())
                    break
                salida.append(texto)
            bueno = True
        finally:
            watchdog.cancel()
            # Carrera Timer/reutilización: si el watchdog llegó a disparar o el
            # proceso ya murió, no se devuelve al pool.
            if bueno and not matado_por_timeout.is_set() and proc.poll() is None:
                self._libres.put(proc)
            else:
                self._descartar(proc)
        malo = any(("Error" in t) or ("weren't updated" in t) or t.startswith("0 image files")
                   for t in salida)
        bien = any(t.startswith("1 image files updated") or t.startswith("1 image files unchanged")
                   for t in salida)
        if malo or not bien:
            raise RuntimeError("exiftool no copió los metadatos a {0}: {1}".format(
                dst, " | ".join(t for t in salida if t) or "sin salida"))
        self._alguna_vez_ok = True

    @staticmethod
    def _matar(proc) -> None:
        try:
            proc.kill()
        except Exception:
            pass

    def _descartar(self, proc) -> None:
        with self._lock:
            if proc in self._todos:
                self._todos.remove(proc)
        self._matar(proc)
        try:
            proc.wait(timeout=2)
        except Exception:
            pass
        for pipe in (proc.stdin, proc.stdout):
            try:
                pipe.close()
            except Exception:
                pass

    def cerrar(self, espera_total: float = 5.0) -> None:
        self._cerrado = True
        with self._lock:
            procesos, self._todos = list(self._todos), []
        for proc in procesos:
            try:
                proc.stdin.write(b"-stay_open\nFalse\n-execute\n")
                proc.stdin.flush()
                proc.stdin.close()
            except Exception:
                self._matar(proc)
        limite = time.monotonic() + espera_total
        for proc in procesos:
            try:
                proc.wait(timeout=max(0.05, limite - time.monotonic()))
            except Exception:
                self._matar(proc)
            try:
                proc.stdout.close()
            except Exception:
                pass


def _mover_atomico_a_destino(origen_local: str, destino: str) -> None:
    """Publica un fichero ya terminado (staging local) en `destino` con
    `<raíz>.parcial<ext>` + `os.replace`: en el destino solo se escribe una vez."""
    if _es_gcs(destino):
        almacen_mod.publicar_en(origen_local, destino)
        return
    carpeta = os.path.dirname(destino)
    if carpeta:
        os.makedirs(carpeta, exist_ok=True)
    parcial = ruta_parcial(destino)
    try:
        shutil.copyfile(origen_local, parcial)
    except Exception:
        if os.path.exists(parcial):
            os.remove(parcial)
        raise
    os.replace(parcial, destino)


def _convertir_una_termica(fila: dict, cfg, pipeline_obj, exiftool_exe: str, dji_utility: str,
                           progress_callback, progress_bar, carpeta_staging: str,
                           copiar_exif=None, staging_previo: "str | None" = None,
                           diferido: "dict | None" = None) -> "int | None":
    """Convierte la térmica de `fila` a TIFF vía
    `pipeline_obj.convert_dji_image_to_tif` (una instancia de
    `pipeline.SplitImages`), la publica ya girada en su ruta final y publica
    su JPG de origen —también girado— en el destino que decidió el índice.

    El giro NO se delega en el conversor: `rotate_90`/`rotate_minus_90` van
    siempre a `False` y `auto_rotate=False`, porque el criterio automático
    (`degree_de_giro` -> `read_auto_rotate_degree`) lee un CSV de criterio
    que en el motor plan-apply todavía no existe a esta altura (lo escribe
    el cierre, Tarea 6, DESPUÉS del apply). El ángulo sale de
    `fila["angulo_giro"]` y se aplica después, al publicar: al TIFF en
    `_publicar_tiff_girado` y al `*_T.JPG` en `_copiar_jpg_destino`. Los dos
    salen con la MISMA orientación, como en el motor viejo. Excepción: con la
    fase Rust `termica` activa el ángulo de la fila SÍ va al conversor (como
    `rotate_90`/`rotate_minus_90`) y el TIFF ya sale girado; el criterio
    automático sigue sin usarse.

    Devuelve los grados que aplicó el conversor Rust (`giro_aplicado`) o None si no
    constan; quien PUBLICA/cierra la fila los anota con `_registrar_giro_aplicado`.

    No toca el manifiesto: solo escribe en disco o lanza si algo falla, para
    que la llamadora decida cómo marcar la fila.

    Pipeline unificado (`apply_pipeline`): `staging_previo` = directorio ya creado
    con el R-JPEG descargado en `in/` (no se vuelve a leer del origen) y `diferido`
    = dict que recibe lo que habría que publicar (`subidas`: [(local, destino)],
    `copias`: [(ruta_origen, destino, rjpeg_local)]) en vez de publicarlo aquí; el
    staging NO se borra al acabar bien (lo borra quien sube)."""
    nombre_imagen = os.path.basename(fila["ruta_origen"])
    staging_salida = staging_previo or tempfile.mkdtemp(dir=carpeta_staging, prefix="t_")
    terminado_bien = False
    try:
        # Staging local: el R-JPEG de origen (a menudo un montaje de Drive, lento)
        # se lee UNA sola vez; conversión, EXIF y copia del `*_T.JPG` salen de
        # esta copia. El `finally` borra todo el directorio, también en error.
        carpeta_in = os.path.join(staging_salida, "in")
        carpeta_out = os.path.join(staging_salida, "out")
        rjpeg_local = os.path.join(carpeta_in, nombre_imagen)
        os.makedirs(carpeta_out)
        if staging_previo is None:
            os.makedirs(carpeta_in)
            lectura_segura.copiar_completo(
                fila["ruta_origen"], rjpeg_local, bytes_origen=fila.get("bytes_origen"))
        elif not os.path.isfile(rjpeg_local):
            raise FileNotFoundError(f"falta el R-JPEG descargado: {rjpeg_local}")
        # El TIFF sale YA girado del conversor (Rust gira en el mismo paso en que
        # escribe), y `_publicar_tiff_girado` solo lo mueve.
        angulo_giro = fila["angulo_giro"] or 0
        resultado = pipeline_obj.convert_dji_image_to_tif(
            carpeta_in, carpeta_out, nombre_imagen, exiftool_exe, dji_utility,
            progress_callback, progress_bar,
            emissivity=cfg.convert_to_tif_emissivity,
            humidity=cfg.convert_to_tif_humidity,
            auto_temp=bool(cfg.convert_to_tif_temp_auto),
            up_threshold_temperature=cfg.convert_to_tif_up_temperature,
            low_threshold_temperature=cfg.convert_to_tif_low_temperature,
            rotate_90=angulo_giro == 90,
            rotate_minus_90=angulo_giro == 270,
            auto_rotate=False,
            just_atom_selection=bool(cfg.convert_to_tif_solo_seleccion_atom),
            generate_gray_scale_images=bool(cfg.convert_to_tif_create_gray_scale_images),
            generate_colormap_images=False,
            defer_exif=True,
        )
        if not resultado:
            raise RuntimeError(
                "El conversor DJI no generó el TIFF de {0} (ver log de la corrida)."
                .format(fila["ruta_origen"]))
        _origen_pair, tiff_staging = resultado
        giro_conversor = getattr(resultado, "giro_aplicado", None)

        ruta_tiff_destino = fila["ruta_salida_tiff"]
        if ruta_tiff_destino:
            # El giro y el EXIF se resuelven EN STAGING y el destino se escribe una
            # sola vez. Orden: giro (re-guardar con PIL descarta los tags) -> EXIF
            # desde el R-JPEG local -> publicación atómica. Mismo resultado que
            # antes (EXIF sobre el TIFF ya girado), sin reescribir el destino.
            tiff_listo = os.path.join(staging_salida, "listo_" + os.path.basename(ruta_tiff_destino))
            _publicar_tiff_girado(tiff_staging, tiff_listo, angulo_giro, ya_girado=True)
            if copiar_exif is not None:
                copiar_exif(rjpeg_local, tiff_listo)
            if diferido is None:
                _mover_atomico_a_destino(tiff_listo, ruta_tiff_destino)
            else:
                diferido.setdefault("subidas", []).append((tiff_listo, ruta_tiff_destino))

        # El `*_T.JPG` nunca se gira ni se recodifica (ver `_copiar_jpg_destino`).
        if diferido is None:
            _copiar_jpg_termico(fila["ruta_origen"], rjpeg_local, fila["ruta_salida_original"])
        else:
            diferido.setdefault("copias", []).append(
                (fila["ruta_origen"], fila["ruta_salida_original"], rjpeg_local))
        terminado_bien = True
        return giro_conversor
    finally:
        if diferido is None or not terminado_bien:
            shutil.rmtree(staging_salida, ignore_errors=True)


def _valor_fila(fila, clave):
    """`fila[clave]` tolerando dicts sin la clave y sqlite3.Row sin la columna."""
    try:
        return fila[clave]
    except (KeyError, IndexError):
        return None


def _verificar_orientacion_tiff(manifiesto, cfg, progress_callback, progress_summarize,
                                ejecucion_id: int | None = None) -> list:
    """Al cerrar el apply: las TIFF a las que se planifico giro 90/270 deben quedar
    verticales (h>w, lo que esperan los modelos). Las de giro 0 NO se verifican: las
    termicas DJI salen 640x512 (horizontales) legitimamente («Sin giro», vuelos sin
    consenso, generales/no asignadas). La fuente de verdad es la orientacion real del
    fichero. Solo filas `hecho` del run actual (`ejecucion_id`; por defecto la ultima
    ejecucion del manifiesto, no todo lo acumulado de tandas previas).
    Solo se lee la cabecera (dimensiones). Devuelve las rutas NO verticales; deja aviso
    visible en el log y en el resumen. Las TIFF en gs:// o ausentes del disco no se pueden
    verificar: se avisa con su numero, no en silencio."""
    from PIL import Image
    if ejecucion_id is None:
        ultima = getattr(manifiesto, "ultima_ejecucion_id", None)
        ejecucion_id = ultima() if callable(ultima) else None
    mal: list[str] = []
    omitidas = 0
    for fila in manifiesto.todas():
        if (fila["tipo"] != "TERMICA" or fila["estado"] != "hecho"
                or (_valor_fila(fila, "angulo_giro") or 0) not in (90, 270)
                or (ejecucion_id is not None
                    and _valor_fila(fila, "ejecucion_id") != ejecucion_id)
                or not fila["ruta_salida_tiff"]
                or not _fila_del_origen(fila, getattr(cfg, "input_folder", None))):
            continue
        ruta = fila["ruta_salida_tiff"]
        if almacen_mod.es_uri_gcs(str(ruta)) or not os.path.isfile(ruta):
            omitidas += 1
            continue
        try:
            with Image.open(ruta) as im:  # lazy: solo cabecera
                ancho, alto = im.size
        except Exception as exc:  # noqa: BLE001 — ilegible tambien es incidencia
            mal.append(f"{ruta} (no se pudo leer: {exc})")
            continue
        if alto <= ancho:
            mal.append(f"{ruta} ({ancho}x{alto})")
    if mal:
        progress_callback.emit(
            f"\nAVISO: {len(mal)} TIFF con giro 90/270 NO quedaron verticales:\n  "
            + "\n  ".join(mal) + "\n")
        progress_summarize.emit(f"INCIDENCIA: {len(mal)} TIFF no verticales (giro 90/270) (ver log).")
        progress_callback.emit(STATS_TIFF_NO_VERT_PREFIX + json.dumps(
            {"rutas": mal[:MAX_RUTAS_MARCADOR], "total": len(mal)}))
    if omitidas:
        progress_callback.emit(
            f"\nAVISO: {omitidas} TIFF no se pudieron verificar (en gs:// o no presentes en disco local).\n")
    return mal


def _verificar_orientacion_tiff_seguro(manifiesto, cfg, progress_callback, progress_summarize,
                                       ejecucion_id: int | None = None) -> list:
    """Como `_verificar_orientacion_tiff`, pero un fallo de la verificacion se avisa y
    NO rompe la fase termica."""
    try:
        return _verificar_orientacion_tiff(manifiesto, cfg, progress_callback, progress_summarize,
                                           ejecucion_id)
    except Exception as exc:  # noqa: BLE001 — la verificacion es informativa
        progress_callback.emit(f"\nAVISO: no se pudo verificar orientación: {exc}\n")
        return []


def _registrar_giro_aplicado(manifiesto, fila: dict, giro, progress_callback) -> None:
    """Anota `giro_aplicado` del TIFF YA PUBLICADO (ruta final de la fila, tal cual está
    en el manifiesto). Sin TIFF en la fila o sin ángulo conocido no hay nada que anotar.
    Un fallo real se avisa, sin cortar la fila."""
    ruta = fila.get("ruta_salida_tiff")
    if not ruta or giro is None:
        return
    try:
        if manifiesto.registrar_giro_aplicado(ruta, int(giro)) <= 0:
            progress_callback.emit(
                f"\nAVISO: giro_aplicado={giro} de {ruta} no registrado: el manifiesto no conoce ese TIFF.\n")
    except Exception as exc:  # noqa: BLE001 — telemetría del giro: se ve, no tumba la fila
        progress_callback.emit(f"\nAVISO: no se pudo anotar el giro de {ruta} en el manifiesto: {exc}\n")


def _procesos_exif() -> int:
    """Nº de exiftool simultáneos para copiar los metadatos a los TIFF. Tope 4:
    además de CPU, cada proceso reescribe TIFFs en el disco de destino, y en un
    HDD más escritores a la vez solo añaden seeks. `ATOM_EXIF_WORKERS` lo fuerza
    (1 = el comportamiento en serie de antes)."""
    forzado = int(os.environ.get("ATOM_EXIF_WORKERS", "0") or 0)
    if forzado > 0:
        return forzado
    return max(1, min(4, utils.cpus_efectivas()))


def _vetar_sobrescrituras(manifiesto, filas: list[dict], progress_callback) -> list[dict]:
    """Red final: NUNCA pisar un fichero ya organizado que el manifiesto
    atribuye a OTRA imagen (otra clave). Para cada fila pendiente, si alguna
    de sus rutas de salida existe en disco y pertenece a otra clave, la fila
    se marca fallida con un mensaje claro y no se escribe. La reescritura de
    la MISMA clave (fila reabierta) sí puede sobrescribir.

    Se comprueba en el proceso padre justo antes de despachar el trabajo (los
    workers no tienen el manifiesto). Devuelve las filas que sí se pueden
    escribir."""
    if not filas:
        return filas
    propietarios = manifiesto.rutas_salida_por_clave()
    libres: list[dict] = []
    vetadas = 0
    destinos_vetados: set[str] = set()
    for fila in filas:
        conflicto = None
        for ruta in (fila["ruta_salida_original"], fila.get("ruta_salida_crop"),
                     fila.get("ruta_salida_tiff")):
            if not ruta:
                continue
            otros = propietarios.get(ruta.casefold(), set()) - {fila.get("clave")}
            if otros and almacen_mod.existe_ruta(ruta):
                conflicto = ruta
                break
        if conflicto is None:
            libres.append(fila)
            continue
        manifiesto.marcar_fallida(
            fila["id"],
            f"No se sobrescribe {conflicto}: ya existe y pertenece a otra imagen "
            f"del manifiesto (clave distinta de {fila.get('clave')}).")
        vetadas += 1
        destinos_vetados.add(conflicto.casefold())
    if vetadas:
        # Unidad única de la categoría `colision_destino` (ver atom_core.avisos): DESTINOS.
        progress_callback.emit(
            f"\n[colisión] {len(destinos_vetados)} destino(s) ya ocupados por otra imagen: "
            f"{vetadas} imagen(es) NO se escribieron para no "
            "sobrescribir un fichero ya organizado de otra imagen.\n")
    return libres


def _motivo_jpeg_truncado(ruta: str) -> "str | None":
    """None si la cola del JPG `ruta` (local) es plausible; si no, el motivo.
    Lee los últimos 4096 B con seek: menos de los esperados = origen
    incompleto (DriveFS); si no, `lectura_segura.jpeg_cola_valida`. Un error
    de E/S también es motivo."""
    try:
        with open(ruta, "rb") as f:
            tamano = os.fstat(f.fileno()).st_size
            ini = max(0, tamano - lectura_segura.VENTANA_COLA_JPEG)
            f.seek(ini)
            ventana = f.read(lectura_segura.VENTANA_COLA_JPEG)
    except Exception as exc:  # noqa: BLE001 — E/S: va a fallida con motivo
        return f"No se pudo leer la cola del JPEG de origen ({type(exc).__name__}: {exc})"
    if len(ventana) < tamano - ini:
        return ("origen incompleto en Drive: {0} de {1} bytes servidos"
                .format(ini + len(ventana), tamano))
    if lectura_segura.jpeg_cola_valida(ventana):
        return None
    # Cola sospechosa: el criterio real es EOI por segmentos + decode completo (un
    # DJI bueno puede llevar relleno o payload >64 KiB tras el EOI). Solo se paga en el caso raro.
    try:
        with open(ruta, "rb") as f:
            datos = f.read()
    except Exception as exc:  # noqa: BLE001
        return f"No se pudo leer el JPEG de origen ({type(exc).__name__}: {exc})"
    if lectura_segura.jpeg_valido(datos):
        return None
    return "JPEG truncado en origen (cola a ceros/sin EOI y decode falla)"


TIMEOUT_LECTURA_JPEG_S = 30.0
MOTIVO_TIMEOUT_LECTURA = "timeout lectura"


def _validar_jpeg_origen(manifiesto, filas: list[dict], progress_callback) -> list[dict]:
    """Validación previa (proceso padre, antes del pool) de los JPG/JPEG
    pendientes: los truncados en origen se marcan fallidos (los recoge
    "Reintentar fallidas" si el origen se repara) y no llegan al pool. Solo
    rutas locales. Lecturas de 4 KB en hilos (el origen suele ser Drive)."""
    objetivo = [f for f in filas
                if os.path.splitext(f["ruta_origen"])[1].lower() in (".jpg", ".jpeg")
                and not almacen_mod.es_uri_gcs(f["ruta_origen"])]
    if not objetivo:
        return filas
    def _motivo_fila(f):
        if cancelacion.cancelado():
            return None  # se salta: tras la pasada se sale por cancelación
        if f.get("jpeg_sin_eoi") == 0:
            # El índice (única fase que lee y decide) ya vio EOI útil en la cola: se
            # salta SOLO la relectura de cola. La comprobación de tamaño (stat actual vs
            # indexado) se mantiene siempre: si difiere o no hay tamaño indexado, se
            # revalida como antes.
            try:
                tamano_actual = os.stat(f["ruta_origen"]).st_size
            except OSError as exc:
                return f"No se pudo leer la cola del JPEG de origen ({type(exc).__name__}: {exc})"
            if tamano_actual > 0 and tamano_actual == (f.get("bytes_origen") or 0):
                return None
        return _motivo_jpeg_truncado(f["ruta_origen"])

    # `_ejecutar_con_limite` (indice.py) sale con RunCancelado si se cancela y
    # marca _VENCIDO al fichero que no responde en `TIMEOUT_LECTURA_JPEG_S`.
    motivos = indice_mod._ejecutar_con_limite(
        objetivo, _motivo_fila, 8, TIMEOUT_LECTURA_JPEG_S, None, TIMEOUT_LECTURA_JPEG_S)
    if cancelacion.cancelado():
        raise cancelacion.RunCancelado()
    motivos = [MOTIVO_TIMEOUT_LECTURA if m is indice_mod._VENCIDO else m for m in motivos]
    malas = {f["id"]: m for f, m in zip(objetivo, motivos) if m}
    if not malas:
        return filas
    for fila_id, motivo in malas.items():
        manifiesto.marcar_fallida(fila_id, motivo)
    progress_callback.emit(
        f"\n[AVISO] {len(malas)} JPEG(s) RGB rechazados antes de procesar: "
        "truncados o ilegibles en origen (cola a ceros/sin EOI).\n")
    return [f for f in filas if f["id"] not in malas]


def _reportar_colisiones_destino(manifiesto, progress_callback) -> None:
    """Avisa (SOLO avisa -- no cambia nada de lo que ya se escribe) cuando
    dos o más imágenes de origen distinto comparten `ruta_salida_original`.

    `os.replace` (más abajo, en `_escribir_salidas_de_fila` y en
    `_convertir_una_termica`) es atómico pero silencioso: la segunda imagen
    pisa a la primera sin error, y el fichero perdido no deja ningún rastro
    salvo esta comprobación contra el manifiesto. Se lanza UNA vez, al cerrar
    la fase de térmicas (la última antes del cierre del organizado), sobre el
    manifiesto completo -- no depende de cuántas filas de térmica haya, así
    que corre igual en un run puramente RGB.
    """
    colisiones = manifiesto.colisiones_ruta_salida_original()
    if not colisiones:
        return
    total_colisiones = len(colisiones)
    destinos = [fila["ruta_salida_original"] for fila in colisiones]
    listado = ", ".join(destinos[:10])
    if total_colisiones > 10:
        listado += f", … ({total_colisiones - 10} más)"
    progress_callback.emit(
        f"\n[colisión] {total_colisiones} destino(s) recibieron imágenes de "
        f"MÁS de un origen distinto; solo queda escrita la última que llegó, "
        f"el resto se perdió en silencio: {listado}\n"
    )


def _aplicar_termicas_impl(manifiesto, cfg, pipeline, progress_callback, progress_bar,
                     progress_summarize, controlador=None,
                     contador_rotacion: "_ContadorRotacion | None" = None) -> dict:
    """Recorre el manifiesto y escribe las salidas de térmica pendientes.

    Por cada fila: convierte el JPG a TIFF (`pipeline.convert_dji_image_to_tif`,
    una instancia de `pipeline.SplitImages`), lo gira con el MISMO ángulo que
    su RGB hermana del mismo vuelo (`fila["angulo_giro"]` — invariante nº1:
    un TIFF y su JPG nunca pueden divergir de orientación) y copia el JPG de
    origen a su carpeta final. Todo parte de UNA copia local del R-JPEG y los
    metadatos EXIF se copian en el staging local (pool `_PoolExiftool`,
    exiftool -stay_open) ANTES de publicar: el destino se escribe una vez y no
    hay segunda pasada. Un fallo de EXIF deja la fila fallida (por imagen) y
    el TIFF sin publicar.

    Reanudable igual que `aplicar_rgb`: solo toca filas 'pendiente' de tipo
    'TERMICA'. Sin `controlador` la conversión corre secuencial en el
    proceso actual (el camino de los tests); con `controlador` va a un
    `ThreadPoolExecutor` (espera a procesos externos, no CPU del intérprete)
    con el aforo en vuelo siguiendo a `controlador.trabajadores`, mismo
    mecanismo (`_AforoDinamico`) que usa `aplicar_rgb`.

    Returns:
    --------
    dict con "hecho" y "fallido": cuántas filas de térmica acabaron en cada
    estado en esta pasada.
    """
    progress_summarize.emit("---> SUBPROCESO: Conversión térmica")

    # Chequeo de colisiones de destino sobre el manifiesto COMPLETO (todas
    # las filas ya están insertadas por el índice antes de que arranque
    # ningún apply): se hace aquí, y no en `aplicar_rgb`, porque esta es la
    # última fase de escritura antes del cierre -- corre siempre, aunque no
    # haya ninguna térmica pendiente en esta pasada.
    _reportar_colisiones_destino(manifiesto, progress_callback)

    filas = [dict(fila) for fila in manifiesto.pendientes(origen=getattr(cfg, "input_folder", None))
             if fila["tipo"] == "TERMICA"]
    antes_del_veto = len(filas)
    filas = _vetar_sobrescrituras(manifiesto, filas, progress_callback)
    # Las vetadas ya quedaron 'fallido' en el manifiesto: cuentan como fallidas.
    resultado = {"hecho": 0, "fallido": antes_del_veto - len(filas)}
    total = len(filas)
    if total == 0:
        return resultado

    if contador_rotacion is None:
        contador_rotacion = _ContadorRotacion()

    exiftool_exe = external_tools.resource_path("programas_externos", "exiftool.exe")
    dji_utility = external_tools.dji_utility_path()

    staging_raiz = tempfile.mkdtemp(prefix="apply_termicas_")
    pool_exif = None
    try:
        # EXIF: pool de exiftool -stay_open compartido por los hilos; se aplica en
        # el staging local ANTES de publicar (ver `_convertir_una_termica`), así
        # que no hay segunda pasada sobre el destino.
        pool_exif = _PoolExiftool(exiftool_exe, _procesos_exif())
        # Mitigación de huérfanos: si el proceso sale sin pasar por el finally.
        atexit.register(pool_exif.cerrar)
        # Velocidad/ETA de la conversión (el paso caro: dji_irp + copia). El
        # EXIF del pool `_PoolExiftool` va aparte y no lleva medidor propio:
        # su coste no se refleja bien como "img/s".
        medidor_velocidad = _MedidorVelocidad()
        completadas = {"n": 0}
        # `_procesar_una` corre desde varios hilos a la vez (camino paralelo):
        # `resultado["fallido"]`, `completadas["n"]` y `convertidas` son estado
        # compartido y se tocan bajo lock. Sin él, dos hilos que terminan a la
        # vez pierden un incremento y el recuento final no cuadra con el
        # manifiesto (y `cierre.verificar` reporta un desajuste inexistente).
        lock_contadores = threading.Lock()

        # Rust sin módulo válido: aborta la fase entera (no es fallo
        # de una fila). En el camino paralelo `wait` no relanza, así que se guarda
        # aquí y se relanza tras esperar los futuros.
        rust_fatal: list = []

        def _procesar_una(fila: dict) -> None:
            if pool_exif.fatal or rust_fatal:
                return  # fase abortada: la fila queda sin tocar (se reintenta en otro run)
            if cancelacion.cancelado():
                return  # cancelada antes de empezar: queda 'pendiente'
            contador_rotacion.registrar(fila["angulo_giro"] or 0)
            try:
                giro_conv = _convertir_una_termica(
                    fila, cfg, pipeline, exiftool_exe, dji_utility,
                    progress_callback, progress_bar, staging_raiz,
                    copiar_exif=pool_exif.copiar)
                _registrar_giro_aplicado(manifiesto, fila, giro_conv, progress_callback)
                piezas = [
                    f"{fila['ruta_salida_original']}:{_tamano_ruta(fila['ruta_salida_original'])}",
                ]
                if fila["ruta_salida_tiff"]:
                    piezas.append(
                        f"{fila['ruta_salida_tiff']}:{_tamano_ruta(fila['ruta_salida_tiff'])}"
                    )
                manifiesto.marcar_hecha(fila["id"], "; ".join(piezas))
            except ExiftoolNoDisponible:
                return  # fallo masivo: no marcar fallida cada fila; se aborta al final
            except rust_bridge.RustNoDisponible as exc:
                rust_fatal.append(exc)
                raise  # instalación, no fila: sin marcar fallida ni retroceso a Python
            except Exception as exc:
                manifiesto.marcar_fallida(fila["id"], str(exc))
                with lock_contadores:
                    resultado["fallido"] += 1
            else:
                with lock_contadores:
                    resultado["hecho"] += 1
                medidor_velocidad.registrar()  # img/s y ETA solo con filas `hecho`
            with lock_contadores:
                completadas["n"] += 1
                hechas = completadas["n"]
                fallidas_fase = resultado["fallido"]
            if hechas % _EMITIR_STATS_CADA == 0 or hechas == total:
                _emitir_stats_apply(progress_callback, "Conversión térmica",
                                   hechas, total, rgb=0,
                                   termica=hechas, medidor=medidor_velocidad,
                                   contador_rotacion=contador_rotacion,
                                   fallidas=fallidas_fase)
            if controlador is not None:
                controlador.registrar(mb=_mb_de_fila(fila))
                controlador.revisar()

        if controlador is None:
            for indice, fila in enumerate(filas, start=1):
                cancelacion.comprobar()
                _procesar_una(fila)
                progress_bar.emit(int(indice / total * 100))
        else:
            # --- Camino paralelo: threads, no procesos (ver docstring) -----
            aforo = _AforoDinamico(controlador.trabajadores)
            lock_progreso = threading.Lock()
            estado_progreso = {"completadas": 0}
            emisor = _EmisorProgreso(progress_bar)
            progress_callback.emit(
                f"\n[paralelismo] Conversión térmica: {controlador.trabajadores} hilo(s) "
                f"en vuelo (máximo {controlador.maximo}), {total} imagen(es).\n"
            )

            def _con_aforo(fila: dict) -> None:
                try:
                    _procesar_una(fila)
                finally:
                    try:
                        aforo.ajustar(controlador.trabajadores)
                    finally:
                        aforo.liberar()
                    with lock_progreso:
                        estado_progreso["completadas"] += 1
                        emisor.emit(int(estado_progreso["completadas"] / total * 100))

            with ThreadPoolExecutor(max_workers=controlador.maximo) as executor:
                futuros = []
                for fila in filas:
                    if cancelacion.cancelado():
                        break
                    if not aforo.adquirir():  # cancelado esperando aforo (sin permiso)
                        break
                    if cancelacion.cancelado():
                        aforo.liberar()
                        break
                    try:
                        futuros.append(executor.submit(_con_aforo, fila))
                    except Exception as exc:
                        # Sin futuro nadie llamará a `_con_aforo`: cerrar la
                        # fila y devolver el permiso aquí (ver `aplicar_rgb`).
                        manifiesto.marcar_fallida(fila["id"], str(exc))
                        with lock_contadores:
                            resultado["fallido"] += 1
                        aforo.liberar()
                        continue
                _esperar_futuros(futuros)
            if rust_fatal:
                raise rust_fatal[0]

            # La conversión es el grueso de la fase; el EXIF (pool exiftool) no
            # pasa por el aforo, así que este resumen mide la parte paralelizada.
            _emitir_resumen_fase(progress_callback, "Conversión térmica", "hilo(s)",
                                 total, aforo.resumen(controlador.maximo),
                                 hechas=resultado["hecho"])

        cancelacion.comprobar()  # tras terminar las filas en vuelo
        if pool_exif.fatal:
            raise ExiftoolNoDisponible(
                "Fase térmica abortada: {0} Las filas no procesadas siguen pendientes; "
                "revisa la instalación de exiftool y reintenta.".format(pool_exif.fatal))
        # Guard: ninguna térmica con vuelo asignado puede salir de la fase sin
        # procesar (sin girar). Un `return` temprano en `_procesar_una` o una
        # fase cortada dejaban estas filas 'pendiente' y acababan en SIN_ORDENAR
        # (incidente WILLKA 2026-10-07). Es ERROR bloqueante, no aviso.
        sin_procesar = [
            fila for fila in manifiesto.todas()
            if fila["tipo"] == "TERMICA" and fila["estado"] in ("pendiente", "en_curso")
            and not fila["unassigned"] and fila["pb"] and fila["vuelo"]
            and _fila_del_origen(fila, getattr(cfg, "input_folder", None))]
        if sin_procesar:
            msg = (f"Fase térmica incompleta: {len(sin_procesar)} térmica(s) con vuelo "
                   f"asignado NO se han procesado (ni giradas ni convertidas). "
                   f"Ejemplo: {sin_procesar[0]['ruta_origen']}")
            progress_callback.emit("ERROR: " + msg + "\n")
            raise RuntimeError(msg)
        _mal = _verificar_orientacion_tiff_seguro(manifiesto, cfg, progress_callback, progress_summarize)
        if _mal:  # solo con incidencia: el resultado limpio sigue siendo {hecho, fallido}
            resultado["tiff_no_verticales"] = _mal
    finally:
        # Fin de la fase térmica: cierra los workers persistentes del SDK DJI si se
        # usaron (no-op en Windows/x86 o con ATOM_DJI_PERSISTENT=0).
        dji_worker_pool.shutdown()
        if pool_exif is not None:
            pool_exif.cerrar()
            atexit.unregister(pool_exif.cerrar)
        shutil.rmtree(staging_raiz, ignore_errors=True)

    return resultado


def emitir_errores_fase(manifiesto, cfg, progress_callback, fase: str, slug: str,
                        tipos, ejecucion_id: int | None = None, cierre: bool = False,
                        n_extra: int = 0, detalle_errores=None,
                        detalle_avisos=None) -> dict:
    """Cierre de fase: lee del manifiesto cuántas imágenes de `tipos` fallaron
    (solo las de `ejecucion_id` si se da: nada de arrastrar tandas previas ni
    otros shards), escribe `<destino>/LOGS/ERRORES_<slug>.csv` (ruta, motivo) si
    hay fallos y emite el marcador `STATS_ERRORES_PREFIX`. Siempre emite (también
    con 0 fallos), para que quien escucha tenga n_total/n_hechas de la fase.

    `cierre=True` (marcador del cierre global, `tipos=None` = cualquier tipo): no
    escribe CSV ni log, va con `"cierre": true` y n_total/n_hechas a 0, para que
    el run fuerce 'errors' sin duplicar lo ya contado por RGB/TERMICA.

    Un fallo al escribir el CSV NO se traga: va en `csv_error` del marcador y
    en una línea de ERROR del log."""
    conteo = manifiesto.conteo_por_tipos(tipos, ejecucion_id)
    n_total = sum(conteo.values())
    n_fallos = conteo.get("fallido", 0)
    n_fallos_reales = n_fallos
    payload = {"fase": fase, "n_fallos": n_fallos_reales + (n_extra if cierre else 0),
               "n_total": 0 if cierre else n_total,
               "n_hechas": 0 if cierre else conteo.get("hecho", 0), "rutas": [],
               "rutas_truncadas": False, "csv": None}
    if cierre:
        payload["cierre"] = True
        payload["detalle_errores"] = [str(x) for x in (detalle_errores or [])][:10]
        payload["detalle_avisos"] = [str(x) for x in (detalle_avisos or [])][:10]
        # Totales reales (el detalle va truncado a 10): para el "+N mas" de la UI.
        payload["n_detalle_errores"] = len(detalle_errores or [])
        payload["n_detalle_avisos"] = len(detalle_avisos or [])
    if n_fallos_reales > 0:
        fallidas = manifiesto.fallidas_por_tipos(tipos, ejecucion_id)
        payload["rutas"] = [ruta for ruta, _m in fallidas[:MAX_RUTAS_MARCADOR]]
        payload["rutas_truncadas"] = len(fallidas) > MAX_RUTAS_MARCADOR
        if not cierre:
            try:
                carpeta = almacen_mod.unir(cfg.output_folder, NOMBRE_CARPETA_LOGS_APPLY)
                ruta_csv = almacen_mod.unir(carpeta, f"ERRORES_{slug}.csv")
                if _es_gcs(ruta_csv):
                    # Se escribe en un temporal local y se publica en el bucket.
                    descriptor, ruta_local = tempfile.mkstemp(suffix=".csv")
                    os.close(descriptor)
                else:
                    os.makedirs(carpeta, exist_ok=True)
                    ruta_local = ruta_csv
                try:
                    with open(ruta_local, "w", newline="", encoding="utf-8-sig") as fh:
                        escritor = csv.writer(fh)
                        escritor.writerow(["ruta", "motivo"])
                        escritor.writerows(fallidas)
                    if ruta_local != ruta_csv:
                        almacen_mod.publicar_en(ruta_local, ruta_csv)
                finally:
                    if ruta_local != ruta_csv and os.path.exists(ruta_local):
                        os.remove(ruta_local)
                payload["csv"] = ruta_csv
            except Exception as exc:  # noqa: BLE001 — visible, no silencioso
                payload["csv_error"] = f"{type(exc).__name__}: {exc}"
                progress_callback.emit(
                    f"\nERROR no se pudo escribir ERRORES_{slug}.csv: {exc}\n")
            progress_callback.emit(
                f"\nERROR {fase}: {n_fallos} de {n_total} imagen(es) fallaron."
                + (f" Lista: {payload['csv']}" if payload["csv"] else "") + "\n")
    progress_callback.emit(STATS_ERRORES_PREFIX + json.dumps(payload))
    return payload


def _con_marcador(impl, fase, slug, tipos, manifiesto, cfg, progress_callback, args, kwargs):
    """Ejecuta `impl` y emite SIEMPRE el marcador + CSV en un `finally`, también
    si revienta o se cancela. Un fallo al emitir no tapa la excepción original."""
    ejecucion_id = kwargs.pop("ejecucion_id", None)
    try:
        return impl(*args, **kwargs)
    finally:
        try:
            emitir_errores_fase(manifiesto, cfg, progress_callback, fase, slug, tipos,
                                ejecucion_id=ejecucion_id)
        except Exception as exc:  # noqa: BLE001 — visible, sin tapar la excepción original
            try:
                progress_callback.emit(
                    f"\nERROR no se pudo emitir el marcador de errores de {fase}: {exc}\n")
            except Exception:  # noqa: BLE001
                pass


def _fila_del_origen(fila, origen) -> bool:
    """Destino acumulado: ¿la fila cuelga del origen del run? Sin origen, todas."""
    from atom_core.manifiesto import ruta_bajo_origen
    origen = str(origen or "").strip()
    return (not origen) or ruta_bajo_origen(fila["ruta_origen"], origen)


def aplicar_rgb(manifiesto, cfg, pipeline_mod, progress_callback, progress_bar,
                progress_summarize, *args, **kwargs) -> dict:
    """`_aplicar_rgb_impl` + marcador de errores de fase (ver `emitir_errores_fase`).
    Acepta `ejecucion_id=` para limitar el marcador a las filas de este run."""
    return _con_marcador(
        _aplicar_rgb_impl, "Imágenes RGB", "RGB", indice_mod.TIPOS_RGB, manifiesto, cfg,
        progress_callback,
        (manifiesto, cfg, pipeline_mod, progress_callback, progress_bar, progress_summarize)
        + args, kwargs)


def aplicar_termicas(manifiesto, cfg, pipeline, progress_callback, progress_bar,
                     progress_summarize, *args, **kwargs) -> dict:
    """`_aplicar_termicas_impl` + marcador de errores de fase."""
    return _con_marcador(
        _aplicar_termicas_impl, "Conversión térmica", "TERMICA", frozenset({"TERMICA"}),
        manifiesto, cfg, progress_callback,
        (manifiesto, cfg, pipeline, progress_callback, progress_bar, progress_summarize)
        + args, kwargs)
