"""Subida del RESULTADO organizado (salida local) a `gs://plantas_pv_nl/...`.

Fase 1 de «el Organizer sube el resultado al bucket». Reutiliza `cloud_upload`
(XML resumable, MD5, 16 hilos, `ifGenerationMatch=0`); este módulo pone lo
específico: qué ficheros suben y en qué orden (urgencia / normal), qué se puede
sobrescribir, cómo se detectan conflictos y cuándo se dispara solo.

Las reglas de sobrescritura REPLICAN las de la Suite
(`lib/organizer-resultado.js::SUBPREFIJOS_SOBRESCRIBIBLES`): si cambian allí,
cambian aquí. El token que emite la Suite solo permite sobrescribir en `CSVs/`,
`ESTADILLOS/` e `INDICE_*`; el resto da 403, no «pisa en silencio».
"""
from __future__ import annotations

import logging
import sqlite3
import threading
import time
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable

from . import cloud_upload as cu
from .manifiesto import NOMBRE_CARPETA_MANIFIESTO, NOMBRE_FICHERO_MANIFIESTO

logger = logging.getLogger(__name__)

BUCKET_RESULTADO = "plantas_pv_nl"
AMBITO_RESULTADO = "resultado"

MODO_URGENCIA = "urgencia"
MODO_NORMAL = "normal"
MODOS = (MODO_URGENCIA, MODO_NORMAL)

URGENTE = "urgente"
NORMAL = "normal"
# `*_location.csv` / `*_meta.csv` fuera de `CSVs/`: copia de lo que ya sube `CSVs/`.
# Categoría explícita: ni se sube ni cuenta como «sin clasificar».
OMITIDO_DUPLICADO = "omitido_duplicado"

NOMBRE_SIN_ORDENAR = "SIN_ORDENAR"
NOMBRE_MANIFIESTO_SUBIDA = "subida_resultado.json"

# Carpetas que nunca se suben ni cuentan como «sin clasificar».
_EXCLUIDAS = {NOMBRE_CARPETA_MANIFIESTO.lower(), "logs"}

_EXT_FOTO_GENERAL = (".jpg", ".jpeg", ".tif", ".tiff")

# Prefijos (relativos a la salida) donde SE PUEDE sobrescribir. Igual que la Suite.
_SOBRESCRIBIBLES = ("CSVs/", "ESTADILLOS/", "INDICE_")


def es_sobrescribible(rel: str) -> bool:
    return rel.startswith(_SOBRESCRIBIBLES)


def clasificar(rel: str, rels: frozenset | set = frozenset()) -> str | None:
    """`URGENTE` / `NORMAL` / `OMITIDO_DUPLICADO` / `None` para una ruta relativa POSIX de la salida.

    `None` = ni se sube ni se ignora en silencio: `seleccionar` lo cuenta como
    «sin clasificar» y lo avisa. Los `SIN_ORDENAR/` seleccionados por manifiesto
    NO pasan por aquí (los trata `seleccionar`). `rels` = todas las rutas de la salida: un
    `*_meta|location.csv` fuera de `CSVs/` solo es duplicado si su gemelo está en `CSVs/`.
    """
    partes = rel.split("/")
    top, nombre = partes[0], partes[-1]
    bajo = nombre.lower()
    if top.lower() in _EXCLUIDAS:
        return None
    if top == "FOTOS_GENERALES":
        # Fotos de informe, planas y de imagen: urgentes. Destino
        # `<prefijo>FOTOS_GENERALES/<nombre>` (hermana de TERMICA/RGB/CSVs).
        if len(partes) == 2 and not nombre.startswith(".") and bajo.endswith(_EXT_FOTO_GENERAL):
            return URGENTE
        return None
    if top in ("RGB", "TERMICA") and len(partes) >= 2 and bajo.endswith(("_location.csv", "_meta.csv")):
        # Duplicado de CSVs/ SOLO si el gemelo existe; si no, no se pierde en silencio.
        return OMITIDO_DUPLICADO if f"CSVs/{nombre}" in rels else None
    if top == "TERMICA" and len(partes) >= 2:
        if _RE_TERM_URGENTE.search(bajo):
            return URGENTE
        if _RE_TERM_NORMAL.search(bajo):
            return NORMAL
    elif top == "RGB" and len(partes) >= 2:
        # `_z` = modo zoom (H30T). La ingesta de la Suite en RGB/ no filtra sufijo.
        m = _RE_RGB.search(bajo)
        if m:
            return URGENTE if m.group(2) else NORMAL
    elif top == "CSVs":
        if len(partes) == 2 and (bajo.endswith("_meta.csv") or bajo.endswith("_location.csv")):
            return URGENTE
        if len(partes) == 3 and partes[1] == "_criterio":
            return NORMAL
    elif top == "ESTADILLOS" and len(partes) == 2:
        return URGENTE
    elif len(partes) == 1 and nombre.startswith("INDICE_") and bajo.endswith(".xlsx"):
        return NORMAL
    return None


# H30T: sufijo opcional `_point<N>` tras el token (`X_Z_point0_CROP.jpg`).
_RE_RGB = re.compile(r"_(w|v|z)(?:_point\d+)?(_crop)?\.jpg$", re.IGNORECASE)
_RE_TERM_URGENTE = re.compile(r"_t(?:_point\d+)?\.tiff$", re.IGNORECASE)
_RE_TERM_NORMAL = re.compile(r"_t(?:_point\d+)?\.jpg$", re.IGNORECASE)


def nombre_oculto(nombre: str) -> bool:
    return nombre.startswith(".")


def motivo_sin_clasificar(rel: str) -> str:
    """Por qué `clasificar` no reconoce `rel` (texto para la UI y el log)."""
    partes = rel.split("/")
    top = partes[0]
    if top == "FOTOS_GENERALES":
        if len(partes) != 2:
            return "subcarpeta dentro de FOTOS_GENERALES/ (debe ser plana)"
        if nombre_oculto(partes[-1]):
            return "fichero oculto en FOTOS_GENERALES/"
        return "extensión no válida en FOTOS_GENERALES/ (solo jpg/jpeg/tif/tiff)"
    if top in ("RGB", "TERMICA") and partes[-1].lower().endswith(("_location.csv", "_meta.csv")):
        return "CSV sin copia en CSVs/"
    if top in ("RGB", "TERMICA"):
        tipo = cu.tipo_imagen(rel) or top.lower()
        return f"{tipo} sin clasificar (extensión o nombre no reconocido bajo {top}/)"
    if top == "CSVs":
        return "CSV fuera de CSVs/<vuelo>_meta|location.csv y CSVs/_criterio/"
    if top == "ESTADILLOS":
        return "subcarpeta dentro de ESTADILLOS/"
    if len(partes) == 1:
        return "fichero suelto en la raíz que no es INDICE_*.xlsx"
    return f"carpeta {top}/ no reconocida"


def decidir_resto(resumen, encadenar: bool) -> tuple[bool, str]:
    """Tras la pasada de urgentes: `(lanzar_resto, aviso)`. Solo se lanza con urgentes OK y
    la casilla marcada; si no, el aviso dice por qué (nunca silencioso)."""
    if resumen.cancelado:
        return False, "Resto no lanzado: subida cancelada."
    if resumen.fallidas:
        return False, f"Resto no lanzado: urgentes con {len(resumen.fallidas)} fallos"
    if not resumen.ok_bucket:
        return False, f"Resto no lanzado: urgentes incompletas ({resumen.motivo_incompleto()})"
    if not encadenar:
        return False, "Resto no lanzado: desmarcado por el usuario."
    return True, ""


def _abrir_manifiesto_ro(ruta: Path) -> sqlite3.Connection:
    """Conexión de solo lectura que RESPETA el `-wal` (sin `immutable`, que lo ignora y
    ocultaría filas `hecho` si el organizar murió sin checkpoint). Error -> `sqlite3.Error`.

    Destino de solo lectura: `mode=ro` falla («readonly database») al no poder crear el
    `-shm`. Solo si NO hay `-wal` (o está vacío) no hay nada pendiente que ignorar y se
    reintenta con `immutable=1`; con un `-wal` con datos se devuelve un error claro."""
    try:
        return _conectar_ro(f"{ruta.as_uri()}?mode=ro")
    except sqlite3.OperationalError as exc:
        # En un destino de solo lectura SQLite avisa con «readonly database» o, si ya hay un
        # `-wal` que no puede abrir, «unable to open database file».
        if not any(t in str(exc).lower() for t in ("readonly", "unable to open")):
            raise
    wal = ruta.with_name(ruta.name + "-wal")
    try:
        wal_con_datos = wal.is_file() and wal.stat().st_size > 0
    except OSError as exc:
        raise sqlite3.OperationalError(f"no se pudo comprobar {wal.name} ({exc})") from exc
    if wal_con_datos:
        raise sqlite3.OperationalError(MSG_WAL_SOLO_LECTURA)
    return _conectar_ro(f"{ruta.as_uri()}?mode=ro&immutable=1")


MSG_WAL_SOLO_LECTURA = "manifiesto con cambios sin consolidar en destino de solo lectura"


def _conectar_ro(uri: str) -> sqlite3.Connection:
    con = sqlite3.connect(uri, uri=True, timeout=5.0)
    try:
        con.execute("PRAGMA busy_timeout = 5000")
        con.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()  # fuerza el fallo ya
    except sqlite3.Error:
        con.close()
        raise
    return con


