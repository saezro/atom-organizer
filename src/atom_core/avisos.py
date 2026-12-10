"""Recolector único de avisos estructurados del organizado.

Antes cada fase emitía líneas de texto sueltas («AVISO: …») y el modal contaba
LÍNEAS: un solo defecto (p. ej. 'hecho' sin fichero en destino) podía salir cientos
de veces en amarillo. Aquí cada aviso es una CATEGORÍA:

    {codigo, severidad: error|aviso|info, n, ejemplos[<=10], accion, etiqueta}

- Se deduplica por `codigo`: las repeticiones suman `n` y solo guardan 10 ejemplos.
- Una misma emisión repetida (el índice y el cierre dicen lo mismo) no cuenta dos veces
  (clave = texto normalizado).
- El detalle completo va a `<destino>/LOGS/AVISOS_<run>.csv`; la UI recibe el resumen en
  el evento `done` (`avisos`).
- `info` nunca se pinta en amarillo: solo va al CSV y al log.

Punto único de entrada para el texto ya emitido: `Recolector.agregar_texto` (lo llama el
sumidero de `organize.py` con cada línea que sale del pipeline).
"""
from __future__ import annotations

import csv
import os
import re
import tempfile
from typing import Iterable

ERROR = "error"
AVISO = "aviso"
INFO = "info"
_ORDEN = {ERROR: 0, AVISO: 1, INFO: 2}

MAX_EJEMPLOS = 10
NOMBRE_CARPETA_LOGS = "LOGS"

# codigo -> (severidad, etiqueta, accion). `etiqueta` es lo que sigue a «N » en la UI.
CATALOGO: dict[str, tuple[str, str, str]] = {
    # --- error (rojo) ---
    "sin_fichero_destino": (ERROR, "imágenes sin fichero en destino",
                            "Marcadas como organizadas pero no están en la carpeta de salida: "
                            "revisa el destino (espacio/permisos) y vuelve a organizar esa tanda."),
    "imagenes_fallidas": (ERROR, "imágenes fallaron y no se procesaron",
                          "Abre el CSV de errores, corrige el origen de esas fotos y relanza."),
    "error_lectura_indice": (ERROR, "ficheros no se pudieron leer en el índice",
                             "Revisa o reemplaza esos ficheros (en Drive, descárgalos) y relanza."),
    "colision_destino": (ERROR, "destinos con colisión entre imágenes distintas",
                         "Dos fotos distintas dan la misma ruta de salida: revisa nombres/estadillo "
                         "(una pisaría a la otra)."),
    "cierre_pendientes": (ERROR, "imágenes sin terminar al cerrar",
                          "El organizado acabó sin procesarlas: relanza para completarlas."),
    "termicas_pendientes": (ERROR, "térmicas con vuelo sin procesar",
                            "La fase T no las procesó (sin girar): relanza el organizado."),
    "duplicados_sin_ordenar": (ERROR, "fotos duplicadas en SIN_ORDENAR",
                               "Ya están ordenadas en destino: revisa y borra las copias de SIN_ORDENAR."),
    "viejos_sin_borrar": (ERROR, "ficheros viejos de SIN_ORDENAR sin borrar",
                          "Se reintentará en la próxima tanda; si persiste, bórralos a mano."),
    "coherencia": (ERROR, "vuelos con recuentos incoherentes",
                   "Imágenes, TIFF y filas meta/location no cuadran: revisa el vuelo indicado."),
    "revision_error": (ERROR, "errores en la revisión del índice",
                       "Revisa el detalle y repite la revisión de esas fotos."),
    "error_general": (ERROR, "errores del proceso",
                      "Lee el detalle (ejemplos o CSV): el organizado no puede darse por bueno hasta resolverlos."),
    # --- aviso (ámbar) ---
    "sin_fichero_anteriores": (AVISO, "imágenes de tandas anteriores sin fichero en destino",
                               "No son de esta tanda: revisa esas tandas anteriores del mismo destino "
                               "(o reorganízalas) si deben estar entregadas."),
    "dias_sin_estadillo": (AVISO, "imágenes en días sin estadillo",
                           "Van a SIN_ORDENAR: añade el estadillo de ese día y reorganiza, o colócalas a mano."),
    "sin_ordenar": (AVISO, "imágenes quedan en SIN_ORDENAR sin decisión",
                    "Fuera de estadillo o sin colocar: revísalas con «Ver y colocar»."),
    "omitidas_copiandose": (AVISO, "imágenes omitidas por estar aún copiándose",
                            "Espera a que termine la copia y organiza de nuevo: se recogen en la siguiente tanda."),
    "estadillo_corta_pares": (AVISO, "pares térmica/RGB cortados por el estadillo",
                              "La hora de la foto cae fuera de la franja del vuelo: revisa horas del estadillo."),
    "desajuste_estadillo_exif": (AVISO, "vuelos con el estadillo desajustado respecto al EXIF",
                                 "Comprueba la hora de cámara frente al estadillo de ese vuelo."),
    "parejas_ambiguas": (AVISO, "imágenes con pareja T/W ambigua",
                         "No heredan el vuelo de su pareja: revisa vuelos/horas de esas fotos."),
    "paridad_tw": (AVISO, "vuelos con fotos sin pareja T/W",
                   "No entrarán en meta/location: revisa si faltan fotos en el origen."),
    "jpg_truncados": (AVISO, "JPG truncados o ilegibles en origen",
                      "Vuelve a copiarlas desde la tarjeta/dron; el organizado las descarta."),
    "no_dji_jpg": (AVISO, "JPG no DJI ignorados (quedan en origen)",
                   "No se organizan: sácalos de la carpeta si no deben estar."),
    "discrepancia_vuelo": (AVISO, "vuelos con recuentos JPG/TIFF/recortes distintos",
                           "Revisa en el vuelo indicado que se generaron todos los TIFF/recortes."),
    "no_disponibles": (AVISO, "ficheros no disponibles en el origen",
                       "Sin respuesta del origen (p. ej. Drive sin descargar): descárgalos y relanza."),
    "pendientes_sin_asignar": (AVISO, "imágenes sin vuelo siguen pendientes",
                               "Quedan sin colocar: asígnalas con «Ver y colocar» o añade el estadillo."),
    "aviso_general": (AVISO, "avisos del proceso",
                      "Lee el detalle (ejemplos o CSV) y decide si hay que repetir algo."),
    # --- info (solo CSV / log) ---
    "paralelismo": (INFO, "ajustes de paralelismo", ""),
    "espera_lectura": (INFO, "esperas por lectura lenta", ""),
    "reintento": (INFO, "reintentos", ""),
    "make_ilegible": (INFO, "ficheros con Make ilegible (se indexan igual)", ""),
    "giro_dudoso": (INFO, "carpetas con giro dudoso", ""),
    "cambio_angulo": (INFO, "cambios de ángulo de giro", ""),
    "t_sin_rgb": (INFO, "térmicas sin RGB pareja (se organizan igual)", ""),
    "no_dji_otros": (INFO, "ficheros no DJI que no son JPG (ignorados)", ""),
    "revision_aplicada": (INFO, "revisiones del índice aplicadas", ""),
}


