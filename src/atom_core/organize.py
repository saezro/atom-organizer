"""Dispatcher headless del pipeline de ATOM Organizer (sin Qt).

`run_task(task, params, emit, advanced=None)` construye la sub-config del task y
ejecuta la orquestación REAL del pipeline (`atom_core.phases`, el mismo módulo
del que hereda la GUI Qt) sobre un host propio. No duplica ni diverge del
pipeline. El único acoplamiento Qt del pipeline son los callbacks de progreso
(solo usan `.emit()`), sustituidos aquí por shims Python que reenvían a
`emit(kind, payload)`.

Contrato de `emit`:
  emit('log', str) · emit('summary', str) · emit('progress', int)
  emit('plant', str) · emit('plan', list[str]) · emit('phase', dict)
  emit('stats', dict) · emit('done', None) · emit('error', str)

Eventos del modal de progreso por fases:
  'plant' -> nombre de planta derivado (título del modal).
  'plan'  -> lista ordenada de fases activas según la cfg (checklist inicial).
  'phase' -> {index, total, name}: fase que arranca (1-based). Se detecta
             interceptando el prefijo '---> SUBPROCESO:' del canal summary.
  'stats' -> tres orígenes distintos, todos bajo la misma clave de evento
             (ver LEDGER-metricas-progreso.md, "no se crean tipos nuevos"):
               1. `atom_core.progress_stats.StatsTracker` (motor viejo, texto
                  parseado de pipeline.py): imágenes analizadas/anunciadas,
                  reparto RGB vs térmica, rotaciones 270/90/sin rotar.
               2. Desglose del índice del motor plan-apply
                  (`atom_core.indice.construir_indice`), interceptando el
                  prefijo `STATS_INDICE_PREFIX` en el canal summary:
                  {fase, total, rgb, termica, rgb_extra, sin_asignar,
                  sin_timestamp, vuelos}.
               3. Velocidad/ETA del apply del motor plan-apply
                  (`atom_core.apply.aplicar_rgb`/`aplicar_termicas`),
                  interceptando el prefijo `STATS_APPLY_PREFIX` en el canal
                  log: {fase, done, total, rgb, termica, img_por_segundo,
                  eta_segundos}.

Tasks soportados (== los de `run_thread` en gui.py):
  split_images, gen_meta_location, compress_image, gen_thumbnails,
  rename_images, do_extraction, gen_struct, rgb_aerotools,
  gen_thumbnails_aerotools, manual_geotagging, convert_to_tif,
  rgb_cropping, tif_rotating.
"""
from __future__ import annotations

import dataclasses
import json
import os
import threading
import re
import sys
import time
import traceback
import typing
from datetime import datetime
from dataclasses import replace
from typing import Callable, Optional

import external_tools as config
import exif as meta_location
import pipeline
import utils
from atom_core import cancelacion
from atom_core import revision_indice
from atom_core.avisos import Recolector as RecolectorAvisos
from atom_core import camara_rgb as camara_rgb_mod
from atom_core.apply import (STATS_APPLY_PREFIX, STATS_ERRORES_PREFIX,
                             STATS_TIFF_NO_VERT_PREFIX, limpiar_parciales_huerfanos)
from atom_core.indice import STATS_INDICE_PREFIX
from atom_core.progress_stats import StatsTracker
from atom_core.medicion_recursos import MedidorRecursos
from atom_core.paralelismo import set_sink_progreso
from atom_core.diagnostico_maquina import (
    olvidar_tipo_disco_origen,
    registrar_tipo_disco_origen,
    sonda_inicial,
)
from atom_core.phases import PipelinePhasesMixin
from atom_core.sharding import ETAPAS, FASES, FASES_MAPREDUCE, FASES_REPARTIBLES, normalizar_shard
from atom_core import lock_destino
from atom_core import simulacion
from atom_core.manifiesto import Manifiesto, NOMBRE_CARPETA_MANIFIESTO, destino_organizado, fallidas_reintentables
from utils import (
    ROTATION_MIN_AGREEMENT_PCT,
    ROTATION_YAW_MARGIN,
    ROTATION_YAW_MARGIN_MAX,
    TIF_ROTATION_INTENT_KEY,
    CompressRgbsConfig,
    ConvertToTifConfig,
    ExtractionConfig,
    GenMetaLocationConfig,
    GenStructFolderConfig,
    GenThumbnailsConfig,
    ManualGeotaggingConfig,
    OrganizerLogger,
    RenameImagesConfig,
    RgbAerotoolsConfig,
    RgbCroppingConfig,
    SplitImagesConfig,
    TifRotatingConfig,
    resolve_tif_rotation_intent,
)

EmitFn = Callable[[str, object], None]


class _Signal:
    """Sustituto Qt-free de un Signal: el pipeline solo llama `.emit(x)`."""

    def __init__(self, on_emit: Callable[[object], None]) -> None:
        self._on_emit = on_emit

    def emit(self, value: object) -> None:
        self._on_emit(value)


class _LogStub:
    """Reemplaza `new_log_gui` (LogWindow, Qt). Replica el efecto útil de
    `enable_process()`: rearmar a False el stop cooperativo de los objetos."""

    def __init__(self, objs) -> None:
        self._objs = objs

    def set_obj(self, obj) -> None:  # noqa: D401 — compat con prepare_log
        pass

    def enable_process(self) -> None:
        for obj in self._objs:
            if hasattr(obj, "set_stop"):
                obj.set_stop(False)


class HeadlessHost(PipelinePhasesMixin):
    """Host con los objetos de negocio que las fases del pipeline esperan.

    Las fases (`split_images`, `do_convert_to_tif`, …) se HEREDAN de
    `atom_core.phases`, el mismo módulo del que las hereda `gui.MainWindow`:
    una sola definición para las dos rutas. Antes se rebindaban a mano una a una
    desde `MainWindow`, lo que arrastraba PySide6 a la imagen de servidor y
    dejaba fuera cualquier método que se olvidara en la lista (pasó con
    `_resolve_dron_selector`: AttributeError en cuanto se activaba el TIF)."""

    def __init__(self) -> None:
        log = OrganizerLogger(
            name="Organizer",
            max_bytes=50 * 1024 * 1024,
            backup_count=7,
            create_file_handler=False,
        )
        # Sin handler de fichero, el logger es un agujero negro: el único handler que
        # tiene es el QueueHandler, y el QueueListener que vacía esa cola solo arranca
        # desde set_handlers(). Resultado en el producto real (webview, .exe sin
        # consola): TODOS los organizer_logger.logger.error() del pipeline se quedaban
        # en una queue.Queue(-1) que nadie consume -> ni llegan a disco ni a consola, y
        # además se acumulan en memoria durante toda la corrida. Por eso los diagnósticos
        # que se escriben ahí (p. ej. el código de salida del conversor DJI) no aparecían
        # en ningún log que pedirle al usuario.
        #
        # Se crea en user_log_dir() -- la MISMA carpeta que ya usa el tee de run_task, que
        # se sabe escribible -- y no el literal "Logs" relativo al CWD, que es lo que en su
        # día reventaba con PermissionError. Si aun así falla, se sigue sin fichero: un
        # logger mudo es malo, pero no debe impedir la corrida.
        try:
            # El StreamHandler que OrganizerLogger crea siempre apunta a sys.stderr, que
            # en un .exe congelado sin consola es None. Dejarlo activo cambiaría un logger
            # mudo por uno que revienta en cada emit(), así que se retira antes de arrancar
            # el listener: en ese entorno no hay consola a la que escribir de todas formas.
            if getattr(sys, "stderr", None) is None and hasattr(log, "console_handler"):
                del log.console_handler
            log.create_file_handler()
            log.set_formatter()
            log.set_handlers()  # fija niveles y arranca el QueueListener
        except Exception:
            pass
        self.organizer_logger_obj = log
        self.compress_image_obj = pipeline.CompressImage(log)
        self.meta_location_obj = meta_location.MetaLocation(log)
        self.split_images_obj = pipeline.SplitImages(log)
        self.gen_struct_folder_obj = pipeline.GenStructFolder(log)
        self.utils_obj = utils.Utils(log)
        self.extraction_obj = pipeline.Extraction(log)
        self.config_obj = config.ReadLoadConfig()
        # La GUI carga Config.ini en MainWindow.__init__ (gui.py:657); el host
        # headless debe hacer lo MISMO o `percentage_by_models` queda {} y el
        # recorte RGB revienta con KeyError sobre el modelo del dron (p.ej.
        # 'M4T') en pipeline.get_percentage_by_model. Mismo path que la GUI.
        self.config_obj.load_new_config(config._user_config_path())
        self.rgb_processing_obj = pipeline.RGBProcessing(log)
        self.rgb_cropping_obj = pipeline.RGBCropping(log)
        self.new_log_gui = _LogStub(
            [
                self.compress_image_obj,
                self.meta_location_obj,
                self.split_images_obj,
                self.gen_struct_folder_obj,
                self.extraction_obj,
                self.rgb_processing_obj,
                self.rgb_cropping_obj,
            ]
        )


# ---- construcción de configs -------------------------------------------------

def _coerce(value, annotation):
    if value is None:
        return None
    if annotation is bool:
        return bool(value)
    if annotation is int:
        return int(value)
    if annotation is float:
        return float(str(value).replace(",", "."))
    if annotation is str:
        return str(value)
    return value


def _type_default(annotation):
    return {bool: False, int: 0, float: 0.0, str: ""}.get(annotation, None)


def _build_generic(config_cls, params: dict):
    """Construye un dataclass de config desde `params`, keyeado por nombre de
    campo. Los campos ausentes toman el default por tipo (str="", int=0,
    float=0.0, bool=False). La pantalla React envía los campos que el usuario
    rellena con el MISMO nombre que el field del dataclass."""
    hints = typing.get_type_hints(config_cls)
    kwargs = {}
    for f in dataclasses.fields(config_cls):
        ann = hints.get(f.name, str)
        if f.name in params:
            kwargs[f.name] = _coerce(params[f.name], ann)
        elif f.default is not dataclasses.MISSING:
            # Campos con default propio (p.ej. `modo_destino`) NO deben caer al
            # default por tipo (str -> ""): un GenStructFolderConfig sin
            # `modo_destino` en params tiene que seguir siendo `sobrescribir`,
            # no una cadena vacia que luego revienta la validacion.
            kwargs[f.name] = f.default
        else:
            kwargs[f.name] = _type_default(ann)
    return config_cls(**kwargs)