def sin_ordenar_ultima_ejecucion(destino: Path) -> tuple[set[str], list[str]]:
    """Rutas relativas (bajo `SIN_ORDENAR/`) de las imágenes que, según el estado
    ACTUAL del manifiesto (de cualquier ejecución), siguen sin asignar (original,
    `_CROP` y TIFF) y se escribieron bien. Una fila `hecho` conserva su
    `ejecucion_id` antiguo aunque siga sin asignar, por eso no se filtra por ejecución.
    El nombre se mantiene por compatibilidad con los consumidores (Task 4).

    Sin manifiesto o ilegible NO se inventa nada: se devuelve vacío + un aviso que
    la UI enseña (sin fallbacks silenciosos).
    """
    destino = Path(destino)
    ruta = destino / NOMBRE_CARPETA_MANIFIESTO / NOMBRE_FICHERO_MANIFIESTO
    if not ruta.is_file():
        return set(), ["Sin manifiesto del organizado: no se pueden subir las imágenes sin asignar."]
    filas: list = []
    try:
        con = _abrir_manifiesto_ro(ruta)
        try:
            filas = con.execute(
                "SELECT ruta_salida_original, ruta_salida_crop, ruta_salida_tiff FROM imagenes "
                "WHERE unassigned = 1 AND estado = 'hecho'").fetchall()
        finally:
            con.close()
    except sqlite3.Error as exc:
        return set(), [f"No se pudo leer el manifiesto ({exc}): no se suben las imágenes sin asignar."]
    base = destino.resolve()
    rels: set[str] = set()
    for fila in filas:
        for ruta_s in fila:
            if not ruta_s:
                continue
            try:
                rel = Path(ruta_s).resolve().relative_to(base).as_posix()
            except (ValueError, OSError):
                continue  # fuera de la salida (gs://, otro disco): no es de esta carpeta
            if rel.split("/")[0] == NOMBRE_SIN_ORDENAR and (base / rel).is_file():
                rels.add(rel)
    if filas and not rels:
        return rels, ["El manifiesto tiene imágenes sin asignar pero ninguna está bajo esta carpeta "
                      "(¿se movió el destino o cambió de unidad?): no se suben."]
    return rels, []


AVISO_CSV_DESACTIVADO = "CSV meta/location desactivado: no se exige el CSV de cada vuelo."

_PB_GENERALES = frozenset({"GENERALES", "GENERAL", "FOTOS GENERALES", "FOTOS_GENERALES"})


def vuelos_del_manifiesto(destino) -> tuple[list[tuple[str, str]], str]:
    """`([(pb, vuelo)], error)` de las imágenes ya hechas y asignadas del manifiesto
    (`imagenes.estado='hecho'`), sin el PB «generales» (no genera CSV). `vuelo` puede ser ''.

    Sin `manifiesto.db` o ilegible NO se devuelve «nada que comprobar»: se devuelve un
    `error` visible y quien llama no da la subida por buena."""
    ruta = Path(destino) / NOMBRE_CARPETA_MANIFIESTO / NOMBRE_FICHERO_MANIFIESTO
    if not ruta.is_file():
        return [], (f"No existe {NOMBRE_CARPETA_MANIFIESTO}/{NOMBRE_FICHERO_MANIFIESTO} en el destino: "
                    "no se puede comprobar que estén todos los PB.")
    try:
        con = _abrir_manifiesto_ro(ruta)
        try:
            filas = con.execute(
                "SELECT DISTINCT pb, COALESCE(vuelo, '') FROM imagenes "
                "WHERE estado = 'hecho' AND unassigned = 0 AND pb IS NOT NULL AND TRIM(pb) <> ''").fetchall()
        finally:
            con.close()
    except sqlite3.Error as exc:
        return [], f"No se pudo leer el manifiesto ({exc}): no se puede comprobar que estén todos los PB."
    out = sorted({(str(pb).strip(), str(v).strip()) for pb, v in filas
                  if str(pb).strip().upper() not in _PB_GENERALES})
    return out, ""


def imagenes_sin_terminar(destino) -> tuple[int, list[str], str]:
    """`(n, pbs, error)` de las filas del manifiesto aún `pendiente`/`fallido`/`en_curso`
    (un organizar cancelado o roto), sin el PB «generales». `pbs` = `["PB3", ...]` (las
    filas sin PB, p. ej. sin asignar, cuentan en `n` pero no aportan nombre)."""
    ruta = Path(destino) / NOMBRE_CARPETA_MANIFIESTO / NOMBRE_FICHERO_MANIFIESTO
    try:
        con = _abrir_manifiesto_ro(ruta)
        try:
            filas = con.execute(
                "SELECT COALESCE(pb, ''), ruta_origen, estado, COALESCE(motivo_fallo, '') FROM imagenes "
                "WHERE estado IN ('pendiente', 'fallido', 'en_curso')").fetchall()
        finally:
            con.close()
    except sqlite3.Error as exc:
        return 0, [], f"No se pudo leer el manifiesto ({exc}): no se puede comprobar que el organizado terminó."
    # Destino acumulado (multi-día): cuenta CUALQUIER fila pendiente/en curso/fallida del
    # manifiesto, sea de la ejecución que sea (lo pendiente de ayer también deja el PB a medias).
    # Solo se excluyen las vetadas por colisión (`apply._vetar_sobrescrituras`): rechazo deliberado.
    n = 0
    pbs: set[str] = set()
    for pb, ruta_o, estado, motivo in filas:
        pb = str(pb).strip()
        if pb.upper() in _PB_GENERALES:
            continue
        if estado == "fallido" and str(motivo).startswith("No se sobrescribe"):
            continue
        n += 1
        if pb:
            pbs.add(pb)
    orden = sorted(pbs, key=lambda x: (not x.isdigit(), int(x) if x.isdigit() else 0, x))
    return n, [f"PB{p}" for p in orden], ""


def _plan_con_pb(items, prefijo: str) -> bool:
    """¿Alguna ruta del plan está bajo una carpeta `PB…` (imágenes de un PB)?"""
    pref = prefijo.strip("/") + "/"
    for it in items:
        rel = it.remote[len(pref):] if it.remote.startswith(pref) else it.remote
        if any(c.upper().startswith("PB") for c in rel.split("/")[:-1]):
            return True
    return False


def comprobar_pbs(vuelos, items, frescos: dict | None, prefijo: str,
                  exigir_csv: bool = True) -> tuple[list[str], list[str]]:
    """`(pbs_faltantes, csv_faltantes)` del organizado frente a lo que se sube.

    - PB del manifiesto sin ninguna carpeta `PB<n>`/`PB<n>_…` en las rutas del plan.
    - Vuelo `PB<n>_V<m>` sin `CSVs/PB<n>_V<m>_meta.csv` ni `_location.csv` en el bucket
      (`frescos` = listado fresco tras subir; `None` = no comprobable, no se mira).
      `exigir_csv=False` (meta/location desactivado en el organizado): no se exige ningún CSV.
    Misma regla que la Suite (`lib/gcs/vuelos.js`): sin esos CSV el PB no aparece."""
    pref = prefijo.strip("/") + "/"
    comps: set[str] = set()  # componentes de carpeta completos (un PB puede llevar `_`)
    hijos: set[tuple[str, str]] = set()  # (carpeta padre, carpeta de vuelo) en minúsculas
    for it in items:
        rel = it.remote[len(pref):] if it.remote.startswith(pref) else it.remote
        carpetas = [comp.casefold() for comp in rel.split("/")[:-1]]
        comps.update(carpetas)
        hijos.update(zip(carpetas, carpetas[1:]))

    def _hay_pb(pb: str) -> bool:
        # Carpetas reales (`indice._nombre_carpeta_vuelo`): `PB<pb>`, `PB<pb>_V<n>[_<sufijo>]` o,
        # con `include_v=False` (gui.py), la legacy `PB<pb>_<n>[_<sufijo>]`. La legacy solo cuenta
        # BAJO la carpeta `PB<pb>` (si no, `PB1_2` sería ambiguo con el PB «1_2»).
        base = f"pb{pb}".casefold()
        if any(c == base or c.startswith(base + "_v") for c in comps):
            return True
        legacy = re.compile(rf"^{re.escape(base)}_\d+(?:_.*)?$")
        return any(padre == base and legacy.match(c) for padre, c in hijos)
    pbs = sorted({pb for pb, _v in vuelos}, key=lambda x: (not x.isdigit(), int(x) if x.isdigit() else 0, x))
    # Sin térmica en lo que se sube (misma regla que `verificar_por_pb`/`motivo_par`: un PB sin
    # par RGB+térmica no está listo) el PB también se da por faltante.
    pares = contar_pares(it.remote[len(pref):] if it.remote.startswith(pref) else it.remote
                         for it in items)
    pbs_falta = [f"PB{pb}" for pb in pbs
                 if not _hay_pb(pb) or pares.get(f"PB{norm_pb(pb)}", {}).get("termica", 0) == 0]
    csv_falta: list[str] = []
    if frescos is not None and exigir_csv:
        base = (pref + "CSVs/").casefold()
        nombres = {k.casefold()[len(base):] for k in frescos
                   if k.casefold().startswith(base) and "/" not in k[len(base):]}
        for pb, v in vuelos:
            if not v or f"PB{pb}" in pbs_falta:
                continue  # un PB que falta entero ya se avisa como PB
            et = f"PB{pb}_V{v}".casefold()
            if f"{et}_meta.csv" not in nombres and f"{et}_location.csv" not in nombres:
                csv_falta.append(f"PB{pb}_V{v}")
    return pbs_falta, csv_falta


def csv_nombre_no_reconocido(vuelos_csv, frescos: dict | None, prefijo: str) -> dict[str, list[str]]:
    """Para cada vuelo (`PB1_V1`) sin CSV válido, los CSV del bucket que SÍ lo nombran pero con
    un nombre que la Suite no reconoce (`PB1_V1_<fecha>_meta.csv`, `<fecha>_PB1_V1_meta.csv`):
    su regex exige `^PB.+?_V\\d+_(meta|location).csv$` exacto."""
    if not frescos:
        return {}
    base = prefijo.strip("/") + "/CSVs/"
    nombres = [k[len(base):] for k in frescos
               if k.casefold().startswith(base.casefold()) and "/" not in k[len(base):]
               and k.casefold().endswith(".csv")]
    out: dict[str, list[str]] = {}
    for etq in vuelos_csv:
        pat = re.compile(rf"(^|_){re.escape(etq)}(_|\.)", re.I)
        malos = sorted(n for n in nombres if pat.search(n)
                       and n.casefold().endswith(("_meta.csv", "_location.csv")))
        if malos:
            out[etq] = malos
    return out


@dataclass
class Seleccion:
    urgentes: list = field(default_factory=list)
    resto: list = field(default_factory=list)
    sin_clasificar: int = 0
    sin_clasificar_lista: list = field(default_factory=list)  # [{ruta, motivo}]
    omitidos_duplicado: int = 0
    avisos: list = field(default_factory=list)
    errores_escaneo: list = field(default_factory=list)  # rutas que el escaneo no pudo leer
    # TODO el árbol local que `build_plan` escaneó (excepto `.organizado`/logs, ya fuera del
    # escaneo): urgentes + resto + sin_clasificar + omitidos_duplicado. Para comparar un PB
    # completo (RGB+térmica) contra el bucket hace falta ver también lo que NO se sube.
    todos: list = field(default_factory=list)