def _normalizar(linea: str) -> str:
    """Texto sin viñetas ni prefijos de severidad, para deduplicar la misma emisión."""
    t = linea.strip()
    t = re.sub(r"^(?:-\s+)?", "", t)
    t = re.sub(r"^\[?(?:ERROR|AVISO)\]?:?\s*", "", t)
    return re.sub(r"\s+", " ", t).strip()


def _int(m, grupo=1, defecto=1) -> int:
    try:
        return int(m.group(grupo))
    except (IndexError, TypeError, ValueError):
        return defecto


# (regex, funcion(m, texto) -> list[(codigo, n, ejemplo|None, clave|None)]). Se prueba en orden.
def _una(codigo, n=1, ejemplo=None, clave=None):
    return [(codigo, n, ejemplo, clave)]


_REGLAS: list[tuple[re.Pattern, object]] = [
    (re.compile(r"\[paralelismo\]"), lambda m, t: _una("paralelismo", 1, t[:120])),
    (re.compile(r"^Indice: (?:sin respuesta de|esperando a) (.+?) (?:tras|desde)\b"),
     lambda m, t: _una("espera_lectura", 1, m.group(1))),
    (re.compile(r"^\[reintento\]"), lambda m, t: _una("reintento", 1, t[:120])),
    (re.compile(r"\[colisión\] (\d+) destino\(s\)"),
     lambda m, t: _una("colision_destino", _int(m), t[:200])),
    (re.compile(r"Make ilegible en (\d+) ficheros"),
     lambda m, t: _una("make_ilegible", _int(m), t.split("):", 1)[-1].strip()[:200])),
    (re.compile(r"(\d+) ficheros no DJI ignorados.*?(?:\[JPG: (\d+)\])?\s*$"),
     lambda m, t: _no_dji(m, t)),
    (re.compile(r"día (\S+) sin estadillo \((\d+) fotos\)"),
     lambda m, t: _una("dias_sin_estadillo", _int(m, 2), f"{m.group(1)} ({m.group(2)} fotos)",
                       f"dia:{m.group(1)}")),
    (re.compile(r"(\d+) imágenes omitidas por estar aún"),
     lambda m, t: _una("omitidas_copiandose", _int(m), t.split("):", 1)[-1].split(". Se")[0].strip()[:200],
                       f"omitidas:{m.group(1)}")),
    (re.compile(r"Estadillo: .*? corta (?:el par|\d+ pares)"),
     lambda m, t: _una("estadillo_corta_pares", _int(re.search(r"corta (\d+) pares", t), 1, 1), t[:200])),
    (re.compile(r"el estadillo dice '"), lambda m, t: _una("desajuste_estadillo_exif", 1, t[:200])),
    (re.compile(r"PB(\S+) (\S+): fotos sin pareja T/W"),
     lambda m, t: _una("paridad_tw", 1, f"PB{m.group(1)} {m.group(2)}")),
    (re.compile(r"Índice · (\d+) RGB \(W\) (?:NO heredan|con vuelo cuya)"),
     lambda m, t: _una("parejas_ambiguas", _int(m), t[:200])),
    (re.compile(r"emparejado ambiguo"), lambda m, t: _una("parejas_ambiguas", 1, t[:200])),
    (re.compile(r"Índice · (\d+) térmicas \(T\) sin su RGB"),
     lambda m, t: _una("t_sin_rgb", _int(m), t[:200])),
    (re.compile(r"consenso de giro dudoso"), lambda m, t: _una("giro_dudoso", 1, t[:200])),
    (re.compile(r"el ángulo de giro cambia"), lambda m, t: _una("cambio_angulo", 1, t[:200])),
    (re.compile(r"(\d+) JPG sin EOI útil"),
     lambda m, t: _una("jpg_truncados", _int(m), t.split("origen):", 1)[-1].split(". El")[0].strip()[:200],
                       f"eoi:{m.group(1)}")),
    (re.compile(r"(\d+) JPEG\(s\) RGB rechazados antes de procesar"),
     lambda m, t: _una("jpg_truncados", _int(m), "rechazados antes de procesar", f"rechazados:{m.group(1)}")),
    (re.compile(r"(\d+) (?:fotos|imágenes) (?:del grupo \S+ )?quedan en SIN_ORDENAR"),
     lambda m, t: _una("sin_ordenar", _int(m), t[:200])),
    (re.compile(r"^Revisión del índice · (?:aplicada|asignadas)"),
     lambda m, t: _una("revision_aplicada", 1, t[:200])),
    # --- líneas de problema del cierre (sin prefijo AVISO) ---
    # El detalle (todas las rutas) llega aparte por el marcador `STATS_AVISOS_DETALLE_PREFIX`.
    (re.compile(r"^Sin fichero en destino: (\d+) "),
     lambda m, t: _una("sin_fichero_destino", _int(m))),
    (re.compile(r"^Sin fichero en tandas anteriores: (\d+) "),
     lambda m, t: _una("sin_fichero_anteriores", _int(m))),
    (re.compile(r"^(\d+) imagen\(es\) siguen 'pendiente'/'en_curso'"),
     lambda m, t: _una("cierre_pendientes", _int(m), t.split("Ejemplo:", 1)[-1].strip())),
    (re.compile(r"^(\d+) imagen\(es\) sin asignar siguen 'pendiente'/'en_curso'"),
     lambda m, t: _una("pendientes_sin_asignar", _int(m), t.split("Ejemplo:", 1)[-1].strip())),
    (re.compile(r"^Térmicas pendientes: (\d+) "),
     lambda m, t: _una("termicas_pendientes", _int(m), t.split("Ejemplo:", 1)[-1].strip())),
    (re.compile(r"^(\d+) imagen\(es\) fallaron y NO se han procesado"),
     lambda m, t: _una("imagenes_fallidas", _int(m), t.split("Ejemplo:", 1)[-1].strip())),
    # Resumen por fase de apply («ERROR Cierre: 3 de 10 imagen(es) fallaron.»): el recuento lo da la
    # línea del cierre; esta solo aporta detalle (n=0) para no duplicar ni perder la línea.
    (re.compile(r"^\S+: \d+ de \d+ imagen\(es\) fallaron"),
     lambda m, t: _una("imagenes_fallidas", 0, t[:200])),
    (re.compile(r"^Duplicados SIN_ORDENAR: (\d+) "),
     lambda m, t: _una("duplicados_sin_ordenar", _int(m), t.split("Ejemplos", 1)[-1].strip(" :(máx 10)")[:300])),
    (re.compile(r"^Viejos SIN_ORDENAR sin borrar: (\d+) "),
     lambda m, t: _una("viejos_sin_borrar", _int(m), t.split("Ejemplos", 1)[-1].strip(" :(máx 10)")[:300])),
    (re.compile(r"^(?:Incoherente |Coherencia no comprobable: |SIN_ORDENAR no comprobable: )"),
     lambda m, t: _una("coherencia", 1, t[:200])),
    (re.compile(r"imágenes JPG térmicas pero \d+ TIFF|imágenes recortadas pero \d+ originales RGB"),
     lambda m, t: _una("discrepancia_vuelo", 1, t[:160])),
    (re.compile(r"(\d+) fichero\(s\) no estaban disponibles"),
     lambda m, t: _una("no_disponibles", _int(m), None, f"nodisp:{m.group(1)}")),
    (re.compile(r"Ha habido (\d+) error\(es\) en el Índice"),
     lambda m, t: _una("error_lectura_indice", _int(m), None, f"errindice:{t[:80]}")),
    (re.compile(r"^(?!HA HABIDO)(?:.*la revisión del índice|\d+ (?:de \d+ )?fotos(?::| quedaron))"),
     lambda m, t: _una("revision_error", 1, t[:200])),
]