def cfg_split_para_previo(params: dict, advanced: dict | None = None) -> SplitImagesConfig:
    """La `SplitImagesConfig` que tendría el run con `params` + panel avanzado `advanced`
    (mismos defaults y misma coerción por tipo que `run_task`), para lo que debe decidir igual
    que el índice antes de arrancar: sufijos T/RGB/RGB_Extra, desfase horario. No valida más."""
    cfg = _default_split_config(params)
    if advanced:
        hints = typing.get_type_hints(type(cfg))
        cfg = replace(cfg, **{k: _coerce(v, hints.get(k, str)) for k, v in advanced.items() if k in hints})
    return cfg


def _default_split_config(params: dict) -> SplitImagesConfig:
    """SplitImagesConfig con los defaults del .ui (Organizar completo recién
    abierto) + override de los 4 controles de la pantalla principal.
    `organize_images` sigue a la presencia de estadillo (== _run_main_organize)."""
    origen = (params.get("origen") or params.get("input_folder") or "").strip()
    destino = (params.get("destino") or params.get("output_folder") or "").strip()
    estad = (params.get("estadillo") or params.get("estad") or "").strip()
    rename = bool(params.get("rename", params.get("rename_images", True)))
    # Sufijo térmico: sin él (y sin sufijo RGB), la separación por sufijo NO
    # clasifica NINGUNA imagen -> se copian 0 fotos (bug histórico del default
    # vacío del .ui). Por defecto "_T" (convención DJI M3T/M30T/M4T): las _T van
    # a TÉRMICA y el resto a RGB. La pantalla simple lo expone editable; se puede
    # sobreescribir por Modo avanzado. Depende del dron -> el operador lo ajusta.
    thermo = params.get("thermo_suffix", params.get("end_thermo_files"))
    thermo = "_T" if thermo is None else str(thermo).strip()

    # Parámetros radiométricos de la conversión a TIF térmica. El DJI SDK exige
    # rangos válidos (emissivity [0.10~1.00], humidity [20~100]); un 0.0 hace fallar
    # dirp_set_measurement_params en CADA imagen. Defaults de inspección estándar
    # (emisividad 0.95, humedad 70%, rango de temperatura AUTO); se leen de `params`
    # si la pantalla los envía, cayendo al default si vienen ausentes o fuera de rango.
    def _pos_float(value, default):
        try:
            value = float(str(value).replace(",", "."))
        except (TypeError, ValueError):
            return default
        return value if value > 0 else default
    tif_emissivity = _pos_float(params.get("convert_to_tif_emissivity", params.get("emissivity")), 0.95)
    tif_humidity = _pos_float(params.get("convert_to_tif_humidity", params.get("humidity")), 70.0)
    tif_temp_auto = 1 if bool(params.get("convert_to_tif_temp_auto", params.get("temp_auto", True))) else 0

    # Orientación de la planta de la inspección elegida ("Horizontal" nunca
    # gira, ver `atom_core.indice._consenso_de_angulo_por_vuelo`). Vacío si
    # no llega -inspección sin elegir, o la Suite todavía sin el campo-.
    orientacion = str(params.get("orientacion") or "").strip()

    modo_destino = str(params.get("modo_destino") or utils.MODO_SOBRESCRIBIR).strip()
    if modo_destino not in utils.MODOS_DESTINO:
        # Fallar aqui y no mas abajo: un modo mal escrito que se degradase en
        # silencio a `unico` volveria a duplicar el destino entero, y eso solo
        # se ve horas despues contando objetos en el bucket.
        raise ValueError(f"modo_destino desconocido: {modo_destino!r}")

    # Cámara RGB a recortar si la tanda trae _W y _Z: arg del job/CLI > Config.ini > Z.
    # Inválida -> ValueError (nunca se corrige en silencio).
    camara_explicita = bool(params.get("camara_rgb"))
    if camara_explicita:
        camara_rgb = camara_rgb_mod.normalizar_camara(params["camara_rgb"])
    else:
        camara_rgb = config.load_config_or_default(config._user_config_path())["camara_rgb"]

    # Recorte: en la UI de escritorio llega por `advanced` (`replace(cfg, **coerced)`,
    # que pisa esto); aquí se respeta si llega en `params` (job/CLI). Sin ellos:
    # automático por tabla, como siempre.
    cropping_mode_auto = bool(params.get("cropping_mode_auto", True))
    crop_percentage = str(params.get("crop_percentage", "0"))

    return SplitImagesConfig(
        input_folder=origen, output_folder=destino,
        end_rgb_extra_files="", end_thermo_files=thermo, end_rgb_files="",
        estad=estad, choose_mode_size=False, max_size="0",
        compress_rgb=True, compress_level=40, rename_images=rename,
        mismatch_hours=0, mismatch_minutes=0, organize_images=bool(estad),
        cropping_rgb=True, cropping_mode_auto=cropping_mode_auto, crop_percentage=crop_percentage,
        gen_meta_location=True, gen_thumbnails=True, seconds_range=30.0,
        include_v=True, calculate_proyected_distance=False, flight_height=0.0,
        gen_thumbnails_rotate_90=False, gen_thumbnails_add_to_angle=ROTATION_YAW_MARGIN,
        gen_thumbnails_max_error=ROTATION_MIN_AGREEMENT_PCT, gen_thumbnails_subs_to_angle=ROTATION_YAW_MARGIN,
        choose_mode_auto=True, gen_thumbnails_rgb=True, gen_thumbnails_termica=True,
        # TIF: en Windows usa dji_irp.exe/exiftool.exe; en Linux usa libdirp.so
        # (DJI Thermal SDK v1.7) vía ctypes + exiftool del sistema (ver
        # pipeline._dji_measure_to_raw_linux). Gate por capacidad, no por SO:
        # dji_irp_thermal está disponible en {win, linux}.
        convert_to_tif=config.is_feature_available("dji_irp_thermal"), convert_to_tif_dron_selector="",
        convert_to_tif_emissivity=tif_emissivity, convert_to_tif_humidity=tif_humidity,
        convert_to_tif_temp_auto=tif_temp_auto, convert_to_tif_up_temperature=0.0,
        convert_to_tif_low_temperature=0.0, convert_to_tiff_rotate_90=False,
        convert_to_tiff_rotate_minus_90=False, convert_to_tiff_rotate_auto=True,
        convert_to_tif_solo_seleccion_atom=False,
        orientacion=orientacion,
        # OFF por defecto (3.4.9). En 3.4.8 se activó para poder ver la orientación del
        # .tiff, dando por hecho que se abría BLANCO: el fichero es float32 en °C (rango
        # real medido 27,3–70,9) y la convención para float es 0,0–1,0, así que satura.
        # Pero en el visor de Cas SÍ se ve en gris, luego el síntoma no existe y la
        # carpeta `Escala_de_grises/` sólo añadía un JPG por imagen a la salida. Se deja
        # como opción a un clic; el giro sigue siendo común al TIFF (`rotar_arrays_termicos`).
        convert_to_tif_create_gray_scale_images=False,
        modo_destino=modo_destino,
        camara_rgb=camara_rgb, camara_rgb_explicita=camara_explicita,
    )


# ---- fases del modal de progreso ---------------------------------------------
# Secuencia canónica de las 7 fases de `split_images` (mismo ORDEN en que
# gui.py emite `progress_summarize.emit("---> SUBPROCESO: ...")`). Cada entrada:
# (etapa a la que pertenece, condición sobre la cfg, nombre legible para el
# modal).
#
# Desde la Tarea 7 (motor índice -> manifiesto -> apply -> cierre,
# `atom_core.phases.organizar_plan_apply`) son SIEMPRE estas 4, SIEMPRE
# activas y en este orden — `organizar_plan_apply` no reparte por etapa
# (`split`/`struct`/`post` es sharding del motor VIEJO, `atom_core/sharding`;
# el motor nuevo no lo usa todavía). Los nombres tienen que coincidir letra a
# letra, con tilde, con los `progress_summarize.emit("---> SUBPROCESO: ...")`
# de `atom_core.indice.construir_indice`, `atom_core.apply.aplicar_rgb`,
# `atom_core.apply.aplicar_termicas` y `atom_core.phases.organizar_plan_apply`
# (este último para "Cierre", que no emite su propio módulo): si no coinciden,
# `MedidorRecursos.abrir_fase` sigue funcionando igualmente (no filtra por
# nombre), pero el modal mostraría un nombre de fase distinto al que de verdad
# corrió.
_SPLIT_PHASES = (
    ("split", lambda c: True, "Índice"),
    # Solo si la app armó la pausa de revisión (escritorio/kiosco/control remoto).
    ("split", lambda c: revision_indice.armada(), "Revisión del índice"),
    ("split", lambda c: True, "Imágenes RGB"),
    ("split", lambda c: True, "Conversión térmica"),
    ("split", lambda c: True, "Cierre"),
)

_PHASE_PREFIX = "---> SUBPROCESO:"


def _active_split_phases(cfg, etapa: str = "todo") -> list:
    """Nombres de las fases que realmente correrán, en orden, según los flags.

    Con una etapa distinta de `todo` se queda solo con las suyas: el modal y el
    contador `[fase i/N]` del CLI cuentan sobre esta lista, y si no se filtrara,
    una tarea de `--etapa post` diría «fase 1/6» mientras corre la cuarta."""
    return [name for et, cond, name in _SPLIT_PHASES
            if cond(cfg) and (etapa == "todo" or et == etapa)]


def _derive_plant(params: dict) -> str:
    """Nombre de planta para el título del modal. Orden de preferencia:
    1) `inspeccion`: el nombre legible de la inspección que el operador ya
       eligió en la pantalla de Trabajo (`elegida.etiqueta`/`prefijo`) — es lo
       que reconoce, y coincide con lo que va a subir/organizar. Se usa TAL
       CUAL (no es una ruta: no se le quita extensión ni se hace basename).
    2) ESTADILLO (basename sin extensión), decisión original de Cas
       (2026-07-22): sigue de respaldo para lanzamientos que no pasan por esa
       pantalla de inspección (p.ej. el modo kiosco).
    3) destino, si no hay ninguno de los dos anteriores."""
    inspeccion = (params.get("inspeccion") or "").strip()
    if inspeccion:
        return inspeccion
    estad = (params.get("estadillo") or params.get("estad") or "").strip()
    if estad:
        return os.path.splitext(os.path.basename(estad))[0]
    destino = (params.get("destino") or params.get("output_folder") or "").strip()
    if destino:
        return os.path.basename(destino.rstrip("/\\")) or destino
    return ""