def seleccionar(destino, prefijo: str) -> Seleccion:
    """Recorre la salida con `build_plan` (sin filtro de extensiones) y reparte."""
    destino = Path(destino)
    plan = cu.build_plan(destino, prefijo, suffixes=())  # () = sin filtro; ya salta `.organizado`
    sin_ord, avisos = sin_ordenar_ultima_ejecucion(destino)
    sel = Seleccion(avisos=list(avisos), errores_escaneo=list(plan.errores_escaneo))
    if sel.errores_escaneo:
        sel.avisos.append(f"{len(sel.errores_escaneo)} ruta(s) no se pudieron leer al escanear y NO "
                          f"están en el plan (p. ej. {sel.errores_escaneo[0]}).")
    rels = frozenset(i.local.relative_to(destino).as_posix() for i in plan.items)
    for item in plan.items:
        rel = item.local.relative_to(destino).as_posix()
        top = rel.split("/")[0]
        if rel in sin_ord:
            sel.resto.append(item)
            continue
        if top.lower() in _EXCLUIDAS or top == NOMBRE_SIN_ORDENAR:
            continue
        sel.todos.append(item)
        clase = clasificar(rel, rels)
        if clase == URGENTE:
            sel.urgentes.append(item)
        elif clase == NORMAL:
            sel.resto.append(item)
        elif clase == OMITIDO_DUPLICADO:
            sel.omitidos_duplicado += 1
        else:
            sel.sin_clasificar += 1
            sel.sin_clasificar_lista.append({"ruta": rel, "motivo": motivo_sin_clasificar(rel),
                                             "pb": pb_de(rel), "tipo": cu.tipo_imagen(rel) or ""})
            logger.warning("resultado: sin clasificar %s", rel)
    if sel.omitidos_duplicado:
        logger.info("resultado: %d *_location/_meta.csv fuera de CSVs/ omitidos (duplicados de CSVs/)",
                    sel.omitidos_duplicado)
    if sel.sin_clasificar:
        sel.avisos.append(f"{sel.sin_clasificar} fichero(s) sin clasificar: no se suben (ver log).")
    return sel