def _no_dji(m, t):
    total = _int(m)
    k = re.search(r"\[JPG: (\d+)\]\s*$", t)
    n_jpg = int(k.group(1)) if k else None
    nombres = t.split("origen):", 1)[-1]
    nombres = re.sub(r"\s*\[JPG: \d+\]\s*$", "", nombres).strip()
    if n_jpg is None:  # sin el contador: por extensión de los nombres listados
        n_jpg = sum(1 for x in nombres.split(",") if x.strip().lower().rstrip("…").endswith((".jpg", ".jpeg")))
    out = []
    if n_jpg:
        out.append(("no_dji_jpg", n_jpg, nombres[:200], f"nodji:{total}"))
    if total - n_jpg > 0:
        out.append(("no_dji_otros", total - n_jpg, nombres[:200], f"nodji_otros:{total}"))
    return out


def clasificar_linea(linea: str) -> list[tuple[str, int, str | None, str | None]]:
    """`[(codigo, n, ejemplo, clave)]` de UNA línea de log o de problema del cierre, o [] si
    no es un aviso reconocible. Prefijos «ERROR: », «AVISO: », «- » ya no estorban."""
    texto = _normalizar(linea)
    if not texto:
        return []
    for patron, fn in _REGLAS:
        m = patron.search(texto)
        if m:
            return fn(m, texto)
    return []