# ---- registro de tasks -------------------------------------------------------
# task -> (nombre de método en HeadlessHost, dataclass de config o None si custom)
_TASKS = {
    # config custom (_default_split_config). El método real es
    # `organizar_plan_apply` (motor índice -> manifiesto -> apply -> cierre,
    # Tarea 7): `split_images` (motor viejo de 7 fases) sigue definido en
    # `atom_core/phases.py` pero ya no se invoca desde aquí — se retira en
    # la Tarea 8, tras validar contra planta real.
    "split_images": ("organizar_plan_apply", None),
    "gen_meta_location": ("gen_meta_location", GenMetaLocationConfig),
    "compress_image": ("call_to_compress_image", CompressRgbsConfig),
    "gen_thumbnails": ("gen_thumbnails", GenThumbnailsConfig),
    "gen_thumbnails_aerotools": ("gen_thumbnails_for_aerotools", GenThumbnailsConfig),
    "rename_images": ("rename_images", RenameImagesConfig),
    "do_extraction": ("do_extraction", ExtractionConfig),
    "gen_struct": ("gen_struct_folder", GenStructFolderConfig),
    "rgb_aerotools": ("do_rgb_aerotools_processing", RgbAerotoolsConfig),
    "manual_geotagging": ("do_manual_geotagging", ManualGeotaggingConfig),
    "convert_to_tif": ("do_convert_to_tif", ConvertToTifConfig),
    "rgb_cropping": ("do_rgb_cropping", RgbCroppingConfig),
    "tif_rotating": ("do_tif_rotating", TifRotatingConfig),
}


def _balance_de_bytes(cfg) -> Optional[dict]:
    """Cuánto ocupa la entrega frente al material de partida, leído del
    manifiesto del run. `None` si esta task no usa manifiesto (los motores
    viejos no lo tienen) o si no queda nada que contar.

    Es la respuesta a "¿por qué 28 GB leídos y solo 9 escritos?": esos dos
    son contadores de I/O de disco de TODA la máquina —un `os.replace` dentro
    del mismo disco no escribe un byte, y cada original se lee varias veces—,
    no el tamaño de los datos. Esto sí lo es.
    """
    carpeta_salida = getattr(cfg, "output_folder", None)
    if not carpeta_salida:
        return None
    ruta_db = os.path.join(carpeta_salida, NOMBRE_CARPETA_MANIFIESTO, "manifiesto.db")
    if not os.path.exists(ruta_db):
        return None
    manifiesto = Manifiesto(ruta_db)
    try:
        balance = manifiesto.balance_bytes()
    except Exception:
        # Una estadística del resumen final no puede tumbar un run que ya
        # terminó bien: sin dato, el modal simplemente no pinta la línea.
        return None
    finally:
        # En Windows una conexión sqlite viva deja el .db bloqueado, y el
        # run acaba de terminar: nadie más va a cerrarla por nosotros.
        manifiesto.cerrar()
    return balance if balance.get("imagenes") else None


# Subcarpeta del destino donde se deja la copia del log de corrida. Va como
# constante porque el guard de "carpeta de salida vacía" tiene que excluirla:
# la crea el propio run ANTES de comprobar el destino.
NOMBRE_CARPETA_LOGS = "LOGS"


class _TeeLog:
    """Escribe el log de corrida en varios ficheros a la vez.

    El log del perfil de usuario (%APPDATA%) es el que SIEMPRE existe, pero
    pedírselo al usuario por teléfono es un vía crucis: no lo encuentra. La
    copia dentro de `<destino>/LOGS/` queda al lado de las imágenes que acaba
    de organizar, así que la ve sin que nadie le explique dónde mirar.

    Un fallo de escritura en un handle (disco de red que se cae, destino
    desmontado) NO puede tumbar la corrida ni silenciar los otros: cada
    operación se aísla y el handle roto se descarta.
    """

    def __init__(self, handles):
        self._handles = [h for h in handles if h is not None]

    def _fanout(self, op):
        for h in list(self._handles):
            try:
                op(h)
            except Exception:
                self._handles.remove(h)

    def write(self, s: str) -> None:
        self._fanout(lambda h: h.write(s))

    def flush(self) -> None:
        self._fanout(lambda h: h.flush())

    def close(self) -> None:
        self._fanout(lambda h: h.close())
        self._handles = []


_RE_ESQUEMA_URL = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]+://")


def _es_destino_url(ruta: str) -> bool:
    """`gs://…`, `s3://…`, etc.: no es una carpeta local, no se hace `makedirs` con ella."""
    return bool(_RE_ESQUEMA_URL.match(str(ruta or "").strip()))