def escribir_sin_clasificar_csv(destino, lista: list[dict], *, ahora=None) -> str:
    """Lista COMPLETA de `sin_clasificar_lista` en `<destino>/LOGS/SIN_CLASIFICAR_<ts>.csv`
    (el panel solo enseña 10 ejemplos; aquí no se pierde ninguno). Lanza `OSError` si no se
    puede escribir: lo decide quien llama si eso frena el aviso o no (nunca en silencio)."""
    import csv
    import time as _time
    carpeta = Path(destino) / "LOGS"
    carpeta.mkdir(parents=True, exist_ok=True)
    ts = ahora or _time.strftime("%Y%m%dT%H%M%S")
    ruta = carpeta / f"SIN_CLASIFICAR_{ts}.csv"
    with open(ruta, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow(["pb", "tipo", "ruta", "motivo"])
        for x in lista:
            w.writerow([x.get("pb", ""), x.get("tipo", ""), x.get("ruta", ""), x.get("motivo", "")])
    return str(ruta)


# ---------------------------------------------------------------------------
# Parte 2: partición, proveedor y subida
# ---------------------------------------------------------------------------

MAX_PAGINAS_RESULTADO = 2000


class SubidaResultadoError(RuntimeError):
    """Fallo de la subida del resultado que la UI debe enseñar tal cual."""


class SinManifiestoError(SubidaResultadoError):
    """Ni la carpeta elegida ni sus padres tienen `.organizado/manifiesto.db`."""


class OrganizadoSinTerminarError(SubidaResultadoError):
    """El organizado de la carpeta aún no ha terminado (filas pendiente/en_curso/fallido, o
    falta el CSV meta/location de algún vuelo): NO se sube nada. Un plan armado a mitad de
    organizar se queda corto de PB enteros (su térmica, su CSV) sin que la subida lo note
    hasta verificar al final; aquí se corta ANTES de tocar la red, para manual, cola y
    auto-subida por igual (todas pasan por `subir_resultado`)."""


def organizado_sin_terminar(destino, exigir_csv: bool = True) -> str:
    """Motivo (no vacío) si el organizado de `destino` NO ha terminado: filas del manifiesto
    aún `pendiente`/`en_curso`/`fallido` (un PB a medias, como el que deja un organizar
    cortado). "" si está todo listo.

    Solo mira el ESTADO de las filas, no si el CSV ya se escribió: lo del CSV ya lo exige
    `comprobar_pbs` tras subir (`pbs_faltantes`/`csv_faltantes`), que compara contra el
    BUCKET (no contra el disco) y por eso tolera que el CSV se genere en un paso posterior
    del organizado sin que la fila deje de estar `hecho`."""
    n, pbs, error = imagenes_sin_terminar(destino)
    if error:
        return error
    if n > 0:
        return (f"organizado sin terminar: {n} {'imagen' if n == 1 else 'imágenes'} "
                f"pendiente/en_curso/fallido{' (' + ', '.join(pbs) + ')' if pbs else ''}.")
    sin_csv = _pbs_sin_csv_local(destino) if exigir_csv else []
    if sin_csv:
        return f"organizado sin terminar: {', '.join(sin_csv)} sin CSV meta/location."
    return ""


def _pbs_sin_csv_local(destino) -> list[str]:
    """PB (`["PB3", ...]`) con algún vuelo hecho en el manifiesto sin `CSVs/PBn_Vm_meta.csv` ni
    `_location.csv` en disco: el organizado no escribió su CSV y la Suite no lo mostraría.
    Si el manifiesto no se puede leer no dice nada (ya lo avisa `imagenes_sin_terminar`)."""
    vuelos, error = vuelos_del_manifiesto(destino)
    if error:
        return []
    carpeta = Path(destino) / "CSVs"
    try:
        nombres = {p.name.casefold() for p in carpeta.iterdir()} if carpeta.is_dir() else set()
    except OSError:
        nombres = set()
    faltan = {pb for pb, v in vuelos if v
              and f"PB{pb}_V{v}_meta.csv".casefold() not in nombres
              and f"PB{pb}_V{v}_location.csv".casefold() not in nombres}
    return [f"PB{pb}" for pb in sorted(faltan, key=lambda x: (not x.isdigit(), int(x) if x.isdigit() else 0, x))]


MAX_ASCENSO_RAIZ = 3  # niveles máximos que se sube buscando el manifiesto


def resolver_raiz(destino) -> tuple[Path, str]:
    """Raíz real de la salida organizada: la carpeta elegida o, si no tiene
    `.organizado/manifiesto.db`, el primer ancestro que sí (p. ej. el usuario eligió
    `.../ESTADILLOS`). Devuelve `(raiz, aviso)`; `aviso` vacío si no hubo ajuste.
    Sin manifiesto en ninguna: `SinManifiestoError` (no se sube nada a ciegas)."""
    destino = Path(destino).resolve()
    marca = Path(NOMBRE_CARPETA_MANIFIESTO) / NOMBRE_FICHERO_MANIFIESTO
    for cand in (destino, *destino.parents[:MAX_ASCENSO_RAIZ]):
        if (cand / marca).is_file():
            if cand == destino:
                return destino, ""
            return cand, f"Raíz ajustada a {cand}: la carpeta elegida ({destino}) está dentro de una salida organizada."
    raise SinManifiestoError(
        f"No hay manifiesto del organizado (.organizado/manifiesto.db) en {destino} ni en las "
        f"{MAX_ASCENSO_RAIZ} carpetas superiores: elige la carpeta raíz de la salida organizada. No se sube.")


@dataclass
class Particion:
    pendientes: list = field(default_factory=list)
    hechos: list = field(default_factory=list)
    conflictos: list = field(default_factory=list)  # [(remote, motivo)]


def _necesita_md5(item: cu.UploadItem, remoto: cu.RemoteObject, manifest: cu.Manifest) -> bool:
    """¿Hace falta leer el fichero del disco para decidir «mismo contenido»?"""
    if remoto.size != item.size or not remoto.md5:
        return False
    return not (manifest.is_done(item) and manifest.md5_de(item) == remoto.md5)


def _mismo_contenido(item: cu.UploadItem, remoto: cu.RemoteObject, manifest: cu.Manifest,
                     md5_local: str | None = None) -> bool:
    """¿El objeto del bucket ES este fichero? Tamaño primero (gratis), luego MD5.

    Evita releer el disco: si el manifiesto recuerda el MD5 de cuando se subió y el
    fichero no ha cambiado (tamaño+mtime), basta compararlo con el del bucket. Un
    objeto sin `md5Hash` (compuesto) solo se puede comparar por tamaño.
    `md5_local` es el MD5 ya calculado (en paralelo) por `particionar`."""
    if remoto.size != item.size:
        return False
    if not remoto.md5:
        return True
    if manifest.is_done(item) and manifest.md5_de(item) == remoto.md5:
        return True
    if md5_local is None:
        md5_local = cu._file_md5_b64(item.local)
    return md5_local == remoto.md5


def _calcular_md5s(items, remotos: dict, manifest: cu.Manifest, concurrency: int,
                   on_progreso: Callable[[int, int], None] | None) -> dict:
    """MD5 en paralelo de los ficheros que lo necesitan. Clave: `item.remote`.

    Un error de lectura se propaga (no se da por «distinto» ni «igual» en silencio).
    El progreso se emite como mucho una vez por segundo y siempre al terminar."""
    todo = [it for it in items
            if (r := remotos.get(it.remote)) is not None and _necesita_md5(it, r, manifest)]
    md5s: dict[str, str] = {}
    if not todo:
        return md5s
    total = len(todo)
    ultimo = 0.0
    with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
        for n, (it, md5) in enumerate(
                zip(todo, pool.map(lambda i: cu._file_md5_b64(i.local), todo)), 1):
            md5s[it.remote] = md5
            if on_progreso is not None:
                ahora = time.monotonic()
                if n == total or ahora - ultimo >= 1.0:
                    ultimo = ahora
                    on_progreso(n, total)
    return md5s


def particionar(items, remotos: dict, manifest: cu.Manifest, prefijo: str, *,
                concurrency: int = cu.DEFAULT_CONCURRENCY,
                on_progreso: Callable[[int, int], None] | None = None,
                forzar: bool = False) -> Particion:
    """Parte `items` en pendientes / hechos / conflictos cruzando local y bucket.

    - No existe en el bucket → pendiente.
    - Mismo contenido → hecho (no se resube nada).
    - Contenido distinto: si es sobrescribible (`CSVs/`, `ESTADILLOS/`, `INDICE_*`) →
      pendiente con `sobrescribir=True`; si no → CONFLICTO, nunca se pisa.

    Los MD5 que haga falta calcular se calculan en paralelo (`concurrency` hilos);
    `on_progreso(hechos, total)` se llama durante esa fase (≤1/s).

    `forzar=True` («Sobrescribir todo»): TODO va a pendientes, sin comparar MD5 ni marcar
    conflictos; los que ya existen en el bucket llevan `sobrescribir=True` (sin
    `ifGenerationMatch=0`). Sin el flag el comportamiento es el de siempre.
    """
    items = list(items)
    pref = prefijo.strip("/") + "/"
    p = Particion()
    if forzar:
        for it in items:
            p.pendientes.append(replace(it, sobrescribir=True) if remotos.get(it.remote) is not None else it)
        return p
    md5s = _calcular_md5s(items, remotos, manifest, concurrency, on_progreso)
    for it in items:
        remoto = remotos.get(it.remote)
        if remoto is None:
            p.pendientes.append(it)
        elif _mismo_contenido(it, remoto, manifest, md5s.get(it.remote)):
            p.hechos.append(it)
        elif es_sobrescribible(it.remote[len(pref):]):
            p.pendientes.append(replace(it, sobrescribir=True))
        else:
            p.conflictos.append((it.remote, "ya existe en el bucket con otro contenido (no se sobrescribe)"))
    return p


MOTIVO_SIN_CREDENCIAL = ("Subir el resultado al bucket exige entrar con Google o con usuario "
                         "y contraseña de ATOM Suite.")
MOTIVO_SIN_CREDENCIAL_BROKER = ("Subir el resultado no se puede hacer con el emparejamiento de la Pi/broker: "
                                "entra con Google o con usuario y contraseña de ATOM Suite.")


def credencial_resultado(auth) -> dict:
    """`{ok, tipo:'google'|'password'|None, usuario, reason}`. Sin red."""
    if auth is None:
        return {"ok": False, "tipo": None, "usuario": None,
                "reason": "No hay sesión iniciada: entra con Google o con usuario y contraseña."}
    if getattr(auth, "es_password", False):
        tipo = "password"
    elif getattr(auth, "es_google", False):
        tipo = "google"
    else:
        reason = (MOTIVO_SIN_CREDENCIAL_BROKER if getattr(auth, "es_broker", False)
                  else "No hay sesión iniciada: entra con Google o con usuario y contraseña.")
        return {"ok": False, "tipo": None, "usuario": None, "reason": reason}
    ident = getattr(auth, "identity", None)
    usuario = getattr(ident, "email", None) or getattr(ident, "nombre", None)
    return {"ok": True, "tipo": tipo, "usuario": usuario, "reason": ""}


class ProveedorResultado(cu.GcsOAuthProvider):
    """`GcsOAuthProvider` hacia `plantas_pv_nl` con el token `ambito:'resultado'`.

    A diferencia del modo password «crudo», este token SÍ puede sobrescribir en las
    carpetas permitidas (regla objectAdmin de la Suite), así que `solo_crear` es False:
    `reconciliar` no rechazará los items con `sobrescribir=True`.
    """

    solo_crear = False

    def __init__(self, auth, inspeccion_id: int, forzar: bool = False):
        if not (getattr(auth, "es_password", False) or getattr(auth, "es_google", False)):
            raise SubidaResultadoError(MOTIVO_SIN_CREDENCIAL_BROKER if getattr(auth, "es_broker", False)
                                       else MOTIVO_SIN_CREDENCIAL)
        super().__init__(BUCKET_RESULTADO, auth, inspeccion_id=int(inspeccion_id), ambito=AMBITO_RESULTADO,
                         forzar=bool(forzar))

    soporta_progreso_listado = True

    def listar_remotos(self, prefix: str, on_pagina=None):
        """Inventario SIN el tope de 50.000 de los crudos: 2.000 páginas (2 M de
        objetos). Si aun así se trunca lanza `ListadoTruncado` (no verificable).
        `on_pagina(objetos, paginas)` = progreso del listado."""
        return cu.listar_objetos_remotos(
            self.bucket, prefix, self.auth, base=self.base,
            token_prefix=self.prefix or prefix, inspeccion_id=self.inspeccion_id,
            planta_id=self.planta_id, ambito=self.ambito,
            max_paginas=MAX_PAGINAS_RESULTADO, estricto=True, on_pagina=on_pagina)

    def prefijo_destino(self) -> str:
        """Prefijo decidido por la Suite (pide el token si aún no lo hay)."""
        return self.auth.prefijo_resultado(self.inspeccion_id, forzar=self.forzar)


_RE_VUELO = re.compile(r"^PB\d+_V\d+", re.IGNORECASE)


def tipo_de(rel: str) -> str:
    """Tipo legible de un fichero del resultado (para las métricas de la subida)."""
    partes = rel.split("/")
    top, bajo = partes[0], partes[-1].lower()
    if top == "TERMICA":
        return "tiff_termica" if bajo.endswith(".tiff") else "termica_jpg"
    if top == "RGB":
        return "rgb_crops" if "_crop" in bajo else "rgb"
    if top == "CSVs":
        return "csv"
    if top == "ESTADILLOS":
        return "estadillos"
    return "otros"


def _vuelos_de(rels) -> set:
    return {p for r in rels for p in r.split("/") if _RE_VUELO.match(p)}


def _vuelo_de(rel: str) -> str | None:
    """Vuelo (`PBx_Vy…`) al que pertenece una ruta, o None (ESTADILLOS, INDICE_…)."""
    for p in rel.split("/"):
        m = _RE_VUELO.match(p)
        if m:
            return m.group(0).upper()
    return None


# Id COMPLETO del PB: `PB1`, `PB1_V2[_suf]` -> «1»; `PB1_2` y `PB1_2_V1` -> «1_2» (un PB con `_` en
# el nombre NO es el PB 1). La carpeta legacy `PB1/PB1_2` cuenta como PB1 (gana el primer componente).
_RE_PB_ID = re.compile(r"^PB(\d[^/]*?)(?:_V\d+(?:_.*)?)?$", re.IGNORECASE)
GRUPO_GENERAL = "General"


def norm_pb(pb: str) -> str:
    """Id de PB normalizado (`01` -> `1`, `1_2` igual) para comparar el del manifiesto con el de rutas."""
    pb = str(pb).strip()
    return str(int(pb)) if pb.isdigit() else pb


def pb_de(rel: str) -> str:
    """Grupo PB (`PB17`, `PB1_2`) de una ruta relativa (carpeta `PBn` o `PBn_Vm…`); sin PB → 'General'."""
    for p in rel.split("/")[:-1]:
        m = _RE_PB_ID.match(p)
        if m:
            return f"PB{norm_pb(m.group(1))}"
    return GRUPO_GENERAL


class ProgresoPorPB:
    """Desglose en vivo por PB: ficheros/bytes hechos frente a total y fallidas.

    Hilo-seguro (`on_item` llega del hilo principal de `upload_plan`, `emitir` de cualquiera).
    Un fichero cuenta una sola vez (hecho o fallido), aunque se notifique repetido.
    """

    def __init__(self, items, prefijo: str):
        self._pref = prefijo.strip("/") + "/"
        self._lock = threading.Lock()
        self._g: dict = {}
        self._visto: set = set()
        for it in items:
            g = self._grupo(it)
            g["ficheros_total"] += 1
            g["bytes_total"] += max(0, it.size)

    def _grupo(self, it) -> dict:
        r = it.remote[len(self._pref):] if it.remote.startswith(self._pref) else it.remote
        pb = pb_de(r)
        return self._g.setdefault(pb, {"pb": pb, "ficheros_hechos": 0, "ficheros_total": 0,
                                       "bytes_done": 0, "bytes_total": 0, "fallidas": 0})

    def marcar(self, it, ok: bool = True) -> None:
        with self._lock:
            if it.remote in self._visto:
                return
            self._visto.add(it.remote)
            g = self._grupo(it)
            if ok:
                g["ficheros_hechos"] += 1
                g["bytes_done"] += max(0, it.size)
            else:
                g["fallidas"] += 1

    def lista(self) -> list[dict]:
        def clave(g):
            m = re.match(r"PB(\d+)$", g["pb"])
            return (0, int(m.group(1))) if m else (1, 0)
        with self._lock:
            out = []
            for g in sorted(self._g.values(), key=clave):
                # `terminado` = todos los ficheros transferidos SIN ningún fallo (un PB con todo
                # fallido ya NO es «terminado»). No es «subido»: eso solo lo dice `estado == ok`
                # tras verificar contra el bucket (`verificar_por_pb`).
                completo = (g["ficheros_total"] > 0 and g["fallidas"] == 0
                            and g["ficheros_hechos"] >= g["ficheros_total"])
                out.append({**g, "terminado": completo,
                            "estado": PB_FALLO if g["fallidas"] > 0 else PB_EN_CURSO})
            return out


PB_OK = "ok"
PB_FALLO = "fallo"
PB_SIN_VERIFICAR = "sin_verificar"
PB_EN_CURSO = "en_curso"  # solo en vivo, antes de la verificación final


_RE_RGB_BASE = re.compile(r"_w(?:_point\d+)?\.jpe?g$", re.IGNORECASE)  # par 1:1 de la térmica (la Z va aparte)
_RE_TERM_BASE = re.compile(r"_t(?:_point\d+)?\.tiff?$", re.IGNORECASE)


def contar_pares(rels) -> dict[str, dict]:
    """`{PBn: {rgb, termica, rgb_base, termica_base}}` de rutas relativas al prefijo. `rgb`/`termica`
    = cualquier imagen del tipo (presencia); `*_base` = las que forman el par 1:1 (RGB `_W` sin
    `_CROP` y térmica `_T.tiff`) para cuadrar recuentos."""
    out: dict[str, dict] = {}
    for rel in rels:
        t = cu.tipo_imagen(rel)
        if t is None:
            continue
        pb = pb_de(rel)
        if pb == GRUPO_GENERAL:
            continue
        d = out.setdefault(pb, {"rgb": 0, "termica": 0, "rgb_base": 0, "termica_base": 0, "rgb_crop": 0})
        nombre = rel.rsplit("/", 1)[-1]
        if t == cu.TIPO_RGB:
            d["rgb"] += 1
            d["rgb_crop"] += "_crop" in nombre.casefold()
            d["rgb_base"] += bool(_RE_RGB_BASE.search(nombre))
        else:
            d["termica"] += 1
            d["termica_base"] += bool(_RE_TERM_BASE.search(nombre))
    return out


def motivo_par(local: dict | None, bucket: dict | None, normal: bool) -> str:
    """Regla de pares RGB+térmica 1:1 de UN PB: «» si cuadra; si no, el motivo («falta térmica»,
    «falta RGB» o recuentos distintos), indicando dónde (local / bucket). El recuento solo se
    exige en modo normal: en urgencia se sube la térmica `.tiff` y solo los `_CROP` del RGB."""
    motivos = []
    for donde, d in (("en local", local), ("en el bucket", bucket)):
        if d is None:
            continue
        if d["rgb"] > 0 and d["termica"] == 0:
            motivos.append(f"falta térmica {donde} (RGB {d['rgb']}, térmica 0)")
        elif d["termica"] > 0 and d["rgb"] == 0:
            if d is bucket and not normal and not (local or {}).get("rgb_crop", 0):
                continue  # urgencia: el bucket solo lleva térmica y RGB `_CROP`; sin `_CROP` locales no hay RGB que exigir
            motivos.append(f"falta RGB {donde} (térmica {d['termica']}, RGB 0)")
        elif normal and d["rgb_base"] != d["termica_base"]:
            motivos.append(f"recuentos RGB/térmica no cuadran {donde} (RGB {d['rgb_base']} vs térmica {d['termica_base']})")
    return "; ".join(motivos)


def verificar_por_pb(progreso: list[dict], items, frescos: dict | None, pref: str, *,
                     locales=None, normal: bool = False) -> list[dict]:
    """Estado FINAL por PB: `ok` solo con 0 fallidas, todos los ficheros hechos Y verificados en
    el bucket (misma lógica que `inspeccionar_destino`: pendientes==0 y distintos==0 por clave
    + tamaño). `fallo` si hay fallidas, pendientes o distintos. `sin_verificar` si no se pudo
    listar el bucket (`frescos is None`) y no hay ya un fallo seguro. Nunca `ok` sin listado.

    Regla de pares RGB+térmica (`motivo_par`): un PB con un tipo al que le falta el otro, o con
    recuentos que no cuadran, en local (`locales` = TODA la selección del disco) o en el bucket,
    es `fallo` aunque sus ficheros del plan estén perfectos. Los PB que solo aparecen en el
    bucket o en local (fuera del plan) también salen, como fila `fallo`."""
    rel = lambda k: k[len(pref):] if k.startswith(pref) else k  # noqa: E731
    par_local = contar_pares(rel(it.remote) for it in (locales if locales is not None else items))
    par_bucket = contar_pares(rel(k) for k in frescos) if frescos is not None else {}
    progreso = list(progreso)
    conocidos = {g["pb"] for g in progreso}
    for pb in sorted((set(par_local) | set(par_bucket)) - conocidos, key=_clave_pb):
        progreso.append({"pb": pb, "ficheros_hechos": 0, "ficheros_total": 0, "bytes_done": 0,
                         "bytes_total": 0, "fallidas": 0})
    bucket = {}
    if frescos is not None:
        bucket = {g["pb"]: g for g in _desglose_por_pb(items, frescos, pref) if g["locales"] > 0}
    out = []
    for g in progreso:
        pb = g["pb"]
        v = bucket.get(pb)
        pend = v["pendientes"] if v else 0
        dist = v["distintos"] if v else 0
        faltan = max(0, g["ficheros_total"] - g["ficheros_hechos"] - g["fallidas"])
        par = motivo_par(par_local.get(pb), par_bucket.get(pb) if frescos is not None else None, normal)
        if g["fallidas"] > 0 or pend > 0 or dist > 0 or faltan > 0 or par:
            estado = PB_FALLO
        elif frescos is None:
            estado = PB_SIN_VERIFICAR
        else:
            estado = PB_OK
        out.append({**g, "terminado": estado == PB_OK, "estado": estado,
                    "pendientes": pend, "distintos": dist, "sin_intentar": faltan, "motivo_par": par,
                    "verificado": frescos is not None})
    return out


def _desglose(items, prefijo: str) -> tuple[dict, dict]:
    """`(por_tipo, por_vuelo)` con ficheros/bytes. Sin vuelo identificable no entra en `por_vuelo`."""
    pref = prefijo.strip("/") + "/"
    por_tipo: dict = {}
    por_vuelo: dict = {}
    for it in items:
        r = it.remote[len(pref):] if it.remote.startswith(pref) else it.remote
        tam = max(0, it.size)
        d = por_tipo.setdefault(tipo_de(r), {"ficheros": 0, "bytes": 0})
        d["ficheros"] += 1
        d["bytes"] += tam
        v = _vuelo_de(r)
        if v:
            dv = por_vuelo.setdefault(v, {"ficheros": 0, "bytes": 0})
            dv["ficheros"] += 1
            dv["bytes"] += tam
    return por_tipo, por_vuelo


def _metricas_grupo(items, prefijo: str) -> dict:
    """Ficheros/bytes por tipo y nº de vuelos (carpetas PBx_Vy) de una lista de items."""
    pref = prefijo.strip("/") + "/"
    rels = [it.remote[len(pref):] if it.remote.startswith(pref) else it.remote for it in items]
    por_tipo, _ = _desglose(items, prefijo)
    return {"por_tipo": por_tipo, "vuelos": len(_vuelos_de(rels))}


@dataclass
class Contador:
    total: int = 0
    hechos: int = 0
    pendientes: int = 0


@dataclass
class ResumenResultado:
    modo: str
    prefijo: str
    urgentes: Contador = field(default_factory=Contador)
    resto: Contador = field(default_factory=Contador)
    conflictos: list = field(default_factory=list)
    fallidas: list = field(default_factory=list)
    avisos: list = field(default_factory=list)
    sin_clasificar: int = 0
    sin_clasificar_lista: list = field(default_factory=list)  # [{ruta, motivo}]
    cancelado: bool = False
    simulado: bool = False
    # Objetos que `upload_plan` devolvió como "cancelado" SIN que `should_stop`
    # lo pidiera (subida cortada por otra causa): no son `fallidas`, pero faltan.
    cancelados: list = field(default_factory=list)
    # Verificación fresca contra el bucket tras subir: lo que falta o difiere
    # (`[(remote, motivo)]`) y si se pudo comprobar (False = no se pudo listar).
    faltantes: list = field(default_factory=list)
    verificado: bool = True
    # El listado del bucket no cabió (truncado): ni ok ni re-encolable.
    truncado: bool = False
    # Métricas de la pasada: {duracion_s, urgentes|resto: {subidos, omitidos, pendientes,
    # bytes_subidos, bytes_omitidos, por_tipo, vuelos}, conflictos_n}.
    metricas: dict = field(default_factory=dict)
    # Completitud frente a lo que el organizado detectó (manifiesto.db): PB (`PB3`) con
    # imágenes hechas que no están en el plan, vuelos (`PB3_V1`) sin `CSVs/<vuelo>_meta|location.csv`
    # en el bucket (la Suite no muestra un PB sin ellos) y, si el manifiesto no se pudo
    # leer, el motivo (nunca se da OK sin poder comprobarlo).
    pbs_faltantes: list = field(default_factory=list)
    csv_faltantes: list = field(default_factory=list)
    csv_nombre_invalido: dict = field(default_factory=dict)  # {"PB1_V1": ["<nombre>.csv"]}
    pb_sin_vuelo: list = field(default_factory=list)  # ["PB3"]: fila hecha sin vuelo, CSV no verificable
    sin_terminar_n: int = 0  # filas del manifiesto aún pendiente/fallido/en_curso (organizar sin acabar)
    sin_terminar_pbs: list = field(default_factory=list)  # ["PB2", ...]
    manifiesto_error: str = ""
    # Estado final por PB (`verificar_por_pb`): ok | fallo | sin_verificar. Vacío = no se verificó
    # (cancelada / simulada / sin pasar por la verificación).
    por_pb: list = field(default_factory=list)
    errores_escaneo: list = field(default_factory=list)  # rutas ilegibles: fuera del plan
    # `<destino>/LOGS/SIN_CLASIFICAR_<ts>.csv` con la lista COMPLETA de `sin_clasificar_lista`
    # (el panel solo enseña los 10 primeros ejemplos). "" si no hizo falta o no se pudo escribir.
    sin_clasificar_csv: str = ""

    @property
    def pbs_no_ok(self) -> list:
        """PB que NO están verificados como subidos (fallo o sin verificar)."""
        return [g for g in self.por_pb if g.get("estado") != PB_OK]

    @property
    def incompleta(self) -> bool:
        """Faltan objetos en el bucket o no se pudo comprobar que estén."""
        return bool(self.faltantes or self.cancelados or not self.verificado or self.truncado)

    @property
    def ok_bucket(self) -> bool:
        """Lo que se intentó subir quedó en el bucket (sin contar la completitud)."""
        return not (self.cancelado or self.fallidas or self.conflictos or self.incompleta)

    @property
    def falta_completitud(self) -> bool:
        """Hay ficheros sin clasificar, PB/CSV que faltan o no se pudo comprobar el manifiesto."""
        return bool(self.sin_clasificar > 0 or self.pbs_faltantes or self.csv_faltantes
                    or self.csv_nombre_invalido or self.pb_sin_vuelo or self.sin_terminar_n > 0
                    or self.manifiesto_error or self.pbs_no_ok or self.errores_escaneo)

    @property
    def ok(self) -> bool:
        return self.ok_bucket and not self.falta_completitud

    @property
    def reintentable(self) -> bool:
        """Repetir la subida puede arreglarlo (fallos de red/objetos); lo de completitud no."""
        return bool(self.fallidas or self.faltantes or self.cancelados or self.conflictos
                    or not self.verificado or self.pbs_no_ok)

    @property
    def estado(self) -> str:
        return "cancelada" if self.cancelado else "ok" if self.ok else "incompleta"

    def motivo_incompleto(self) -> str:
        """Texto para log/UI/telemetría: cuántos faltan y unos ejemplos."""
        partes = [t for t in (self._motivo_bucket(), self._motivo_completitud()) if t]
        return " ".join(partes) or "Subida no completada."

    def _motivo_completitud(self) -> str:
        partes = []
        if self.errores_escaneo:
            n = len(self.errores_escaneo)
            partes.append(f"{n} ruta(s) que el escaneo no pudo leer (carpeta en uso o sin permiso) y quedan "
                          f"fuera del plan: {'; '.join(self.errores_escaneo[:3])}.")
        if self.pbs_no_ok:
            partes.append(self._motivo_pbs())
        if self.sin_clasificar > 0:
            n = self.sin_clasificar
            ej = "; ".join(f"{x['ruta']}: {x['motivo']}" for x in self.sin_clasificar_lista[:10])
            por_pb = sorted({x.get("pb") for x in self.sin_clasificar_lista if x.get("pb")})
            resto = n - min(n, 10)
            partes.append(f"{n} {'fichero sin clasificar, no subido' if n == 1 else 'ficheros sin clasificar, no subidos'}"
                          f"{' en ' + ', '.join(por_pb) if por_pb else ''}"
                          f"{' (' + ej + (f'; +{resto} más' if resto else '') + ')' if ej else ''}.")
        if self.manifiesto_error:
            partes.append(f"{self.manifiesto_error}")
        if self.sin_terminar_n > 0:
            n = self.sin_terminar_n
            lista = f" ({', '.join(self.sin_terminar_pbs)})" if self.sin_terminar_pbs else ""
            partes.append(f"{n} {'imagen sin terminar' if n == 1 else 'imágenes sin terminar'} de organizar{lista}.")
        for pb in self.pb_sin_vuelo:
            partes.append(f"{pb} sin vuelo en el manifiesto: no se puede verificar su CSV.")
        if self.pbs_faltantes:
            partes.append(f"Faltan PB detectados al organizar que no están en la subida: {', '.join(self.pbs_faltantes)}.")
        sin_csv = [v for v in self.csv_faltantes if v not in self.csv_nombre_invalido]
        if sin_csv:
            partes.append("Sin CSV meta/location en el bucket (la Suite no los mostrará): "
                          f"{', '.join(sin_csv)}.")
        if self.csv_nombre_invalido:
            nombres = ", ".join(n for ns in self.csv_nombre_invalido.values() for n in ns)
            partes.append(f"CSV con nombre que la Suite no reconoce: {nombres}.")
        return " ".join(partes)

    def _motivo_pbs(self) -> str:
        """Lista de PB que NO están subidos de verdad, con su número."""
        trozos = []
        for g in self.pbs_no_ok:
            if g.get("estado") == PB_SIN_VERIFICAR:
                trozos.append(f"{g['pb']} (sin verificar en el bucket)")
                continue
            det = []
            if g.get("fallidas"):
                det.append(f"{g['fallidas']} fallidas")
            if g.get("pendientes"):
                det.append(f"{g['pendientes']} no están en el bucket")
            if g.get("distintos"):
                det.append(f"{g['distintos']} con otro tamaño")
            if g.get("sin_intentar"):
                det.append(f"{g['sin_intentar']} sin subir")
            if g.get("motivo_par"):
                det.append(g["motivo_par"])
            trozos.append(f"{g['pb']} ({', '.join(det) or 'incompleto'})")
        return "PB sin subir completos: " + "; ".join(trozos) + "."

    def _motivo_bucket(self) -> str:
        if self.truncado:
            return ("El bucket tiene demasiados objetos para comprobarlo (listado truncado): "
                    "la subida no es verificable.")
        if not self.verificado:
            return "No se pudo comprobar el bucket tras subir: no se da la subida por buena."
        fall = {f[0] for f in self.fallidas}
        total = {f[0] for f in self.faltantes} | set(self.cancelados) | fall
        n = len(total)
        if n == 0:
            return ""
        ej = "; ".join(f"{r}: {m}" for r, m in self.faltantes[:3])
        if fall:
            # Con fallidas la subida se corta: lo demás ni se intentó.
            desglose = f"{len(fall)} fallidos, {len(total - fall)} sin intentar"
        else:
            desglose = f"{n} faltan en el bucket"
        if self.cancelados:
            desglose += f", {len(self.cancelados)} cortados (cancelado)"
        return f"{n} objetos sin subir ({desglose}{'; ' + ej if ej else ''})."

    def a_dict(self) -> dict:
        return {
            "ok": self.ok, "estado": self.estado,
            "motivo": "" if self.ok else self.motivo_incompleto(),
            "pbs_faltantes": list(self.pbs_faltantes), "csv_faltantes": list(self.csv_faltantes),
            "csv_nombre_invalido": {k: list(v) for k, v in self.csv_nombre_invalido.items()},
            "pb_sin_vuelo": list(self.pb_sin_vuelo),
            "sin_terminar": {"n": self.sin_terminar_n, "pbs": list(self.sin_terminar_pbs)},
            "manifiesto_error": self.manifiesto_error,
            "cancelled": self.cancelado, "simulado": self.simulado,
            "modo": self.modo, "prefix": self.prefijo,
            "urgentes": {"hechos": self.urgentes.hechos, "total": self.urgentes.total},
            "resto": {"hechos": self.resto.hechos, "total": self.resto.total},
            "conflictos": [list(c) for c in self.conflictos],
            "fallidas": [list(f) for f in self.fallidas],
            "avisos": list(self.avisos), "sin_clasificar": self.sin_clasificar,
            "sin_clasificar_lista": [dict(x) for x in self.sin_clasificar_lista],
            "faltantes": len({f[0] for f in self.faltantes} | set(self.cancelados)),
            "faltantes_ejemplos": [list(f) for f in self.faltantes[:5]],
            "verificado": self.verificado, "truncado": self.truncado,
            "por_pb": [dict(g) for g in self.por_pb],
            "errores_escaneo": list(self.errores_escaneo),
            "sin_clasificar_csv": self.sin_clasificar_csv,
            "metricas": self.metricas,
        }


_RE_PB = re.compile(r"^PB(\d+)", re.IGNORECASE)


def _pbs_de(items, prefijo: str) -> list[tuple[str, list[str]]]:
    """Agrupa los remotos por PB (`General` primero, luego PB numérico ascendente).
    Mismo criterio que Rust: primer componente de ruta (sin prefijo) que empiece por PB y un número."""
    pref = prefijo if prefijo.endswith("/") else prefijo + "/"
    grupos: dict[int | None, list[str]] = {}
    for it in items:
        rel = it.remote[len(pref):] if it.remote.startswith(pref) else it.remote
        n = None
        for comp in rel.split("/")[:-1]:
            m = _RE_PB.match(comp)
            if m:
                n = int(m.group(1))
                break
        grupos.setdefault(n, []).append(it.remote)
    orden = sorted(grupos, key=lambda k: (k is not None, k or 0))
    return [("General" if k is None else f"PB{k}", grupos[k]) for k in orden]


def subir_resultado(destino, inspeccion_id: int, modo: str, auth, *, proveedor=None,
                    on_estado: Callable[[dict], None] | None = None,
                    should_stop: Callable[[], bool] | None = None,
                    concurrency: int = cu.DEFAULT_CONCURRENCY, simular: bool = False,
                    subir=cu.upload_plan, forzar: bool = False,
                    on_evento: Callable[[dict], None] | None = None,
                    exigir_csv: bool = True) -> ResumenResultado:
    """Sube la salida organizada. Urgencia = solo urgentes; normal = urgentes y luego resto.

    Una sola cola: urgentes primero. Lo que el bucket ya tiene (mismo contenido) se
    salta, así que «normal» tras «urgencia» no resube nada. Si los urgentes tienen
    fallidas el resto NO se intenta (mejor un fallo claro que horas de reintentos).

    Con la fase Rust `subida` activa urgentes+resto van en UNA sola cola (`urgentes` marca
    cuáles lo son) y `on_evento` recibe `pb_listo`/`error`; los PB sin nada pendiente se
    anuncian desde aquí. Un urgente fallido solo frena su PB (lo decide Rust).

    `forzar=True` = «Sobrescribir todo (forzar resubida)»: no se salta nada ni se marcan
    conflictos; se pisan en el bucket los objetos existentes (ver `particionar`).
    """
    if modo not in MODOS:
        raise ValueError(f"modo desconocido: {modo!r}")
    destino = Path(destino)
    if not destino.is_dir():
        raise SubidaResultadoError("La carpeta de salida no existe.")
    destino, aviso_raiz = resolver_raiz(destino)
    if not simular:
        # ANTES de construir el plan (y de tocar la red): un plan armado a mitad de organizar
        # se queda corto de PB enteros sin que nada lo note hasta la verificación final. Vale
        # igual para la subida manual, la cola y la auto-subida (todas pasan por aquí). Sin
        # forma de saltárselo en silencio: no hay flag para ignorarlo.
        motivo_sin_terminar = organizado_sin_terminar(destino, exigir_csv)
        if motivo_sin_terminar:
            raise OrganizadoSinTerminarError(motivo_sin_terminar)
    proveedor = proveedor or ProveedorResultado(auth, inspeccion_id, forzar=forzar)
    prefijo = proveedor.prefijo_destino()
    sel = seleccionar(destino, prefijo)
    if aviso_raiz:
        sel.avisos.insert(0, aviso_raiz)
    if not exigir_csv:
        sel.avisos.append(AVISO_CSV_DESACTIVADO)
    (destino / NOMBRE_CARPETA_MANIFIESTO).mkdir(parents=True, exist_ok=True)
    manifest = cu.Manifest(destino / NOMBRE_CARPETA_MANIFIESTO / NOMBRE_MANIFIESTO_SUBIDA)

    resumen = ResumenResultado(modo=modo, prefijo=prefijo, avisos=list(sel.avisos),
                               sin_clasificar=sel.sin_clasificar,
                               sin_clasificar_lista=list(sel.sin_clasificar_lista), simulado=simular,
                               errores_escaneo=list(sel.errores_escaneo))
    resumen.urgentes.total = len(sel.urgentes)
    resumen.resto.total = len(sel.resto)
    if sel.sin_clasificar and not simular:
        try:
            resumen.sin_clasificar_csv = escribir_sin_clasificar_csv(destino, sel.sin_clasificar_lista)
        except OSError as exc:
            logger.warning("resultado: no se pudo escribir el CSV de sin_clasificar: %s", exc)
            resumen.avisos.append(f"No se pudo escribir el detalle de ficheros sin clasificar en LOGS/: {exc}")

    bytes_total = sum(it.size for it in sel.urgentes) + (
        sum(it.size for it in sel.resto) if modo == MODO_NORMAL else 0)
    t0 = time.monotonic()
    bytes_ya = [0]  # bytes ya presentes en el bucket (grupos particionados)
    # Medición de la pasada: lo acumulado de grupos ya terminados + la foto del grupo en curso.
    env_prev = [0]                       # bytes realmente enviados en grupos terminados
    sub_prev = [0]                       # ficheros realmente subidos en grupos terminados
    med_prev = cu.medidas_vacias()       # tiempos-hilo y reintentos de grupos terminados
    hilos_max = max(1, concurrency)
    todos_modo = list(sel.urgentes) + (list(sel.resto) if modo == MODO_NORMAL else [])
    por_pb = ProgresoPorPB(todos_modo, prefijo)
    listado = {"listados": 0, "paginas": 0}

    def emitir(fase: str, s: dict | None = None, comprobando: tuple | None = None) -> None:
        if on_estado is None:
            return
        # `etapa` = fase explícita para la UI (listando|comprobando|urgentes|resto|verificando);
        # `fase` se mantiene como siempre (listando|urgentes|resto) más `verificando`.
        etapa = "comprobando" if comprobando else fase
        grupo = None
        if fase in ("urgentes", "resto"):
            grupo = {"nombre": fase,
                     "bytes_done": int((s or {}).get("bytes_done", 0)),
                     "bytes_total": int((s or {}).get("bytes_total", 0)),
                     "eta": (s or {}).get("eta"),
                     "ficheros_hechos": int((s or {}).get("files_done", 0)),
                     "ficheros_total": int((s or {}).get("files_total", 0))}
        on_estado({
            "etapa": etapa, "grupo": grupo,
            "fichero_actual": (s or {}).get("fichero_actual") or "",
            # Fallidas en vivo = cerradas de grupos anteriores + las de la pasada en curso.
            "fallidas": len(resumen.fallidas) + int((s or {}).get("fallidas", 0)),
            "comprobando": ({"hechos": comprobando[0], "total": comprobando[1]}
                            if comprobando else None),
            "modo": modo, "fase": fase,
            "urgentes": {"hechos": resumen.urgentes.hechos, "total": resumen.urgentes.total},
            "resto": {"hechos": resumen.resto.hechos, "total": resumen.resto.total},
            "mbps": (s or {}).get("mbps"), "eta": (s or {}).get("eta"),
            "files_per_s": (s or {}).get("files_per_s"),
            # Bytes de TODO lo del modo (ya en el bucket + lo que se va subiendo).
            "bytes_done": bytes_ya[0] + int((s or {}).get("bytes_done", 0)),
            "bytes_total": bytes_total,
            # Medición para la gráfica y el diagnóstico del cuello de botella.
            # `t` = segundos desde que empezó la pasada (eje X); `bytes_enviados` =
            # bytes que han cruzado la red de verdad (sin contar lo ya presente en el bucket).
            "t": round(time.monotonic() - t0, 2),
            "bytes_enviados": env_prev[0] + int((s or {}).get("bytes_done", 0)),
            # Ficheros realmente subidos en esta pasada (sin los ya presentes en el bucket).
            "ficheros_subidos": sub_prev[0] + int((s or {}).get("files_done", 0)),
            "hilos_activos": int((s or {}).get("hilos_activos", 0)),
            "hilos_max": hilos_max,
            "medidas": cu.sumar_medidas(med_prev, (s or {}).get("medidas")),
            # Destino real (se conoce antes de listar): la UI lo enseña desde el principio.
            "prefix": prefijo,
            # Listado del bucket en vivo (objetos acumulados y páginas leídas).
            "listados": listado["listados"], "paginas": listado["paginas"],
            # Desglose por PB (carpeta PBn; sin PB → General).
            "por_pb": resumen.por_pb or por_pb.lista(),
        })

    def _pagina(objetos: int, paginas: int) -> None:
        listado["listados"], listado["paginas"] = objetos, paginas
        emitir("listando")

    emitir("listando")
    try:
        if on_estado is not None and getattr(proveedor, "soporta_progreso_listado", False):
            remotos = proveedor.listar_remotos(prefijo, on_pagina=_pagina)
        else:
            remotos = proveedor.listar_remotos(prefijo)
    except cu.ListadoTruncado as exc:
        raise SubidaResultadoError(f"{exc}: no se sube nada.") from exc
    if remotos is None:
        raise SubidaResultadoError("No se pudo consultar el contenido del bucket: no se sube nada.")

    grupos = [("urgentes", sel.urgentes)]
    if modo == MODO_NORMAL:
        grupos.append(("resto", sel.resto))

    def _evento(ev: dict) -> None:
        if on_evento is not None:
            on_evento(ev)

    def rust_pasada() -> None:
        """Una sola cola Rust: particiona cada grupo (métricas por grupo) y sube todo junto."""
        nonlocal med_prev
        if should_stop is not None and should_stop():
            resumen.cancelado = True
            return
        pend_por_grupo: dict[str, list] = {}
        for nombre, items in grupos:
            cont = getattr(resumen, nombre)
            part = particionar(
                items, remotos, manifest, prefijo, concurrency=concurrency,
                on_progreso=lambda h, t, nombre=nombre: emitir(nombre, None, (h, t)),
                forzar=forzar)
            cont.hechos = len(part.hechos)
            cont.pendientes = len(part.pendientes)
            resumen.conflictos += part.conflictos
            bytes_ya[0] += sum(it.size for it in part.hechos)
            for it in part.hechos:
                por_pb.marcar(it, True)
            resumen.metricas[nombre] = {
                "omitidos": len(part.hechos), "pendientes": len(part.pendientes),
                "bytes_omitidos": sum(it.size for it in part.hechos),
                "bytes_pendientes": sum(it.size for it in part.pendientes),
                "subidos": 0, "bytes_subidos": 0,
                **_metricas_grupo(items, prefijo),
            }
            emitir(nombre)
            pend_por_grupo[nombre] = part.pendientes
        if simular:
            return
        # PB (o General) cuyo contenido ya está entero en el bucket: lo anuncia Python.
        pend_remotos = {it.remote for lst in pend_por_grupo.values() for it in lst}
        todos_items = [it for _n, items in grupos for it in items]
        tipos_pb = cu.tipos_por_pb(todos_items, prefijo)
        for etiqueta, remotes in _pbs_de(todos_items, prefijo):
            if not (set(remotes) & pend_remotos):
                conj = set(remotes)
                _evento({"kind": "pb_listo", "pb": etiqueta, "ficheros": len(conj),
                         "tipos": tipos_pb.get(etiqueta, []),
                         "bytes": sum(it.size for it in todos_items if it.remote in conj)})
        pendientes = [it for lst in pend_por_grupo.values() for it in lst]
        if not pendientes:
            return
        urg_remotes = {it.remote for it in pend_por_grupo.get("urgentes", [])}
        n_urg = len(urg_remotes)
        base = {n: getattr(resumen, n).hechos for n in pend_por_grupo}
        vuelos_pre, err_man = vuelos_del_manifiesto(destino)
        fuera = [] if err_man else comprobar_pbs(vuelos_pre, sel.todos, None, prefijo, exigir_csv)[0]
        plan = cu.UploadPlan(root=destino, items=pendientes, prefix=prefijo.strip("/"),
                             errores_escaneo=list(sel.errores_escaneo), pbs_fuera_del_plan=fuera)

        def _stats(s: dict) -> None:
            hechos = int(s.get("files_done", 0))
            for n in pend_por_grupo:
                getattr(resumen, n).hechos = base[n]
            if "resto" in pend_por_grupo:
                resumen.urgentes.hechos = base["urgentes"] + min(hechos, n_urg)
                resumen.resto.hechos = base["resto"] + max(hechos - n_urg, 0)
                emitir("urgentes" if hechos < n_urg else "resto", s)
            else:
                resumen.urgentes.hechos = base["urgentes"] + hechos
                emitir("urgentes", s)

        res = subir(plan, proveedor, concurrency=concurrency, manifest=manifest,
                    on_stats=_stats, should_stop=should_stop, remotos={},
                    urgentes=urg_remotes, on_evento=_evento)
        if getattr(res, "verif_412_error", ""):
            resumen.avisos.append(res.verif_412_error)
        fall = {f[0] for f in res.failed}
        env_prev[0] += int(getattr(res, "bytes_sent", 0) or 0)
        sub_prev[0] += int(res.uploaded)
        med_prev = cu.sumar_medidas(med_prev, getattr(res, "medidas", None))
        for nombre, lst in pend_por_grupo.items():
            cont = getattr(resumen, nombre)
            ok_items = [it for it in lst if it.remote not in fall]
            for it in ok_items:
                por_pb.marcar(it, True)
            cont.hechos = base[nombre] + len(ok_items)
            resumen.metricas[nombre]["subidos"] = len(ok_items)
            resumen.metricas[nombre]["bytes_subidos"] = sum(it.size for it in ok_items)
            tipos, vuelos = _desglose(ok_items, prefijo)
            resumen.metricas[nombre]["subidos_por_tipo"] = tipos
            resumen.metricas[nombre]["subidos_por_vuelo"] = vuelos
        por_remote = {it.remote: it for lst in pend_por_grupo.values() for it in lst}
        for ruta_f, motivo in res.failed:
            if motivo != "cancelado" and ruta_f in por_remote:
                por_pb.marcar(por_remote[ruta_f], False)
        resumen.fallidas += [f for f in res.failed if f[1] != "cancelado"]
        if should_stop is not None and should_stop():
            resumen.cancelado = True
        else:
            resumen.cancelados += [f[0] for f in res.failed if f[1] == "cancelado"]
        emitir("resto" if "resto" in pend_por_grupo else "urgentes")

    try:
        rust_pasada()
    finally:
        resumen.metricas["duracion_s"] = round(time.monotonic() - t0, 1)
        resumen.metricas["conflictos_n"] = len(resumen.conflictos)
        resumen.metricas["medidas"] = med_prev
        resumen.metricas["hilos_max"] = hilos_max
        resumen.metricas["bytes_enviados"] = env_prev[0]
        manifest.flush()  # `subir` puede ser ajeno a `upload_plan`: flush final siempre

    # Completitud: PB que el organizado detectó (manifiesto.db) frente a lo que se sube.
    vuelos_man: list = []
    if not simular and not resumen.cancelado:
        vuelos_man, resumen.manifiesto_error = vuelos_del_manifiesto(destino)
        if not resumen.manifiesto_error:
            resumen.sin_terminar_n, resumen.sin_terminar_pbs, resumen.manifiesto_error = \
                imagenes_sin_terminar(destino)
        if not resumen.manifiesto_error and not vuelos_man and _plan_con_pb([*sel.urgentes, *sel.resto], prefijo):
            # Sin filas `hecho` asignadas pero el plan sí lleva carpetas PB: no se puede
            # comprobar nada y darlo por bueno ocultaría PB ausentes. (Sin PB en el plan,
            # p. ej. destino solo con GENERALES, [] es legítimo.)
            resumen.manifiesto_error = ("Manifiesto sin PBs registrados: el plan tiene carpetas PB "
                                        "pero el manifiesto no tiene imágenes hechas asignadas.")
        if not resumen.manifiesto_error:
            resumen.pb_sin_vuelo = sorted({f"PB{pb}" for pb, v in vuelos_man if not v})
            resumen.pbs_faltantes, _ = comprobar_pbs(vuelos_man, sel.todos, None, prefijo, exigir_csv)

    # Verificación FRESCA contra el bucket: un `res.ok` solo dice que no hubo
    # excepciones. Se cruzan todos los items de los grupos de este modo (menos los
    # conflictos, que ya hacen la subida no-ok y a propósito no se suben).
    if not simular and not resumen.cancelado:
        emitir("verificando")
        conflictivos = {c[0] for c in resumen.conflictos}
        todos = [it for _n, items in grupos for it in items if it.remote not in conflictivos]
        try:
            frescos = proveedor.listar_remotos(prefijo)
        except cu.ListadoTruncado as exc:
            logger.warning("verificación del resultado: %s", exc)
            resumen.truncado = True
            frescos = None
        except Exception as exc:  # noqa: BLE001 - no poder comprobar = no ok
            logger.warning("verificación del resultado: no se pudo listar el bucket: %s", exc)
            frescos = None
        # Estado final por PB (incluye los conflictos: un conflicto es un PB con `distintos`).
        # TODO el árbol local (`sel.todos`), no solo lo que entró en el plan: una térmica
        # sin clasificar (nombre/extensión que `clasificar` no reconoce) sigue contando como
        # térmica presente en el disco a efectos de la pareja RGB+térmica (ver `tipo_imagen`).
        resumen.por_pb = verificar_por_pb(
            por_pb.lista(), todos_modo, frescos, prefijo.strip("/") + "/",
            locales=sel.todos, normal=(modo == MODO_NORMAL))
        if resumen.truncado:
            return resumen
        if frescos is None:
            resumen.verificado = False
        else:
            resumen.faltantes = cu.faltantes_en_remoto(todos, frescos)
            if not resumen.manifiesto_error:
                resumen.pbs_faltantes, resumen.csv_faltantes = comprobar_pbs(
                    vuelos_man, sel.todos, frescos, prefijo, exigir_csv)
                resumen.csv_nombre_invalido = csv_nombre_no_reconocido(
                    resumen.csv_faltantes, frescos, prefijo)
                # Los de nombre inválido tienen su propia lista: no salen también como «sin CSV».
                resumen.csv_faltantes = [v for v in resumen.csv_faltantes
                                         if v not in resumen.csv_nombre_invalido]
        emitir("verificando")
    return resumen


def _desglose_barato(items, remotos: dict) -> dict:
    """Desglose por clave+tamaño (sin MD5, sin leer disco): `en_bucket` = existe con el
    mismo tamaño; `pendientes` = no existe; `distintos` = existe con otro tamaño
    (sobrescribible o conflicto, lo decide `particionar` al subir)."""
    d = {"total": 0, "en_bucket": 0, "pendientes": 0, "distintos": 0, "bytes_pendientes": 0,
         "bytes_total": 0}
    for it in items:
        d["total"] += 1
        d["bytes_total"] += max(0, it.size)
        r = remotos.get(it.remote)
        if r is None:
            d["pendientes"] += 1
            d["bytes_pendientes"] += max(0, it.size)
        elif r.size == it.size:
            d["en_bucket"] += 1
        else:
            d["distintos"] += 1
            d["bytes_pendientes"] += max(0, it.size)
    return d


def _clave_pb(g: str):
    m = _RE_PB.match(g)
    return (0, int(m.group(1)), g) if m else (1, 0, g)


def _desglose_por_pb(items, remotos: dict, pref: str) -> list[dict]:
    """Por PB: locales / en_bucket / pendientes / distintos (clave exacta + tamaño) y lo que
    solo existe en el bucket (claves remotas sin item local, p. ej. otras subidas)."""
    def nuevo(pb):
        return {"pb": pb, "locales": 0, "en_bucket": 0, "pendientes": 0, "distintos": 0,
                "solo_bucket": 0, "bytes_local": 0, "bytes_pendientes": 0, "bytes_solo_bucket": 0}
    grupos: dict[str, dict] = {}
    locales = set()
    for it in items:
        rel = it.remote[len(pref):] if it.remote.startswith(pref) else it.remote
        g = grupos.setdefault(pb_de(rel), nuevo(pb_de(rel)))
        sz = max(0, it.size)
        locales.add(it.remote)
        g["locales"] += 1
        g["bytes_local"] += sz
        r = remotos.get(it.remote)
        if r is None:
            g["pendientes"] += 1
            g["bytes_pendientes"] += sz
        elif r.size == it.size:
            g["en_bucket"] += 1
        else:
            g["distintos"] += 1
            g["bytes_pendientes"] += sz
    for clave, r in remotos.items():
        if clave in locales:
            continue
        rel = clave[len(pref):] if clave.startswith(pref) else clave
        pb = pb_de(rel)
        g = grupos.setdefault(pb, nuevo(pb))
        g["solo_bucket"] += 1
        g["bytes_solo_bucket"] += max(0, r.size)
    return sorted(grupos.values(), key=lambda g: _clave_pb(g["pb"]))


def inspeccionar_destino(destino, inspeccion_id: int, auth, *, proveedor=None) -> dict:
    """Qué hay ya en el prefijo destino del bucket (solo LIST: sin MD5, sin escrituras).

    `sobrescribe` = rutas relativas (`CSVs/`, `ESTADILLOS/`, `INDICE_*`) que la salida local
    subiría y que ya existen en el bucket (candidatas a sobrescribirse). Un error de red o
    de credencial NO se silencia: `ok=False` con `error`.
    """
    base = {"ok": True, "existe": False, "n_objetos": 0, "bytes": 0, "sobrescribe": [],
            "prefijo": None, "error": None, "detalle": "", "sin_manifiesto": False,
            "raiz": None, "aviso_raiz": ""}
    logger.info("inspeccionar_destino: inicio carpeta=%s inspeccion=%s", destino, inspeccion_id)
    try:
        if not Path(destino).is_dir():
            raise SubidaResultadoError(f"La carpeta {destino} no existe o no es accesible")
        destino, aviso_raiz = resolver_raiz(destino)
        base["raiz"] = str(destino)
        base["aviso_raiz"] = aviso_raiz
        proveedor = proveedor or ProveedorResultado(auth, inspeccion_id)
        prefijo = proveedor.prefijo_destino()
        base["prefijo"] = prefijo
        remotos = proveedor.listar_remotos(prefijo)
        if remotos is None:
            raise SubidaResultadoError("No se pudo consultar el contenido del bucket.")
        pref = prefijo.strip("/") + "/"
        base["n_objetos"] = len(remotos)
        base["bytes"] = sum(max(0, r.size) for r in remotos.values())
        base["existe"] = bool(remotos)
        sobre: list[str] = []
        destino = Path(destino)
        if destino.is_dir():
            sel = seleccionar(destino, prefijo)
            base["desglose"] = {"urgentes": _desglose_barato(sel.urgentes, remotos),
                                "resto": _desglose_barato(sel.resto, remotos)}
            base["por_pb"] = _desglose_por_pb([*sel.urgentes, *sel.resto], remotos, pref)
            base["sin_clasificar"] = sel.sin_clasificar
            base["sin_clasificar_lista"] = list(sel.sin_clasificar_lista)
            for it in ([*sel.urgentes, *sel.resto] if remotos else []):
                rel = it.remote[len(pref):] if it.remote.startswith(pref) else it.remote
                if it.remote in remotos and es_sobrescribible(rel):
                    sobre.append(rel)
        base["sobrescribe"] = sorted(sobre)
        base["detalle"] = (f"El destino {prefijo} ya tiene {base['n_objetos']} objeto(s) "
                           f"({base['bytes']} bytes); {len(sobre)} se sobrescribirían."
                           if remotos else f"El destino {prefijo} está vacío.")
    except cu.ListadoTruncado as exc:
        base.update(ok=False, existe=None, error=str(exc), detalle=f"No verificable: {exc}")
    except SubidaResultadoError as exc:
        base.update(ok=False, existe=None, error=str(exc), detalle=f"No se pudo inspeccionar el destino: {exc}",
                    sin_manifiesto=isinstance(exc, SinManifiestoError))
    except Exception as exc:  # noqa: BLE001 - estado visible, nunca silencioso
        base.update(ok=False, existe=None, error=f"{type(exc).__name__}: {exc}",
                    detalle=f"No se pudo inspeccionar el destino: {exc}")
    if base["ok"]:
        logger.info("inspeccionar_destino: fin carpeta=%s objetos=%s", destino, base["n_objetos"])
    else:
        logger.warning("inspeccionar_destino: FALLO carpeta=%s: %s", destino, base["error"])
    return base


def decidir_automatica(task: str, params: dict, done: dict | None) -> tuple[bool, str]:
    """¿Hay que subir el resultado solo, al terminar un run? `(sube, motivo_de_aviso)`.

    Solo tras un `split_images` que terminó en `ok`/`warning`. Si procedería pero falta la
    inspección o la carpeta de salida, devuelve un motivo en español que la UI enseña:
    no subir sin decir por qué sería un fallback silencioso.
    """
    if task != "split_images" or (done or {}).get("status") not in ("ok", "warning"):
        return False, ""
    if params.get("subir_resultado") is False:
        return False, ""
    if not params.get("inspeccion_id"):
        return False, "No se sube el resultado al bucket: no hay inspección elegida."
    if not (params.get("destino") or params.get("output_folder") or "").strip():
        return False, "No se sube el resultado al bucket: falta la carpeta de salida."
    return True, ""