#: Marcador (no es log: `organize` lo consume sin pintarlo) con el DETALLE COMPLETO de una categoría:
#: `---> AVISOS_DETALLE: {"codigo": ..., "detalle": [...]}`. El panel sigue limitado a 10 ejemplos;
#: el CSV lleva todo.
STATS_AVISOS_DETALLE_PREFIX = "---> AVISOS_DETALLE: "

_RE_ERROR = re.compile(r"^\s*(?:-\s+)?\[?ERROR\b")
_RE_CABECERA_ERRORES = re.compile(r"HA HABIDO ERRORES|HAN EXISTIDO ERRORES")
_RE_CABECERA_AVISOS = re.compile(r"HA HABIDO AVISOS")
_SIN_VISTA = object()


class Recolector:
    """Acumula categorías de aviso de un run. Seguro entre hilos."""

    def __init__(self) -> None:
        import threading
        self._cat: dict[str, dict] = {}
        # (codigo, clave) -> fase en la que se vio por primera vez. Misma fase = otra emisión
        # (otro grupo: suma `n`); otra fase = eco del mismo aviso (índice y cierre: no se cuenta).
        self._claves: dict[tuple[str, str], object] = {}
        self._fase: object = None
        self._cerrojo = threading.Lock()
        self._detalle: list[tuple[str, str, str]] = []  # (codigo, detalle, texto) para el CSV
        self._bloque: str | None = None  # código abierto: las líneas «  - x» siguientes son ejemplos
        self._bloque_general: str | None = None  # `error_general`/`aviso_general` bajo una cabecera genérica

    def set_fase(self, fase) -> None:
        """Marca la fase en curso: distingue «mismo aviso emitido otra vez» de «otro grupo»."""
        with self._cerrojo:
            self._fase = fase

    # --- alta ---
    def agregar(self, codigo: str, n: int = 1, ejemplo: str | None = None, clave: str | None = None,
                severidad: str | None = None, accion: str | None = None,
                etiqueta: str | None = None, detalle: Iterable[str] | None = None) -> None:
        """`ejemplo` va al panel (tope 10) y al CSV; `detalle` solo al CSV (completo)."""
        sev, etq, acc = CATALOGO.get(codigo, (AVISO, codigo, ""))
        with self._cerrojo:
            if clave is not None:
                k = (codigo, clave)
                previa = self._claves.get(k, _SIN_VISTA)
                if previa is not _SIN_VISTA and previa != self._fase:
                    return
                self._claves.setdefault(k, self._fase)
            cat = self._cat.setdefault(codigo, {
                "codigo": codigo, "severidad": severidad or sev, "n": 0, "ejemplos": [],
                "accion": accion if accion is not None else acc, "etiqueta": etiqueta or etq})
            cat["n"] += max(0, int(n))
            if ejemplo:
                self._detalle.append((codigo, ejemplo, ""))
                self._ejemplo_panel(cat, ejemplo)
            for d in detalle or ():
                self._detalle.append((codigo, d, ""))
                self._ejemplo_panel(cat, d)

    @staticmethod
    def _ejemplo_panel(cat: dict, ejemplo: str) -> None:
        if ejemplo not in cat["ejemplos"] and len(cat["ejemplos"]) < MAX_EJEMPLOS:
            cat["ejemplos"].append(ejemplo)

    def agregar_marcador_detalle(self, texto: str) -> bool:
        """Consume `STATS_AVISOS_DETALLE_PREFIX + json`. True si la línea era el marcador.
        JSON ilegible = `error_general` visible (nunca se ignora)."""
        import json
        if not texto.startswith(STATS_AVISOS_DETALLE_PREFIX):
            return False
        try:
            datos = json.loads(texto[len(STATS_AVISOS_DETALLE_PREFIX):])
            codigo = str(datos["codigo"])
            detalle = [str(d) for d in datos["detalle"]]
        except (ValueError, TypeError, KeyError):
            self.agregar("error_general", 1, "marcador de detalle de avisos ilegible: " + texto[:160])
            return True
        self.agregar(codigo, 0, None, None, detalle=detalle)
        return True

    def agregar_texto(self, texto: str) -> None:
        """Clasifica cada línea de `texto` (puede ser un bloque). Las líneas «  - x» que siguen a
        una cabecera de error del índice son ejemplos de esa categoría."""
        for linea in str(texto).splitlines():
            if not linea.strip():
                continue
            if self.agregar_marcador_detalle(linea):
                continue
            hallados = clasificar_linea(linea)
            with self._cerrojo:  # el sumidero lo llama desde varios hilos
                self._bloque = hallados[0][0] if hallados and hallados[0][0] == "error_lectura_indice" else (
                    None if hallados else self._bloque)
                bloque = self._bloque
                if hallados:
                    self._bloque_general = None
            if hallados:
                for codigo, n, ejemplo, clave in hallados:
                    self.agregar(codigo, n, ejemplo, clave if clave is not None else f"{_normalizar(linea)}")
            elif bloque and linea.lstrip().startswith("- "):
                self.agregar(bloque, 0, linea.strip()[2:], f"ej:{_normalizar(linea)}")
            else:
                self._sin_clasificar(linea)

    def _sin_clasificar(self, linea: str) -> None:
        """Línea que ninguna regla reconoce: NUNCA se pierde si es error o aviso."""
        norm = _normalizar(linea)[:200]
        es_cabecera_err = bool(_RE_CABECERA_ERRORES.search(linea))
        es_cabecera_avi = bool(_RE_CABECERA_AVISOS.search(linea))
        with self._cerrojo:
            self._bloque = None
            general = self._bloque_general
            if es_cabecera_err:
                self._bloque_general = "error_general"
            elif es_cabecera_avi:
                self._bloque_general = "aviso_general"
            elif not linea.lstrip().startswith("- "):
                self._bloque_general = None
        if es_cabecera_err or es_cabecera_avi:
            # La cabecera del cierre solo anuncia el bloque: sus viñetas llevan el detalle.
            if "el cierre encontró" in linea:
                return
            self.agregar("error_general" if es_cabecera_err else "aviso_general", 1, norm, f"gen:{norm}")
        elif general and linea.lstrip().startswith("- "):
            self.agregar(general, 1, norm, f"gen:{norm}")
        elif _RE_ERROR.match(linea):
            self.agregar("error_general", 1, norm, f"gen:{norm}")
        elif re.match(r"^\s*(?:\[?AVISO\]?:)", linea):
            self.agregar("aviso_general", 1, norm, f"gen:{norm}")

    # --- lectura ---
    def lista(self) -> list[dict]:
        """Categorías ordenadas error > aviso > info (copia; ejemplos ≤10)."""
        with self._cerrojo:
            cats = [{**c, "ejemplos": list(c["ejemplos"])} for c in self._cat.values()]
        return sorted(cats, key=lambda c: (_ORDEN.get(c["severidad"], 9), c["codigo"]))

    def visibles(self) -> list[dict]:
        """Lo que se pinta: error y aviso. `info` nunca va a la UI en amarillo."""
        return [c for c in self.lista() if c["severidad"] != INFO]

    def n_errores(self) -> int:
        return sum(1 for c in self.lista() if c["severidad"] == ERROR)

    def n_avisos(self) -> int:
        return sum(1 for c in self.lista() if c["severidad"] == AVISO)

    def payload(self, csv_ruta: str | None = None) -> dict:
        return {"avisos": self.visibles(), "n_errores": self.n_errores(), "n_avisos": self.n_avisos(),
                "avisos_csv": csv_ruta}

    # --- CSV ---
    def escribir_csv(self, destino: str, run: str) -> str | None:
        """`<destino>/LOGS/AVISOS_<run>.csv` (cabecera + una fila por ejemplo; UTF-8 con BOM para Excel).
        Devuelve la ruta o None si no hay nada que escribir. Un fallo se propaga: lo registra quien llama."""
        cats = self.lista()
        if not cats or not destino:
            return None
        from atom_core import almacen as almacen_mod  # noqa: PLC0415
        carpeta = almacen_mod.unir(destino, NOMBRE_CARPETA_LOGS)
        ruta = almacen_mod.unir(carpeta, f"AVISOS_{run}.csv")
        remoto = str(ruta).startswith("gs://")
        if not remoto:  # dos runs en el mismo instante no se pisan
            k = 2
            while os.path.exists(ruta):
                ruta = almacen_mod.unir(carpeta, f"AVISOS_{run}_{k}.csv")
                k += 1
        if remoto:
            descriptor, ruta_local = tempfile.mkstemp(suffix=".csv")
            os.close(descriptor)
        else:
            os.makedirs(carpeta, exist_ok=True)
            ruta_local = ruta
        try:
            with open(ruta_local, "w", newline="", encoding="utf-8-sig") as fh:
                w = csv.writer(fh)
                w.writerow(["severidad", "codigo", "categoria", "n", "ejemplo", "accion"])
                with self._cerrojo:
                    por_codigo: dict[str, list[str]] = {}
                    for codigo, ejemplo, _t in self._detalle:
                        por_codigo.setdefault(codigo, []).append(ejemplo)
                for c in cats:
                    ejemplos = por_codigo.get(c["codigo"]) or [""]
                    for e in ejemplos:
                        w.writerow([c["severidad"], c["codigo"], c["etiqueta"], c["n"], e, c["accion"]])
            if remoto:
                almacen_mod.publicar_en(ruta_local, ruta)
        finally:
            if remoto and os.path.exists(ruta_local):
                os.remove(ruta_local)
        return ruta


def texto_cabecera(n_errores: int, n_avisos: int) -> str:
    """Cabecera común (modal y cola): «✖ N errores» o «⚠ N tipos de aviso»."""
    if n_errores:
        return f"✖ {n_errores} {'error' if n_errores == 1 else 'errores'}"
    if n_avisos:
        return f"⚠ {n_avisos} {'tipo de aviso' if n_avisos == 1 else 'tipos de aviso'}"
    return ""


def agrupar(lineas: Iterable[str], tope: int = 5) -> list[tuple[str, int]]:
    """Agrupa líneas casi iguales (mismo texto sin cifras) -> `[(texto, repeticiones)]`, hasta `tope`."""
    grupos: dict[str, list] = {}
    for linea in lineas:
        clave = re.sub(r"\d+", "#", str(linea))
        g = grupos.setdefault(clave, [linea, 0])
        g[1] += 1
    return [(g[0], g[1]) for g in list(grupos.values())[:tope]]