def run_task(
    task: str,
    params: dict,
    emit: EmitFn,
    advanced: Optional[dict] = None,
) -> None:
    """Ejecuta un task del pipeline en el hilo actual (bloqueante)."""
    # Tee a fichero: en la ruta webview los logs solo iban al panel de React y
    # se perdían al cerrar (no hay app_*.log como en la ruta Qt). Persistimos
    # cada evento en la carpeta de logs del usuario para diagnosticar corridas
    # post-mortem.
    #
    # Antes esto escribía en "/tmp", ruta que NO existe en Windows: el open()
    # petaba, el except lo tragaba y _run_log quedaba en None. Resultado: en el
    # producto real (Windows) NO se generaba ningún log de corrida, así que ante
    # un fallo del usuario no había nada que pedirle. Ahora usa user_log_dir(),
    # la misma carpeta que ya usa la ruta Qt (%APPDATA%\ATOM-Organizer\Logs).
    _run_log = None
    _avisos_log_destino: list = []
    try:
        _ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        from external_tools import user_log_dir
        _log_dir = user_log_dir()
        os.makedirs(_log_dir, exist_ok=True)
        # El PID va en el nombre: dos corridas en el MISMO segundo (p. ej. dos
        # sesiones a la vez) caían antes en el mismo fichero y se INTERLEAVABAN
        # -> un log con origen de una corrida y errores de otra, imposible de leer.
        _nombre_log = f"atom-organizer-run_{_ts}_pid{os.getpid()}.log"
        _run_log = open(os.path.join(_log_dir, _nombre_log), "a", encoding="utf-8")
        # Copia en `<destino>/LOGS/`: el log del perfil de usuario es el que
        # siempre existe, pero el usuario no sabe encontrarlo; este queda junto
        # a las imágenes organizadas. Es BEST-EFFORT: si el destino no está
        # definido todavía (tasks que no organizan), no existe o no es
        # escribible, la corrida sigue con el log del perfil y nada más.
        try:
            _destino = (params.get("destino") or params.get("output_folder") or "").strip()
            # Simulacion: nada se escribe en el destino (ni siquiera LOGS/).
            if _destino and _es_destino_url(_destino):
                _avisos_log_destino.append(
                    f"[aviso] destino {_destino!r} es una URL (no disco local): "
                    "sin copia local del log en LOGS/")
            elif _destino and not simulacion.activa():
                _logs_destino = os.path.join(_destino, NOMBRE_CARPETA_LOGS)
                os.makedirs(_logs_destino, exist_ok=True)
                _run_log = _TeeLog([
                    _run_log,
                    open(os.path.join(_logs_destino, _nombre_log), "a", encoding="utf-8"),
                ])
        except Exception:
            pass
        # Copia en `<destino>/.organizado/logs/`: viaja con el manifiesto, asi el
        # diagnostico de un run (p. ej. un TIFF girado dos veces) no depende de
        # que alguien conserve %APPDATA% ni la carpeta LOGS. BEST-EFFORT, como
        # la de arriba, pero un fallo NO se calla: queda en el log del perfil.
        try:
            _destino_org = (params.get("destino") or params.get("output_folder") or "").strip()
            # «Girar TIFF» no tiene destino: gira la carpeta `input_folder_2`, que es
            # donde vive su `.organizado/manifiesto.db` (`giro_aplicado`).
            if not _destino_org and task == "tif_rotating":
                _destino_org = (params.get("input_folder_2") or "").strip()
            if _destino_org and _es_destino_url(_destino_org):
                _avisos_log_destino.append(
                    f"[aviso] destino {_destino_org!r} es una URL (no disco local): "
                    "sin copia local del log en .organizado/logs")
            elif _destino_org and not simulacion.activa():
                _logs_org = os.path.join(_destino_org, ".organizado", "logs")
                os.makedirs(_logs_org, exist_ok=True)
                _f_org = open(os.path.join(_logs_org, _nombre_log), "a", encoding="utf-8")
                if isinstance(_run_log, _TeeLog):
                    _run_log = _TeeLog(list(_run_log._handles) + [_f_org])
                else:
                    _run_log = _TeeLog([_run_log, _f_org])
        except Exception as _exc_org:
            try:
                _run_log.write(f"[aviso] no se pudo escribir el log en .organizado/logs: {_exc_org}\n")
            except Exception:
                pass
        # Cabecera de contexto: qué task, con qué directorios y qué PID. Permite
        # detectar de un vistazo cruces de directorio (origen X -> salida Y) y
        # colisiones entre procesos que operan sobre los MISMOS ficheros.
        _ctx = {k: params.get(k) for k in ("origen", "destino", "input_folder",
                                           "estadillo", "dron_selector") if k in params}
        # La versión va en la cabecera porque sin ella un log no es diagnosticable:
        # el 2026-08-04 hubo que deducir a mano si una corrida era 3.2.5 o 3.2.6
        # buscando qué mensajes de error existían en cada commit.
        try:
            from version import __version__ as _app_version
        except Exception:
            _app_version = "desconocida"
        _run_log.write(f"[run] version={_app_version} pid={os.getpid()} task={task} ctx={utils.enmascarar_params(_ctx)}\n")
        # Y los AJUSTES con los que se lanzó: los umbrales de rotación (márgenes de
        # yaw y max_error) deciden si se rota o no, y sin verlos en el log es
        # imposible distinguir "el criterio no dispara" de "el usuario dejó los
        # campos a 0". Se excluyen las rutas, que ya van en ctx.
        _settings = {k: v for k, v in params.items()
                     if k not in _ctx and not isinstance(v, (bytes, bytearray))}
        for _av in _avisos_log_destino:
            _run_log.write(_av + "\n")
        _run_log.write(f"[params] {utils.enmascarar_params(_settings)}\n")
        # Y el panel AVANZADO tal y como llega del front. Es lo que PISA los defaults
        # del backend (`replace(cfg, **coerced)` más abajo), así que un flag mal puesto
        # aquí cambia el resultado sin dejar rastro en ningún otro sitio. En v3.4.3 el
        # TIFF salía sin girar y no había forma de saber, desde el log, si
        # `convert_to_tiff_rotate_auto` había llegado False o el criterio era ilegible.
        _run_log.write(f"[advanced] {utils.enmascarar_params(advanced) if advanced else '(ninguno: se usan los defaults del backend)'}\n")
        _run_log.flush()
    except Exception:
        _run_log = None

    _emit = emit

    def emit(kind: str, payload=None) -> None:  # noqa: A001 — shadow intencional
        if _run_log is not None:
            try:
                if kind in ("log", "summary", "error", "plant"):
                    _run_log.write(f"[{kind}] {payload}\n")
                elif kind == "phase" and isinstance(payload, dict):
                    # `prev` (duración + errores de la fase que acaba de cerrarse) ya
                    # viajaba en el evento pero se descartaba aquí: el log sólo dejaba
                    # el total del run, así que no había forma de saber QUÉ fase se
                    # come el tiempo sin instrumentar a mano. Se escribe como sufijo
                    # de la fase entrante para no cambiar el formato de la línea.
                    _prev = payload.get("prev") or {}
                    _cierre = (f"  (fase {_prev['index']}: {_prev['duration']}s)"
                               if _prev.get("duration") is not None else "")
                    _run_log.write(f"[phase] {payload.get('index')}/{payload.get('total')} "
                                   f"{payload.get('name')}{_cierre}\n")
                elif kind == "stats" and isinstance(payload, dict):
                    # Tres formatos posibles bajo el mismo evento (ver docstring
                    # del módulo): `.get()` en vez de `.format(**payload)` a
                    # secas, porque el desglose del índice y la velocidad del
                    # apply NO llevan las claves del StatsTracker viejo
                    # (rot270/rot90/...) y un KeyError aquí (aunque se traga en
                    # el `except` de fuera) dejaría el tee-log mudo para ellos.
                    if "img_por_segundo" in payload or "eta_segundos" in payload:
                        # Veredicto en vivo (disco/cpu/mixto) si el medidor ya
                        # tiene muestras suficientes: se anexa como sufijo para
                        # no tocar el formato de la línea para quien no lo tenga
                        # (`recursos_vivo` puede faltar o venir `None`).
                        _recursos = payload.get("recursos_vivo") or {}
                        _veredicto = _recursos.get("veredicto")
                        _cuello = (f" · cuello: {_veredicto} ({_recursos.get('mb_por_segundo', '?')} MB/s)"
                                   if _veredicto else "")
                        _run_log.write(
                            "[stats] {fase}: {done}/{total} · {fallidas} fallidas · {ips} img/s · ETA {eta}s{cuello}\n"
                            .format(fase=payload.get("fase", "?"),
                                    done=payload.get("done", "?"), total=payload.get("total", "?"),
                                    fallidas=payload.get("fallidas", 0),
                                    ips=payload.get("img_por_segundo", "?"),
                                    eta=payload.get("eta_segundos", "?"),
                                    cuello=_cuello))
                    elif "vuelos" in payload:
                        _run_log.write(
                            "[stats] Índice: {total} img (RGB {rgb} / RGB_Extra {rgb_extra} / "
                            "térmica {termica}) · sin_asignar {sin_asignar} · "
                            "sin_timestamp {sin_timestamp} · vuelos {vuelos}\n".format(**payload))
                    else:
                        _run_log.write(
                            "[stats] {done}/{total} img (RGB {rgb} / térmica {termica}) · "
                            "rot 270:{rot270} 90:{rot90} sin:{rot_none}\n".format(**payload))
                elif kind in ("done", "progress", "plan"):
                    _run_log.write(f"[{kind}] {payload}\n")
                elif kind == "giros" and isinstance(payload, dict):
                    _run_log.write(f"[giros] {payload.get('giros')}\n")
                _run_log.flush()
            except Exception:
                pass
        _emit(kind, payload)

    _lock_ruta = None  # LockDestino del run
    try:
        # Rust al ARRANCAR, para cualquier task y cualquier entrada (webview,
        # CLI, run_organize): sin módulo/ABI/símbolos válidos = error visible y
        # se aborta antes de tocar nada.
        if not _comprobar_rust(emit):
            return
        if task not in _TASKS:
            emit("error", f"Task desconocido: {task}")
            return
        method_name, config_cls = _TASKS[task]

        if config_cls is None:  # split_images
            cfg = _default_split_config(params)
        else:
            cfg = _build_generic(config_cls, params)

        # `GenStructFolderConfig` (y cualquier otra config que traiga el campo)
        # no pasa por `_default_split_config`, asi que se valida aqui: mismo
        # motivo que en `_default_split_config` -- fallar ya y no mas abajo, o
        # un modo mal escrito se degrada en silencio y vuelve a duplicar el
        # destino entero.
        if hasattr(cfg, "modo_destino"):
            _modo_destino = str(getattr(cfg, "modo_destino") or utils.MODO_SOBRESCRIBIR).strip()
            if _modo_destino not in utils.MODOS_DESTINO:
                raise ValueError(f"modo_destino desconocido: {_modo_destino!r}")
            if _modo_destino != getattr(cfg, "modo_destino"):
                cfg = replace(cfg, modo_destino=_modo_destino)

        if advanced:
            # GIRO DEL TIFF. `advanced` puede traer los tres bools de giro a false
            # por DOS motivos que el log de v3.4.4 no permitía distinguir (el dict
            # resultante es byte a byte el mismo): porque el usuario eligió «Sin
            # giro», o porque el front es anterior a v3.4.3 y forzaba el índice 0
            # del select. `__tif_rot_mode` es un sentinel que SOLO manda el front
            # nuevo (schema.js): si no llega, la elección no es expresable y no se
            # pisan los flags -> manda el default sano del backend (auto=True).
            # (la lógica vive en utils.resolve_tif_rotation_intent, extraída en
            # su día porque `organize` arrastraba Qt y no era testeable en CI;
            # ya no lo hace, pero la función sigue ahí y con sus tests propios)
            _rot_mode = advanced.get(TIF_ROTATION_INTENT_KEY)
            advanced, _rot_aviso = resolve_tif_rotation_intent(advanced)
            if _rot_aviso:
                emit("log", _rot_aviso)
            elif _rot_mode is not None:
                emit("log", f"Giro del TIFF: modo pedido por el front = {_rot_mode!r}.")
            # `advanced` llega del front con posibles números como string
            # (folder/file/number se envían crudos). `replace` no coacciona,
            # así que coaccionamos por tipo del dataclass antes de sustituir.
            hints = typing.get_type_hints(type(cfg))
            coerced = {
                k: _coerce(v, hints.get(k, str))
                for k, v in advanced.items()
                if k in hints
            }
            cfg = replace(cfg, **coerced)

        # Parametros del run al manifiesto (`ejecuciones.params_json`): sin ellos no se
        # puede reconstruir con que ajustes (giro_tiff, rotate_auto...) se lanzo un run.
        if config_cls is None and hasattr(cfg, "params_run_json"):
            try:
                cfg = replace(cfg, params_run_json=json.dumps(
                    {"params": utils.enmascarar_params(params),
                     "advanced": utils.enmascarar_params(advanced)},
                    ensure_ascii=False, default=str, indent=2))
            except Exception as _exc_pj:
                emit("log", f"AVISO: no se pudieron serializar los parametros del run para el manifiesto: {_exc_pj}")

        # Y si el «Sin giro» ES la elección del usuario, que no sea silencioso: el
        # TIFF sale 640x512 y sin copias _ROT, que es exactamente el síntoma que se
        # reporta como fallo. En el canal `summary` (visible en la UI), no en `log`.
        if getattr(cfg, "convert_to_tif", False) \
                and not getattr(cfg, "convert_to_tiff_rotate_auto", False) \
                and not getattr(cfg, "convert_to_tiff_rotate_90", False) \
                and not getattr(cfg, "convert_to_tiff_rotate_minus_90", False):
            emit("summary", "AVISO: el giro del TIFF está en «Sin giro»; el TIFF "
                            "térmico saldrá sin girar y no se escribirán copias _ROT. "
                            "Cámbialo en Avanzado → Convertir DJI → TIF → Giro.")

        # Normalización radiométrica (red de seguridad): emissivity/humidity DEBEN
        # caer en el rango del DJI SDK (emissivity [0.10~1.00], humidity [20~100]).
        # El front (schema.js) los envía a 0 por defecto y el override de `advanced`
        # PISA los defaults sanos de _default_split_config SIN re-validar -> 0.0 llega
        # a dirp_set_measurement_params y falla rc=-3 en CADA imagen. La tarea directa
        # convert_to_tif (vía _build_generic) tiene el mismo problema. Clampeamos aquí
        # sobre el cfg FINAL, sea cual sea el origen del valor, y avisamos.
        def _in_range(v, lo, hi):
            try:
                v = float(v)
            except (TypeError, ValueError):
                return False
            return lo <= v <= hi
        # (campo_emisividad, campo_humedad) según el dataclass: SplitImagesConfig usa
        # el prefijo convert_to_tif_*, ConvertToTifConfig usa el nombre pelado.
        for _emis_f, _hum_f in (("convert_to_tif_emissivity", "convert_to_tif_humidity"),
                                ("emissivity", "humidity")):
            if hasattr(cfg, _emis_f) and not _in_range(getattr(cfg, _emis_f), 0.10, 1.00):
                emit("summary", f"AVISO: emisividad {getattr(cfg, _emis_f)} fuera de rango [0.10-1.00]; se usa 0.95.")
                cfg = replace(cfg, **{_emis_f: 0.95})
            if hasattr(cfg, _hum_f) and not _in_range(getattr(cfg, _hum_f), 20.0, 100.0):
                emit("summary", f"AVISO: humedad {getattr(cfg, _hum_f)} fuera de rango [20-100]; se usa 70.")
                cfg = replace(cfg, **{_hum_f: 70.0})

        # Misma red de seguridad para el criterio de rotación, y por el mismo motivo:
        # el margen de yaw y el porcentaje de acuerdo llegan a 0 desde el front o desde
        # `advanced`, y un margen de 0 deja el intervalo de decisión VACÍO -> el vuelo
        # entero se va por "no rotar" con un "OK" en el log y NADA sale girado. No hay
        # ningún uso legítimo del 0 en estos campos, así que se corrige sobre el cfg
        # FINAL, sea cual sea el origen del valor. Los tres juegos de nombres son los
        # de SplitImagesConfig (gen_thumbnails_*) y GenThumbnailsConfig (pelado y
        # aerotools_*).
        for _pref in ("gen_thumbnails_", "", "aerotools_"):
            for _campo, _sano, _que in ((f"{_pref}add_to_angle", ROTATION_YAW_MARGIN, "margen de yaw +"),
                                        (f"{_pref}subs_to_angle", ROTATION_YAW_MARGIN, "margen de yaw −"),
                                        (f"{_pref}max_error", ROTATION_MIN_AGREEMENT_PCT, "% de imágenes que deben girar igual")):
                if not hasattr(cfg, _campo):
                    continue
                try:
                    _actual = float(getattr(cfg, _campo))
                except (TypeError, ValueError):
                    _actual = 0.0
                if _actual <= 0:
                    emit("summary", f"AVISO: {_que} venía a {getattr(cfg, _campo)}, que impediría rotar ninguna imagen; se usa {_sano}.")
                    cfg = replace(cfg, **{_campo: _sano})
                elif "yaw" in _que and _actual > ROTATION_YAW_MARGIN_MAX:
                    emit("summary", f"AVISO: {_que} venía a {getattr(cfg, _campo)}, que solapa cuadrantes; se usa {ROTATION_YAW_MARGIN_MAX}.")
                    cfg = replace(cfg, **{_campo: ROTATION_YAW_MARGIN_MAX})

        # Guarda: en separación por sufijo, si NO hay sufijo térmico NI RGB, la
        # clasificación no asigna ninguna imagen y se copiarían 0 fotos en
        # silencio (bug histórico). Avisar en claro en vez de terminar vacío.
        if task == "split_images" and not getattr(cfg, "choose_mode_size", False) \
                and not getattr(cfg, "end_thermo_files", "") \
                and not getattr(cfg, "end_rgb_files", ""):
            emit("error", "No se puede separar: falta el sufijo térmico (o RGB). "
                          "Indica el sufijo de las imágenes térmicas de tu dron "
                          "(p. ej. \"_T\") o cambia a separación por tamaño.")
            return

        # --- reparto entre N tareas (ver atom_core/sharding) -------------------
        # Llegan por `params` desde el CLI. Se cuelgan del HOST y no de la cfg a
        # propósito: los dataclasses de config se serializan hacia los procesos
        # worker, y estos tres valores solo los mira la orquestación de
        # `phases.split_images`, que corre en el proceso padre.
        etapa = str(params.get("etapa") or "todo")
        if etapa not in ETAPAS:
            emit("error", f"Etapa desconocida: {etapa!r}. Válidas: {', '.join(ETAPAS)}.")
            return
        shard_index, shard_count = normalizar_shard(
            params.get("shard_index", 0), params.get("shard_count", 1))

        # Fase del motor nuevo (ver `sharding.FASES`): `completo` por defecto. Solo
        # las fases pesadas (apply/rgb/termica) se reparten entre tasks.
        fase = str(params.get("fase") or "completo")
        if fase not in FASES:
            emit("error", f"Fase desconocida: {fase!r}. Válidas: {', '.join(FASES)}.")
            return
        ejecucion = str(params.get("ejecucion") or "").strip()
        if fase in FASES_REPARTIBLES and task == "split_images" and not ejecucion:
            emit("error", f"La fase {fase} necesita el identificador de la ejecución "
                          "(variable CLOUD_RUN_EXECUTION o --ejecucion): los deltas de cada "
                          "tarea se guardan en .organizado/shards/<ejecucion>/.")
            return
        # `indice` SOLO cuenta como repartible con N>1 (índice map/reduce): con
        # N=1 es el índice de siempre, con su guard de destino vacío y su lock.
        _fase_repartible = task == "split_images" and (
            fase in FASES_REPARTIBLES or (fase in FASES_MAPREDUCE and shard_count > 1))
        if _fase_repartible and fase in FASES_MAPREDUCE and not ejecucion:
            emit("error", f"La fase {fase} repartida ({shard_count} tareas) necesita el "
                          "identificador de la ejecución (CLOUD_RUN_EXECUTION o --ejecucion): "
                          "los parciales se guardan en .organizado/indice/<ejecucion>/.")
            return

        # `todo` repartido NO existe, y hay que rechazarlo en vez de dejarlo
        # correr: en una sola ejecución las tres etapas van seguidas sin ninguna
        # barrera entre ellas, así que la tarea 2 podría estar estructurando
        # mientras la 5 todavía separa, y el post-proceso trabajaría sobre un
        # destino a medio hacer. El reparto exige las tres ejecuciones separadas
        # —split (N) -> struct (N) -> post (N)—, donde el propio Job es la
        # barrera: una ejecución no arranca hasta que la anterior ha cerrado.
        #
        # `struct` SÍ se reparte desde v3.4.31. Estuvo prohibida mientras el
        # reparto se hacía por vuelo del estadillo (dos tareas podían reclamar la
        # misma imagen); ahora se reparte por imagen con un hash del nombre y cada
        # foto tiene una sola dueña — ver `sharding.toca_imagen`.
        if etapa == "todo" and shard_count > 1 and not _fase_repartible:
            emit("error",
                 f"--etapa {etapa} no se puede repartir (llegan {shard_count} tareas). "
                 "Las tres etapas irían sin barrera entre ellas y el post-proceso "
                 "trabajaría sobre un destino a medio estructurar. Lanza tres "
                 "ejecuciones: --etapa split, luego --etapa struct, luego --etapa "
                 "post, todas con N tareas.")
            return

        # El motor nuevo de organizado (`organizar_plan_apply`, Tarea 7) TODAVÍA
        # no sabe repartirse: a diferencia de `split_images`, no mira
        # `shard_index`/`shard_count`, así que las N tareas harían el organizado
        # ENTERO —índice, apply y cierre— sobre el MISMO `output_folder`, a la
        # vez. Eso no es "más lento": es trabajo multiplicado por N y varias
        # tareas escribiendo los mismos destinos en paralelo. Se rechaza en
        # claro en vez de dejarlo correr mal en silencio; el reparto llega en la
        # Tarea 8, cuando el manifiesto se filtre por shard.
        # Desde la Tarea 8 SOLO la fase pesada (`--fase apply|rgb|termica`) se reparte:
        # cada tarea filtra el manifiesto por imagen y deja sus deltas en
        # `.organizado/shards/`. `completo`, `indice` y `cierre` escriben el manifiesto
        # y el índice/CSVs enteros: N tareas harían el trabajo multiplicado por N
        # sobre la misma carpeta de salida a la vez.
        if task == "split_images" and shard_count > 1 and not _fase_repartible:
            emit("error",
                 f"El organizado no se puede repartir en la fase {fase!r} (llegan "
                 f"{shard_count} tareas): solo --fase indice, apply, rgb o termica se reparten; "
                 "completo, indice-reduce y cierre van con --shard-count 1. Encadena tres "
                 "ejecuciones: --fase indice (N tareas, la última hace el reduce), "
                 "--fase apply (N tareas), --fase cierre (1 tarea).")
            return

        # Guarda: la carpeta de SALIDA debe estar vacía (decisión de Cas
        # 2026-07-22). Si tiene residuos de una corrida previa, la separación no
        # parte de cero: `unique_dest` genera duplicados `_1/_2` y el recorte
        # re-procesa `_CROP` viejos -> errores "image file is truncated". Mejor
        # rechazar en claro que fusionar en silencio. El usuario vacía la carpeta
        # o elige una nueva.
        #
        # En modo repartido NO aplica, y no es un descuido: las N tareas escriben
        # en el MISMO destino, así que solo la primera en arrancar lo vería vacío
        # y las demás abortarían; y las etapas `struct` y `post` trabajan por
        # definición sobre un destino que ya tiene lo que dejó la etapa anterior.
        # Quien orquesta el reparto es responsable de partir de un destino limpio
        # (el Job crea uno nuevo por corrida). Se avisa para que la ausencia del
        # guard quede en el log de todas formas.
        if task == "split_images":
            _out = getattr(cfg, "output_folder", "")
            # apply/rgb/termica nunca llevan lock ni limpieza de parciales: `rgb` y
            # `termica` corren a la vez y el lock/limpieza de una pisaría a la otra.
            _guard_activo = ((etapa in ("todo", "split")) and shard_count == 1
                             and not _fase_repartible)
            # `.organizado/` NO cuenta como residuo: es el manifiesto que el
            # motor deja aposta cuando un run muere a mitad, y es justo lo que
            # permite reanudar. Si lo contáramos, el guard abortaría la corrida
            # siguiente y la reanudación sería inalcanzable en la práctica.
            # `LOGS/` tampoco: la crea ESTE MISMO run al abrir el log, unos
            # cientos de líneas más arriba, así que contarla abortaría siempre.
            _restos = [n for n in (os.listdir(_out) if _out and os.path.isdir(_out) else [])
                       if n not in (NOMBRE_CARPETA_MANIFIESTO, NOMBRE_CARPETA_LOGS)]
            # Destino ya organizado por un cachito anterior: su manifiesto sabe
            # qué hay dentro, así que se acumula en vez de abortar.
            # (manifiesto legible: misma regla que `folder_is_empty` de la GUI)
            _hay_manifiesto = bool(_out) and destino_organizado(_out)
            if params.get("solo_fallidas"):
                # Reintento dirigido: solo con manifiesto del MISMO origen y
                # con filas 'fallido'; si no, mismo rechazo que un destino ajeno.
                _info = fallidas_reintentables(_out, str(params.get("origen")
                                               or getattr(cfg, "input_folder", "") or ""))
                if _info.get("error"):
                    emit("error", f"No se pudo leer el manifiesto de \"{_out}\" para reintentar "
                                  f"fallidas: {_info['error']}")
                    return
                if not (_info["mismo_origen"] and _info["fallidas"]):
                    # Las fallidas del manifiesto son de otro origen (p. ej. el
                    # día anterior en un destino acumulado): no se reintentan ni
                    # bloquean; se organiza el origen actual con una corrida normal.
                    emit("log", "[reintento] no hay fallidas de ESTE origen en "
                                f"\"{_out}\": se hace una corrida normal del origen "
                                "actual (las fallidas de otros orígenes se ignoran).")
                    params = {**params, "solo_fallidas": False}
            elif _guard_activo and _restos and not _hay_manifiesto:
                emit("error", "La carpeta de salida no está vacía: "
                              f"\"{_out}\". Vacíala o elige una carpeta vacía "
                              "antes de organizar (una corrida sobre residuos "
                              "genera duplicados y errores de recorte).")
                return
            if not _guard_activo:
                emit("log", f"Modo repartido (etapa={etapa}, tarea "
                            f"{shard_index + 1}/{shard_count}): no se exige que la "
                            f"carpeta de salida esté vacía.")

        # --- modal de progreso: título + checklist de fases -------------------
        plant = _derive_plant(params)
        if plant:
            emit("plant", plant)
        plan_names = _active_split_phases(cfg, etapa) if task == "split_images" else []
        if plan_names:
            emit("plan", plan_names)

        # Estadillo OBLIGATORIO en "Organizar completo": sin él,
        # `organizar_plan_apply` -> `construir_indice` revienta a mitad de la
        # fase de estructura con un `ValueError` (`combinar_estadillos` sin
        # rutas). Se corta AQUÍ con la UNIÓN de los estadillos autodetectados
        # en la carpeta de origen y los que el usuario haya aportado a mano en
        # el campo de la UI —NUNCA solo autodetección: `detectar_estadillos`
        # falla en algunos lotes (PLANTA_F) y si el usuario aporta la ruta el lote
        # tiene que poder organizarse.
        #
        # Se evalúa DESPUÉS de `plant`/`plan` (no antes, como en su día): el
        # checklist de fases del modal tiene que pintarse primero, y el corte
        # se marca en la fase "Índice" (ahí es donde el modal enseña los datos
        # del estadillo) en vez de salir como un banner de error suelto sin
        # checklist detrás.
        # `--fase apply --simular` NO lee estadillo (solo manifiesto ya construido por
        # la fase indice; ver `phases._apply_repartido`): no se exige.
        _apply_simulado = fase == "apply" and simulacion.activa()
        if task == "split_images" and not _apply_simulado:
            from atom_core.estadillo import (
                desempaquetar_rutas,
                detectar_estadillos,
                detectar_estadillos_en_padre,
            )
            _rutas_manuales = desempaquetar_rutas(getattr(cfg, "estad", "") or "")
            _origen_busq = getattr(cfg, "input_folder", "") or ""
            _det_origen = detectar_estadillos(_origen_busq)
            _rutas_auto = _det_origen["rutas"]
            if not _rutas_manuales and not _rutas_auto and params.get("solo_fallidas"):
                # Reintento de fallidas: el run original ya copió el estadillo
                # a `<destino>/ESTADILLOS` (`phases.py`), se reutiliza de ahí.
                _dest_est = os.path.join(_out, "ESTADILLOS") if _out else ""
                _det_dest = detectar_estadillos(_dest_est) if _dest_est else {"rutas": []}
                if _det_dest["rutas"]:
                    _rutas_auto = _det_dest["rutas"]
                    # El resto del pipeline lee `cfg.estad`: sin esto el
                    # estadillo reutilizado no llegaría al índice.
                    from atom_core.estadillo import empaquetar_rutas
                    cfg = replace(cfg, estad=empaquetar_rutas(_rutas_auto))
                    emit("log", f"[estadillo] reutilizo el de {_dest_est}: "
                                + ", ".join(_rutas_auto))
            if not _rutas_manuales and not _rutas_auto:
                emit("phase", {"index": 1, "total": len(plan_names),
                               "name": plan_names[0] if plan_names else "Índice",
                               "prev": None})
                # NUNCA se coge el estadillo del padre en automático (decisión
                # del responsable): si hay candidatos sueltos ahí se
                # avisa con su ruta completa, pero no se usan solos.
                _candidatos_padre = detectar_estadillos_en_padre(
                    getattr(cfg, "input_folder", "") or "")["rutas"]
                if _candidatos_padre:
                    emit("error", "No hay estadillo DENTRO de la carpeta de origen. Hay "
                                  "candidato(s) en la carpeta PADRE, pero no se usan en "
                                  "automático: " + ", ".join(_candidatos_padre) + ". "
                                  "Confírmalo explícitamente para usarlo.")
                else:
                    _desc = dict(_det_origen.get("motivos") or {})
                    _msg = (f"No hay estadillo: se buscó en «{_origen_busq}»"
                            + (" (la carpeta no existe o no es accesible ahora mismo)"
                               if _det_origen.get("no_existe") else "") + ". ")
                    if params.get("solo_fallidas"):
                        _msg += f"Tampoco hay en «{os.path.join(_out, 'ESTADILLOS')}». "
                    if _desc:
                        _msg += ("Descartados: " + "; ".join(
                            f"{r} ({m})" for r, m in _desc.items()) + ". ")
                    _msg += ("Indica la ruta del estadillo o colócalo junto a la "
                             "carpeta de fotos.")
                    emit("error", _msg)
                return

        # Lock del destino (tras las validaciones baratas, para no crear
        # `.organizado/` en un destino elegido por error). Va ANTES de limpiar
        # parciales: otro run vivo podría tener ficheros a medias ahí.
        if task == "split_images" and _guard_activo and _out:
            try:
                _lock_ruta = lock_destino.adquirir(_out)
            except lock_destino.DestinoOcupado as _oc:
                emit("error", str(_oc))
                return
        if _lock_ruta is not None and _restos and _hay_manifiesto:
            emit("log", f"El destino ya tiene un organizado previo (\"{_out}\"): "
                        "se acumula sobre él y se saltan las imágenes ya hechas.")
            _n_parc = limpiar_parciales_huerfanos(
                _out, excluir=(NOMBRE_CARPETA_MANIFIESTO,))
            if _n_parc:
                emit("log", f"Limpiados {_n_parc} ficheros a medias de un run anterior")

        # Interceptar el inicio de cada fase (prefijo en el canal summary) y
        # re-emitirlo como evento estructurado `phase` para el modal.
        #
        # Además instrumentamos duración y errores POR FASE: el pipeline no
        # aborta ante errores por-imagen (los cuenta y sigue), así que la UI
        # debe reflejar "terminado con N errores" y marcar en ROJO la fase que
        # falló — no pintar verde a secas. El conteo real lo da el propio
        # pipeline en el summary de cada subproceso ("Ha habido N errores");
        # "HAN EXISTIDO ERRORES" es el marcador de cierre por si no hay conteo.
        phase_counter = {"i": 0}
        _t = {"start": datetime.now(), "phase_start": None,
              "cur_errors": 0, "total_errors": 0, "total_warnings": 0,
              # Nombre de la fase actualmente abierta: lo lee `_close_phase`
              # para etiquetar la duración de la fase que se está cerrando
              # (se actualiza DESPUÉS de cada `_close_phase`, así que en el
              # momento del cierre todavía apunta a la fase saliente).
              "phase_name": None,
              # Marcador estructurado de errores de la fase abierta
              # (`apply.STATS_ERRORES_PREFIX`): fuente PRINCIPAL; el regex de
              # texto solo vale de respaldo si la fase no lo ha emitido.
              "marcador": None,
              "procesadas": 0, "origen": 0, "csvs": [],
              "detalle_errores": [], "detalle_avisos": [],
              "n_detalle_errores": 0, "n_detalle_avisos": 0,
              "tiff_no_verticales": [], "tiff_no_verticales_total": 0,
              # Duración de CADA fase cerrada, en orden de ejecución
              # (`payload_done["fases"]`): a diferencia de `last` (solo la
              # última), el modal necesita el listado completo para destacar
              # cuál fue la más lenta.
              "fases": []}
        _ERR_COUNT_RE = re.compile(r"[Hh]a habido (\d+) error")
        # Recolector ÚNICO de avisos estructurados del run (ver atom_core.avisos): todo
        # lo que emiten índice, apply, cierre, revisión y pipeline pasa por `_scan_errors`.
        avisos_rec = RecolectorAvisos()

        # Medición de disco/CPU por fase (ver atom_core.medicion_recursos): se
        # arranca aquí y se para SIEMPRE en el `finally` de abajo, tanto si el
        # run acaba bien como si error/cancelación cortan a mitad.
        medidor = MedidorRecursos()
        medidor.iniciar()

        # Sonda de máquina: se lanza UNA vez al arrancar el run, antes de mover
        # ninguna imagen, para que el usuario sepa desde el minuto 0 si el
        # origen/destino son disco mecánico o la máquina ya está ocupada. Es
        # puramente informativa (`sonda_inicial` nunca lanza), pero la
        # envolvemos en su propio try/except: un fallo AQUÍ (path raro,
        # psutil ausente, lo que sea) jamás puede tumbar el organizado.
        def _sonda_en_segundo_plano() -> None:
            """Sonda de hardware, fuera del hilo del run.

            En Windows consultar el tipo de disco pasa por PowerShell, que con un
            perfil corporativo o un antivirus interceptando `powershell.exe` puede
            tardar varios segundos por unidad. Hacerlo en línea dejaba la UI muda
            antes de la primera imagen y parecía un cuelgue, así que va en un hilo
            aparte: cuando termina emite `maquina` y configura el medidor. Los
            primeros segundos de veredicto salen sin tipo de disco, que es
            exactamente el comportamiento que había antes de la sonda.
            """
            try:
                _origen_sonda = getattr(cfg, "input_folder", None) or params.get("origen") \
                    or params.get("input_folder") or ""
                _destino_sonda = getattr(cfg, "output_folder", None) or params.get("destino") \
                    or params.get("output_folder") or ""
                # El destino de un run nuevo normalmente todavía no existe: subimos
                # a la carpeta padre más cercana que sí exista, porque es la que de
                # verdad está en el disco que vamos a escribir.
                _destino_dir = str(_destino_sonda)
                while _destino_dir and not os.path.isdir(_destino_dir):
                    _padre = os.path.dirname(_destino_dir.rstrip("/\\"))
                    if not _padre or _padre == _destino_dir:
                        break
                    _destino_dir = _padre
                _sonda = sonda_inicial(_origen_sonda, _destino_dir)
                emit("maquina", _sonda)
                medidor.configurar_disco(_sonda["disco_origen"]["tipo"])
                registrar_tipo_disco_origen(_sonda["disco_origen"]["tipo"])
                emit("log", _sonda["texto"])
            except Exception:
                pass

        # No arrastrar el disco de un run anterior mientras esta sonda nueva
        # todavía está corriendo (ver `atom_core.diagnostico_maquina`).
        olvidar_tipo_disco_origen()
        _hilo_sonda = threading.Thread(target=_sonda_en_segundo_plano,
                                       name="sonda-maquina", daemon=True)
        _hilo_sonda.start()

        def _marcador_errores(text: str) -> bool:
            """`STATS_ERRORES` + json: fuente principal del estado de fase.
            JSON corrupto NO se ignora: se cuenta como 1 error visible."""
            if not text.startswith(STATS_ERRORES_PREFIX):
                return False
            try:
                datos = json.loads(text[len(STATS_ERRORES_PREFIX):])
                n_fallos = int(datos["n_fallos"])
            except (ValueError, TypeError, KeyError):
                _t["cur_errors"] += 1
                _t["total_errors"] += 1
                emit("log", "ERROR: marcador de errores de fase ilegible: " + text[:200])
                return True
            _t["marcador"] = datos
            if datos.get("cierre"):
                # Marcador del cierre: fallidas de ESTE run de cualquier tipo. Ya
                # incluye lo contado por RGB/TERMICA, así que se toma el máximo
                # (nunca se suma: un reintento que vuelve a fallar no se duplica).
                _t["cur_errors"] = max(_t["cur_errors"], n_fallos)
                _t["total_errors"] = max(_t["total_errors"], n_fallos)
                _t["detalle_errores"] = list(datos.get("detalle_errores") or [])
                _t["detalle_avisos"] = list(datos.get("detalle_avisos") or [])
                _t["n_detalle_errores"] = int(datos.get("n_detalle_errores") or len(_t["detalle_errores"]))
                _t["n_detalle_avisos"] = int(datos.get("n_detalle_avisos") or len(_t["detalle_avisos"]))
                return True
            _t["cur_errors"] += n_fallos
            _t["total_errors"] += n_fallos
            _t["procesadas"] += int(datos.get("n_hechas", 0) or 0)
            _t["origen"] += int(datos.get("n_total", 0) or 0)
            if datos.get("csv"):
                _t["csvs"].append(datos["csv"])
            return True

        def _marcador_tiff_no_vert(text: str) -> bool:
            """`STATS_TIFF_NO_VERTICALES` + json: rutas de TIFF no verticales. JSON
            corrupto NO se ignora: queda como ERROR visible en el log."""
            if not text.startswith(STATS_TIFF_NO_VERT_PREFIX):
                return False
            try:
                datos = json.loads(text[len(STATS_TIFF_NO_VERT_PREFIX):])
                rutas = datos["rutas"]
                _t["tiff_no_verticales"].extend(str(r) for r in rutas)
                _t["tiff_no_verticales_total"] += int(datos.get("total") or len(rutas))
            except (ValueError, TypeError, KeyError):
                emit("log", "ERROR: marcador de TIFF no verticales ilegible: " + text[:200])
            return True

        def _marcador_avisos_detalle(text: str) -> bool:
            """Detalle completo de una categoría para el CSV: se consume, no se pinta."""
            try:
                return avisos_rec.agregar_marcador_detalle(text)
            except Exception as _exc:  # noqa: BLE001 — visible, no silencioso
                emit("log", f"ERROR: no se pudo recoger el detalle de avisos: {_exc}")
                return True

        def _scan_errors(text: str) -> None:
            try:
                avisos_rec.agregar_texto(text)
            except Exception:  # noqa: BLE001 — clasificar nunca puede tumbar el run
                pass
            if _t["marcador"] is not None:
                # Respaldo por regex solo cuando la fase no trajo marcador.
                if "HA HABIDO AVISOS" in text:
                    _t["total_warnings"] += 1
                return
            m = _ERR_COUNT_RE.search(text)
            if m:
                n = int(m.group(1))
                _t["cur_errors"] += n
                _t["total_errors"] += n
            elif "HAN EXISTIDO ERRORES" in text and _t["cur_errors"] == 0:
                _t["cur_errors"] += 1
                _t["total_errors"] += 1
            # Avisos NO fatales (SIN_ORDENAR): marcador único emitido una sola vez
            # en el summary final -> el run termina en ámbar, no en rojo.
            if "HA HABIDO AVISOS" in text:
                _t["total_warnings"] += 1

        def _close_phase(idx: int) -> dict:
            start = _t["phase_start"]
            dur = (datetime.now() - start).total_seconds() if start else 0.0
            duracion = round(dur, 1)
            resultado = {"index": idx, "duration": duracion,
                         "errors": _t["cur_errors"]}
            if _t["marcador"] is not None:
                resultado["n_fallos"] = _t["marcador"].get("n_fallos", 0)
                resultado["n_total"] = _t["marcador"].get("n_total", 0)
                resultado["csv"] = _t["marcador"].get("csv")
                resultado["rutas"] = _t["marcador"].get("rutas", [])
            recursos = medidor.cerrar_fase()
            if recursos is not None:
                resultado["recursos"] = recursos
            # `_t["phase_name"]` en este punto sigue siendo el de la fase que
            # se está cerrando: la llamadora la actualiza a la fase ENTRANTE
            # justo después de este `_close_phase` (ver `_on_summary`).
            _t["fases"].append({"nombre": _t["phase_name"], "segundos": duracion})
            return resultado

        # Estadísticas en vivo (imágenes analizadas, RGB vs térmica, rotaciones).
        # Se derivan del texto que el pipeline ya emite; ver progress_stats.
        stats = StatsTracker()

        # Caché del veredicto en vivo: `resumen_parcial()` recorre el buffer de
        # muestras y hace media/deltas, y `_emit_stats` se llama muy a menudo
        # (cada `IMAGE_EMIT_EVERY` imágenes, que en una fase rápida son varias
        # veces por segundo). Sin throttle estaríamos recalculando el mismo
        # veredicto decenas de veces por segundo para nada: la ventana de
        # `resumen_parcial` ya es de 15s por defecto, así que refrescarlo cada
        # 5s es más que suficiente para que se vea "en vivo" sin machacar CPU.
        _recursos_vivo_cache = {"ts": 0.0, "valor": None}
        _RECURSOS_VIVO_INTERVALO_S = 5.0

        def _recursos_vivo() -> Optional[dict]:
            ahora = time.monotonic()
            if ahora - _recursos_vivo_cache["ts"] >= _RECURSOS_VIVO_INTERVALO_S:
                try:
                    _recursos_vivo_cache["valor"] = medidor.resumen_parcial()
                except Exception:
                    _recursos_vivo_cache["valor"] = None
                _recursos_vivo_cache["ts"] = ahora
            return _recursos_vivo_cache["valor"]

        def _emit_stats(final: bool = False) -> None:
            snapshot = stats.snapshot()
            snapshot = {**snapshot, "recursos_vivo": _recursos_vivo()}
            if final:
                # `RunReporter.progreso` descarta los latidos que caen dentro de
                # `intervalo_latido`, y el último snapshot de un run cae casi
                # siempre ahí: el run terminaba `ok` con `items_hechos` clavado
                # en el penúltimo múltiplo de IMAGE_EMIT_EVERY (2194 de 2516
                # reales en el e2e de PLANTA_B). Esta marca es la única forma de
                # saltarse el throttle, y sin ella un shard de menos de
                # IMAGE_EMIT_EVERY imágenes acaba persistiendo 0.
                snapshot = {**snapshot, "final": True}
            emit("stats", snapshot)

        def _emitir_marcador_stats(text: str, prefijo: str) -> bool:
            """Detecta un marcador `PREFIJO + json` en el canal que sea
            (log o summary) y lo reenvía como `emit("stats", payload)`.

            Ni `construir_indice` ni `aplicar_rgb`/`aplicar_termicas` tienen
            acceso al `emit` real de este módulo: solo reciben las tres
            señales de siempre (`progress_callback`/`progress_bar`/
            `progress_summarize`). En vez de inventar un cuarto canal, viajan
            como texto reconocible por el MISMO mecanismo que ya usa
            `_PHASE_PREFIX` para las fases. Si el JSON viene corrupto (no
            debería, pero un texto de usuario que por casualidad empezara
            igual no puede tumbar el run), se ignora en silencio: peor es
            perder una métrica que abortar el organizado por un log.
            """
            if not text.startswith(prefijo):
                return False
            try:
                payload = json.loads(text[len(prefijo):])
            except (ValueError, TypeError):
                return False
            emit("stats", payload)
            return True

        def _texto_de_log(s, canal: str) -> bool:
            """¿Vale `s` como línea de log, o es un no-string colado?

            `_on_log`/`_on_summary` son el ÚNICO chokepoint por el que pasa
            todo lo que acaba en el log crudo del modal, y hacían `str(s)` sin
            mirar el tipo: un `.emit(0)` de progreso numérico legacy salía como
            una línea "0" y llegaba a inundar el modal con cientos de ceros.
            El guard de `pipeline.py::_CollectingProgress.emit` (v3.4.90) no lo
            tapaba porque esa clase es del motor viejo de 7 fases, que
            `organizar_plan_apply` ya no invoca: arreglaba código muerto.

            El descarte se ANOTA en el log de fichero del run (no en el modal)
            para poder identificar al emisor real, que no aparece con grep
            estático sobre el motor activo.
            """
            if isinstance(s, str) and s.strip():
                return True
            if _run_log is not None:
                try:
                    _run_log.write(f"[descartado:{canal}] {type(s).__name__} {s!r}\n")
                    _run_log.flush()
                except Exception:
                    pass
            return False

        def _on_summary(s) -> None:
            if not _texto_de_log(s, "summary"):
                return
            text = str(s)
            if _emitir_marcador_stats(text, STATS_INDICE_PREFIX):
                return
            if _marcador_errores(text):
                return
            if _marcador_avisos_detalle(text):
                return
            _scan_errors(text)
            if stats.on_line(text):
                _emit_stats()
            emit("summary", text)
            if text.startswith(_PHASE_PREFIX):
                phase_counter["i"] += 1
                idx = phase_counter["i"]
                avisos_rec.set_fase(idx)  # mismo aviso en otra fase = eco; en la misma = otro grupo
                # Cerrar la fase anterior (duración + errores) antes de arrancar.
                prev = None
                if _t["phase_start"] is not None and idx > 1:
                    prev = _close_phase(idx - 1)
                _t["phase_start"] = datetime.now()
                _t["cur_errors"] = 0
                _t["marcador"] = None
                medidor.abrir_fase()
                if idx - 1 < len(plan_names):
                    name = plan_names[idx - 1]
                else:  # fase dinámica (tasks sin plan predefinido)
                    name = text[len(_PHASE_PREFIX):].strip().rstrip(".")
                emit("phase", {"index": idx, "total": len(plan_names),
                               "name": name, "prev": prev})
                # La fase ENTRANTE queda registrada para cuando le toque
                # cerrarse a ELLA (ver `_close_phase`).
                _t["phase_name"] = name
                # Los contadores por fase arrancan de cero con la fase.
                stats.start_phase(idx, name)
                _emit_stats()

        def _on_log(s) -> None:
            if not _texto_de_log(s, "log"):
                return
            text = str(s)
            if _marcador_errores(text):
                return
            if _marcador_tiff_no_vert(text):
                return
            if _marcador_avisos_detalle(text):
                return
            if _emitir_marcador_stats(text, STATS_APPLY_PREFIX):
                return
            # El pipeline original de Aerotools emite un "." por cada imagen como
            # spinner textual. En el panel y en el log solo es ruido (ya hay barra
            # de progreso numérica): se descarta del texto, pero se CUENTA — es la
            # única señal por-imagen que da el pipeline, y de ahí sale el "N de M
            # analizadas" del modal.
            if text.strip(" .\t\r\n") == "":
                if text.strip():  # puntos, no una línea en blanco
                    for _ in range(text.count(".")):
                        if stats.on_image():
                            _emit_stats()
                return
            _scan_errors(text)
            if stats.on_line(text):
                _emit_stats()
            emit("log", text)

        # Las líneas `[paralelismo]` de `atom_core/paralelismo.py` usan el logger
        # estándar (van al fichero de logs de la app) y no pasaban por `emit`, así
        # que no llegaban al log crudo del modal de progreso de la webui. Se
        # reenvían por el MISMO camino que `_on_log` (log/summary) mientras dura
        # este run; se desinstala en el `finally` para no dejar una referencia
        # colgando entre runs.
        # El detalle de `[paralelismo]` queda en el log de la app y como `info` del CSV de avisos;
        # ya NO va al log crudo del modal (era ruido técnico, no un aviso para el operario).
        set_sink_progreso(avisos_rec.agregar_texto)

        host = HeadlessHost()
        # `phases.split_images` los lee con getattr y default neutro, así que la
        # GUI Qt (que hereda el mismo mixin y no pasa por aquí) sigue corriendo
        # el pipeline entero sin enterarse de que existe el reparto.
        host.etapa = etapa
        host.solo_fallidas = bool(params.get("solo_fallidas"))
        host.shard_index = shard_index
        host.shard_count = shard_count
        host.fase = fase
        host.ejecucion = ejecucion
        # Solo `--fase indice-reduce`: ejecución del map cuyos parciales se reducen.
        host.ejecucion_indice = str(params.get("ejecucion_indice") or "").strip()
        # `--listado`: (uri jsonl.gz, sha256 esperado) que sustituye al listado del origen.
        listado = params.get("listado")
        host.listado = None if not listado else (str(listado[0]), str(listado[1]))
        pcb = _Signal(_on_log)
        pbar = _Signal(lambda i: emit("progress", int(i)))
        psum = _Signal(_on_summary)

        # Qué vuelos se giraron y en qué sentido, para que la Suite lo pinte en
        # el histórico. Defensivo por partida doble: `get_giros_por_vuelo` puede
        # no existir todavía (pipeline.GenStructFolder sin desplegar) o petar por
        # lo que sea, y eso no puede tumbar un run. Se emite UNA sola vez (flag
        # `_giros_emitidos`) y solo si hay algo que contar.
        #
        # Se llama tanto en la salida feliz como en el `except` de abajo: la
        # rotación vive en la etapa `post`, y si esa etapa revienta a mitad ya
        # hay vuelos girados y registrados que el usuario querrá ver igualmente.
        _giros_emitidos = {"ya": False}

        def _emit_giros():
            if _giros_emitidos["ya"]:
                return
            try:
                _obj = getattr(host, "gen_struct_folder_obj", None)
                _get_giros = getattr(_obj, "get_giros_por_vuelo", None)
                _giros = _get_giros() if callable(_get_giros) else None
            except Exception:
                _giros = None
            _giros_emitidos["ya"] = True
            if _giros:
                emit("giros", {"giros": _giros})

        getattr(host, method_name)(cfg, pcb, pbar, psum)
        _emit_giros()
        # Snapshot final: el throttling de imágenes puede haber dejado sin emitir
        # las últimas < IMAGE_EMIT_EVERY, y el resumen de rotación del modal se
        # lee de aquí.
        _emit_stats(final=True)
        # Cerrar la última fase y emitir el resumen final con estado agregado.
        last = _close_phase(phase_counter["i"]) if _t["phase_start"] else None
        elapsed = round((datetime.now() - _t["start"]).total_seconds(), 1)
        # Procesadas < origen: imágenes que no llegaron a 'hecho' (fallidas o
        # sin tocar) son error aunque ningún contador de texto lo dijera.
        _sin_procesar = max(0, _t["origen"] - _t["procesadas"])
        if _sin_procesar > 0 and _t["total_errors"] == 0:
            _t["total_errors"] = _sin_procesar
        # Categorías de error/aviso del recolector: un error estructurado (p. ej. imágenes
        # sin fichero en destino) pone el run en rojo aunque ningún contador de texto lo dijera.
        _n_cat_err = avisos_rec.n_errores()
        _n_cat_avi = avisos_rec.n_avisos()
        if _n_cat_err and _t["total_errors"] == 0:
            _t["total_errors"] = _n_cat_err
        if _t["total_errors"] > 0 or _sin_procesar > 0:
            _status = "errors"
        elif _n_cat_avi > 0 or _t["total_warnings"] > 0 or _t["tiff_no_verticales"]:
            _status = "warning"
        else:
            _status = "ok"
        _t["total_warnings"] = _n_cat_avi or (1 if _t["total_warnings"] else 0)
        _avisos_csv = None
        _avisos_csv_error = None
        try:
            _run_id = _t["start"].strftime("%Y%m%d_%H%M%S_%f")[:-3]  # ms: dos runs en el mismo segundo no se pisan
            _avisos_csv = avisos_rec.escribir_csv(str(getattr(cfg, "output_folder", "") or ""), _run_id)
        except Exception as _exc_csv:  # noqa: BLE001 — visible, no silencioso
            _avisos_csv_error = f"{type(_exc_csv).__name__}: {_exc_csv}"
            emit("log", f"ERROR no se pudo escribir AVISOS_<run>.csv: {_avisos_csv_error}")
        payload_done = {
            "status": _status,
            "errors": _t["total_errors"],
            "warnings": _t["total_warnings"],
            "n_fallos": _t["total_errors"],
            "n_total": _t["origen"],
            "n_procesadas": _t["procesadas"],
            "csvs": _t["csvs"],
            "detalle_errores": _t["detalle_errores"],
            "detalle_avisos": _t["detalle_avisos"],
            "n_detalle_errores": _t["n_detalle_errores"],
            "n_detalle_avisos": _t["n_detalle_avisos"],
            "tiff_no_verticales": list(_t["tiff_no_verticales"]),
            "tiff_no_verticales_total": _t["tiff_no_verticales_total"],
            "elapsed": elapsed,
            # Avisos por CATEGORÍA (error|aviso; `info` solo va al CSV): lo que pinta el panel.
            **avisos_rec.payload(_avisos_csv),
            "last": last,
            # Duración de CADA fase, en orden de ejecución -- el modal
            # destaca la más lenta (ver LEDGER-metricas-progreso.md). Tasks
            # sin fases (no pasan por `_PHASE_PREFIX`) dejan la lista vacía.
            "fases": _t["fases"],
        }
        # Agregado de disco/CPU de TODO el run: es lo que alimenta la línea de
        # veredicto del modal ("Cuello de botella: disco").
        if _avisos_csv_error:
            payload_done["avisos_csv_error"] = _avisos_csv_error
        recursos_totales = medidor.resumen_total()
        if recursos_totales is not None:
            payload_done["recursos_totales"] = recursos_totales
        # Balance de tamaño de la ENTREGA (lo que ocupa el output frente al
        # input). Va aparte de `recursos_totales` porque mide otra cosa: allí
        # son bytes de I/O de disco de la máquina, aquí bytes de datos.
        balance = _balance_de_bytes(cfg)
        if balance is not None:
            payload_done["balance_bytes"] = balance
        # Auditoría de la revisión del índice (`None` sin flag o sin pendientes).
        payload_done["revision_indice"] = getattr(host, "revision_indice", None)
        emit("done", payload_done)
    except cancelacion.RunCancelado as cancelada:
        # Cancelado por el usuario: ni error ni éxito. Estado propio
        # `cancelled` con lo que se llegó a hacer (n/total).
        try:
            _emit_giros()
        except Exception:
            pass
        hechas, total_filas = cancelada.hechas, cancelada.total
        if hechas is not None and total_filas:
            _resumen = f"Cancelado por el usuario: {hechas}/{total_filas} imágenes organizadas"
        else:
            _resumen = "Cancelado por el usuario: no había imágenes organizadas todavía"
        _resumen += ". Lo ya organizado se conserva y se puede relanzar."
        try:
            _emit_stats(final=True)
            last = _close_phase(phase_counter["i"]) if _t["phase_start"] else None
            elapsed = round((datetime.now() - _t["start"]).total_seconds(), 1)
            fases = _t["fases"]
            errores, avisos = _t["total_errors"], _t["total_warnings"]
        except Exception:  # noqa: BLE001 — el cierre del run nunca debe fallar por esto
            last, elapsed, fases, errores, avisos = None, None, [], 0, 0
        emit("log", f"\n{_resumen}\n")
        emit("summary", _resumen)
        emit("done", {
            "status": "cancelled",
            "cancelled": True,
            "hechas": hechas,
            "total_filas": total_filas,
            "errors": errores,
            "warnings": avisos,
            "elapsed": elapsed,
            "last": last,
            "fases": fases,
            "mensaje": _resumen,
        })
    except Exception as exc:  # noqa: BLE001 — se reenvía al front
        # Best-effort: los vuelos ya girados antes del fallo siguen siendo dato
        # útil. `_emit_giros` puede no estar definida aún si petó muy arriba, de
        # ahí el except ciego (NameError incluido).
        try:
            _emit_giros()
        except Exception:
            pass
        emit("error", f"{type(exc).__name__}: {exc}")
        emit("log", traceback.format_exc())
    finally:
        lock_destino.liberar(_lock_ruta)
        # Desinstalar el sink de `[paralelismo]` siempre, gane o pierda el run:
        # si no, la próxima llamada (u otro run concurrente) seguiría escribiendo
        # en el `_on_log` de ESTE run, que ya no es válido.
        try:
            set_sink_progreso(None)
        except Exception:
            pass
        # Antes de cerrar, esperamos a la sonda: es un hilo corto y así nunca
        # emite `maquina` DESPUÉS del `done` del run (y el test no depende de
        # una carrera). Si por lo que sea se atasca, el `daemon=True` evita que
        # deje la app colgada al salir.
        try:
            _hilo_sonda.join(timeout=15.0)
        except Exception:
            pass
        # El medidor puede no existir si el fallo fue antes de crearlo.
        try:
            medidor.detener()
        except Exception:
            pass
        if _run_log is not None:
            try:
                _run_log.close()
            except Exception:
                pass


def _comprobar_rust(emit: EmitFn) -> bool:
    """Valida SIEMPRE al arrancar `atom_rs` (módulo, ABI y símbolos de todas las
    fases) y lo loguea. Inválido -> `error` visible y False (el llamador aborta,
    sin retroceso a Python)."""
    from atom_core import rust_bridge
    try:
        _rs = rust_bridge.modulo()
        emit("log", f"[rust] atom_rs {_rs.version()} (abi {rust_bridge.ABI_ESPERADA}) "
                    f"fases: {', '.join(rust_bridge.FASES)}")
    except (rust_bridge.RustNoDisponible, ValueError) as e:
        emit("error", f"[rust] {e}")
        return False
    return True


def run_organize(params: dict, emit: EmitFn, advanced: Optional[dict] = None) -> None:
    """Atajo de la pantalla principal: 'Organizar completo' (task split_images).
    La comprobación del flag Rust la hace `run_task` al arrancar."""
    run_task("split_images", params, emit, advanced)
