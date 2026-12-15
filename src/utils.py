import errno
import logging
import math
import multiprocessing
import os
import re
import queue
import shutil
import subprocess
import sys
import time
import uuid
from concurrent.futures import ProcessPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FuturesTimeoutError
from dataclasses import dataclass
from datetime import datetime
from fractions import Fraction
from logging.handlers import QueueHandler, QueueListener, RotatingFileHandler
from pathlib import Path

import pipeline
from natsort import natsorted

from atom_core.almacen import abrir_almacen, es_uri_gcs, listar_ficheros
from rjpeg_a_tiff import EXTS_FUENTE, EXTS_IMAGEN


class OrganizerLogger:
    """
    Clase que aglutina las funciones centradas en la creación de un logger.

    Thread-safe mediante QueueHandler + QueueListener:
    - Los hilos de trabajo solo escriben LogRecords en una queue.Queue a través
      del QueueHandler, operación O(1) sin I/O y sin bloqueos.
    - Un QueueListener serializa toda la I/O real (archivo, consola) desde un
      único hilo dedicado, eliminando locking contention y riesgos de corrupción.
    - Modificar o sustituir handlers siempre pasa por _stop_listener /
      _start_listener, garantizando que el listener nunca accede a un handler
      cerrado o en proceso de sustitución.
    """

    def __init__(
        self,
        name: str,
        log_dir: str | None = None,
        max_bytes: int = 50 * 1024 * 1024,
        backup_count: int = 7,
        create_file_handler: bool = True,
    ) -> None:
        # None -> carpeta de logs del perfil del usuario. El default de antes era el
        # literal "Logs" (relativo al CWD), impredecible en una app instalada.
        if log_dir is None:
            from external_tools import user_log_dir
            log_dir = user_log_dir()
        self.logger = logging.getLogger(name)
        self.logger.setLevel(logging.DEBUG)
        # Evita que los mensajes se propaguen al root logger (evita duplicados)
        self.logger.propagate = False

        self._log_dir = log_dir
        self._max_bytes = max_bytes
        self._backup_count = backup_count
        self._listener: QueueListener | None = None

        # La cola es el único punto de contacto de los hilos con el sistema de
        # logging. queue.Queue es thread-safe por diseño (usa un Lock interno).
        self._log_queue: queue.Queue = queue.Queue(-1)  # sin límite de tamaño

        # Solo se añade al logger el QueueHandler. Los handlers reales
        # (archivo, consola) son gestionados exclusivamente por el listener,
        # en su propio hilo, y nunca se acceden desde los hilos de trabajo.
        self._queue_handler = QueueHandler(self._log_queue)
        self.logger.addHandler(self._queue_handler)

        self.console_handler = logging.StreamHandler()

        # OJO: NO crear aquí el directorio de logs. Estaba fuera del `if` y se
        # ejecutaba SIEMPRE, incluso con create_file_handler=False (el caso del
        # host headless en atom_core/organize.py, que es el que usa la UI webview).
        # Con el CWD apuntando a un sitio no escribible eso abortaba la corrida
        # entera antes de la primera fase con `PermissionError: [WinError 5]
        # Acceso denegado: 'Logs'`. create_file_handler() ya crea el directorio,
        # y sólo cuando de verdad se va a escribir en él.
        if create_file_handler:
            self.create_file_handler(log_dir, max_bytes, backup_count)

    # ------------------------------------------------------------------
    # Gestión interna del QueueListener
    # ------------------------------------------------------------------

    def _get_active_handlers(self) -> list[logging.Handler]:
        handlers: list[logging.Handler] = []
        if hasattr(self, "console_handler"):
            handlers.append(self.console_handler)
        if hasattr(self, "file_handler"):
            handlers.append(self.file_handler)
        return handlers

    def _start_listener(self) -> None:
        """Arranca el QueueListener con los handlers reales actualmente activos."""
        self._stop_listener()
        handlers = self._get_active_handlers()
        if handlers:
            # respect_handler_level=True: el listener filtra por el nivel de
            # cada handler real en lugar de emitir todos los registros.
            self._listener = QueueListener(
                self._log_queue, *handlers, respect_handler_level=True
            )
            self._listener.start()

    def _stop_listener(self) -> None:
        """Para el QueueListener de forma segura si está en marcha.

        QueueListener.stop() vacía la cola antes de unirse al hilo, garantizando
        que no se pierdan registros pendientes.
        """
        if self._listener is not None:
            self._listener.stop()
            self._listener = None

    # ------------------------------------------------------------------
    # Creación / sustitución del RotatingFileHandler
    # ------------------------------------------------------------------

    def create_file_handler(
        self,
        log_dir: str | None = None,
        max_bytes: int = 50 * 1024 * 1024,
        backup_count: int = 7,
    ) -> None:
        if log_dir is None:
            from external_tools import user_log_dir
            log_dir = user_log_dir()
        # Parar el listener ANTES de tocar los handlers reales para evitar que
        # el hilo del listener acceda a un handler cerrado o semiiniciado.
        self._stop_listener()

        if hasattr(self, "file_handler"):
            self.file_handler.close()

        # Crear directorio de logs si no existe (el CWD puede haber cambiado)
        log_path = Path(log_dir)
        log_path.mkdir(parents=True, exist_ok=True)

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        log_filename = log_path / f"app_{timestamp}.log"

        self.file_handler = RotatingFileHandler(
            log_filename,
            mode="a",
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
        )

    # ------------------------------------------------------------------
    # Configuración de niveles en los handlers reales
    # ------------------------------------------------------------------

    def set_console_handler(self) -> None:
        self.console_handler.setLevel(logging.INFO)

    def set_file_handler(self) -> None:
        self.file_handler.setLevel(logging.DEBUG)

    def set_handlers(self) -> None:
        """Configura niveles en los handlers reales y (re)arranca el listener."""
        if hasattr(self, "console_handler"):
            self.set_console_handler()
        if hasattr(self, "file_handler"):
            self.set_file_handler()
        self._start_listener()

    def show_handlers(self) -> None:
        print("Logger handlers:", self.logger.handlers)
        if self._listener:
            print("QueueListener handlers:", self._listener.handlers)

    # ------------------------------------------------------------------
    # Formateo
    # ------------------------------------------------------------------

    def set_formatter(self) -> None:
        formatter = logging.Formatter(
            # "{asctime} - {name} - {levelname} - {module}.{funcName}:{lineno} - {message}",
            "{asctime} - {levelname} - {module}.{funcName}:{lineno} - {message}",
            style="{",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        if hasattr(self, "console_handler"):
            self.console_handler.setFormatter(formatter)
        if hasattr(self, "file_handler"):
            self.file_handler.setFormatter(formatter)

    # ------------------------------------------------------------------
    # Manejo de excepciones no capturadas
    # ------------------------------------------------------------------

    def handle_uncaught_exception(self, exc_type, exc_value, exc_traceback):
        self.logger.critical(
            "uncaught exception, application will terminate.",
            exc_info=(exc_type, exc_value, exc_traceback),
        )

    def set_exception_handler(self) -> None:
        """Configura el manejador de excepciones no capturadas."""
        sys.excepthook = lambda exc_type, exc_value, exc_traceback: (
            self.handle_uncaught_exception(exc_type, exc_value, exc_traceback)
        )

    # ------------------------------------------------------------------
    # Habilitar / deshabilitar handlers en caliente
    # ------------------------------------------------------------------

    def set_handler_enabled(self, handler_type: str, enabled: bool) -> None:
        """
        Habilita o deshabilita un handler específico ajustando su nivel de
        filtrado. Al estar los handlers en el listener, el cambio de nivel
        es la única operación necesaria; no hace falta detener el listener.

        Args:
            handler_type: "file" o "console"
            enabled: True para habilitar, False para deshabilitar
        """
        handler = self.file_handler if handler_type == "file" else self.console_handler
        if enabled:
            handler.setLevel(logging.DEBUG if handler_type == "file" else logging.INFO)
        else:
            handler.setLevel(logging.CRITICAL + 1)


class ExternalToolError(RuntimeError):
    pass


def safe_pct(current: int, total: int) -> int:
    """
    Calcula el porcentaje de progreso de forma segura, evitando división por cero
    y recortando el resultado al rango [0, 100].

    Arguments:
    ---------
    - current - valor actual del progreso.
    - total - valor total sobre el que se calcula el porcentaje.
    """
    if total <= 0:
        return 0
    pct = int(current / total * 100)
    return max(0, min(100, pct))


def es_carpeta_panoramica(nombre_carpeta: str) -> bool:
    """
    Indica si una carpeta de vuelo corresponde a un panorama.

    Los panoramas vienen marcados en el estadillo con la columna PB a "Pano"
    (en vez de un identificador de punto base normal como A, B, 12...), de modo
    que gen_folder_struct genera carpetas `PBPano_V1`, `PBPano_V2`, ...
    Un panorama es un barrido en el que la cámara apunta a yaws muy distintos,
    así que NO tiene un giro común a todas sus imágenes: se trata como carpeta
    sin rotar (Degree 0) en vez de como error de rotación.

    Arguments:
    ---------
    - nombre_carpeta - nombre (basename) de la carpeta de vuelo a comprobar.
    """
    base = os.path.basename(str(nombre_carpeta or "").rstrip("/\\"))
    if not base.upper().startswith("PB"):
        return False
    identificador_pb = base[2:].split("_", 1)[0]
    return identificador_pb.strip().upper() == "PANO"


# Modos de resolucion de colision de `safe_move`. Son el contrato del flag
# `--modo-destino` del CLI: lo que decide si una segunda pasada sobre el mismo
# destino duplica, pisa u omite.
#
#   unico        - comportamiento historico: nunca pisa, sufija `_1`, `_2`...
#                  Sigue siendo el default y el unico correcto para los renombrados
#                  DENTRO de la carpeta de origen, donde la colision es entre dos
#                  imagenes distintas que aspiran al mismo nombre.
#   sobrescribir - la segunda pasada manda. Es lo que se quiere al reorganizar.
#   obviar       - si ya hay algo EN LA MISMA RUTA EXACTA, no se toca y no se mueve.
MODO_UNICO = "unico"
MODO_SOBRESCRIBIR = "sobrescribir"
MODO_OBVIAR = "obviar"
MODOS_DESTINO = (MODO_UNICO, MODO_SOBRESCRIBIR, MODO_OBVIAR)


def unique_dest(dest_path: str) -> str:
    """
    Devuelve una ruta de destino que no colisiona con un archivo existente.
    Si `dest_path` no existe, lo devuelve tal cual. Si existe, añade un sufijo
    numérico correlativo (`_1`, `_2`, ...) antes de la extensión hasta encontrar
    una ruta libre.

    Arguments:
    ---------
    - dest_path - ruta de destino candidata.
    """
    if not os.path.exists(dest_path):
        return dest_path

    nombre, extension = os.path.splitext(dest_path)
    contador = 1
    nuevo_dest = f"{nombre}_{contador}{extension}"
    while os.path.exists(nuevo_dest):
        contador += 1
        nuevo_dest = f"{nombre}_{contador}{extension}"
    return nuevo_dest


def safe_move(src: str, dest: str, modo: str = MODO_UNICO,
              descartar_origen_si_existe: bool = False) -> str | None:
    """
    Mueve `src` a `dest` resolviendo la colision segun `modo`. Relanza `OSError`
    añadiendo contexto de las rutas implicadas.

    Devuelve la ruta final del archivo movido, o `None` si no se movio nada
    (modo `obviar` con el destino ya ocupado). Quien cuente imagenes debe tratar
    ese `None` como "omitida", no como "procesada con exito silencioso".

    Arguments:
    ---------
    - src - ruta de origen del archivo a mover.
    - dest - ruta de destino deseada.
    - modo - uno de `MODOS_DESTINO`. Ver el comentario de las constantes.
    - descartar_origen_si_existe - solo aplica al modo `obviar`. Si el destino ya
      existe, BORRA `src` en vez de dejarlo donde esta. Esto es un *move*: si el
      fichero ya esta en su ruta de destino, la copia del origen sobra, y dejarla
      varada hace que la imagen acabe en DOS sitios a la vez sin que nadie avise
      —el contador la da por resuelta igual—. Es opt-in porque el `None` de
      `obviar` tambien lo consumen renombrados dentro de la propia carpeta de
      origen, donde borrar seria perder el fichero. Se sigue devolviendo `None`:
      la imagen esta omitida, no movida.
    """
    if modo not in MODOS_DESTINO:
        raise ValueError(f"modo de destino desconocido: {modo!r}; esperaba uno de {MODOS_DESTINO}")

    if es_uri_gcs(src) or es_uri_gcs(dest):
        # Al menos un lado es `gs://…`: la ruta POSIX de abajo (os.replace,
        # shutil.move) no aplica. Delega en la capa `atom_core.almacen`, sin
        # tocar nada del camino local que sigue el resto de esta función.
        return _safe_move_almacen(src, dest, modo, descartar_origen_si_existe)

    if modo == MODO_OBVIAR:
        if os.path.exists(dest):
            if descartar_origen_si_existe and os.path.abspath(src) != os.path.abspath(dest):
                # Solo es una copia sobrante si el contenido es IDENTICO. Mismo
                # nombre con bytes distintos son dos fotos: borrar el origen
                # perderia una. Se conserva con nombre unico junto al destino.
                import filecmp

                try:
                    # Si dest no es fichero regular (p. ej. directorio) no hay
                    # nada que comparar: cuenta como distinto.
                    iguales = os.path.isfile(dest) and filecmp.cmp(src, dest, shallow=False)
                except FileNotFoundError:
                    return None
                if not iguales:
                    distinto = unique_dest(dest)
                    try:
                        shutil.move(src, distinto)
                    except OSError as e:
                        raise OSError(f"Error moviendo '{src}' a '{distinto}': {e}") from e
                    return distinto
                try:
                    os.remove(src)
                except FileNotFoundError:
                    # Otro hilo del mismo reparto puede haberlo quitado ya. Que no
                    # exista es justo el estado que se buscaba.
                    pass
                except OSError as e:
                    raise OSError(f"Error descartando el origen '{src}' (ya existe '{dest}'): {e}") from e
            return None
        destino_final = dest
    elif modo == MODO_SOBRESCRIBIR:
        destino_final = dest
        if os.path.isdir(destino_final):
            # `shutil.move` sobre un directorio existente NO lo sobrescribe: mete
            # el fichero dentro. La funcion devolveria la ruta del directorio y
            # el llamante creeria que el fichero esta ahi. Mejor romper alto.
            raise OSError(f"Error moviendo '{src}' a '{destino_final}': el destino es un directorio")
        try:
            # `os.replace` es atomico: o el destino queda con el contenido nuevo o
            # se queda con el viejo, nunca vacio. Es la diferencia con borrar y
            # luego mover, que ante un fallo a medias deja al usuario sin ninguno
            # de los dos ficheros.
            os.replace(src, destino_final)
        except OSError as e:
            if getattr(e, "errno", None) != errno.EXDEV:
                raise OSError(f"Error moviendo '{src}' a '{destino_final}': {e}") from e
            # Origen y destino en sistemas de ficheros distintos: `os.replace` no
            # puede. Se copia a un temporal AL LADO del destino (mismo fs, para
            # que el replace final si sea atomico) y solo entonces se publica.
            # El sufijo lleva pid + aleatorio porque el pipeline corre 8 shards en
            # paralelo: un nombre fijo haria que dos procesos que caen aqui a la vez
            # se pisaran el temporal y uno publicara el fichero del otro.
            temporal = f"{destino_final}.atom-parcial-{os.getpid()}-{uuid.uuid4().hex[:8]}"
            try:
                shutil.copy2(src, temporal)
                os.replace(temporal, destino_final)
                os.remove(src)
            except OSError as e2:
                if os.path.exists(temporal):
                    try:
                        os.remove(temporal)
                    except OSError:
                        pass
                raise OSError(f"Error moviendo '{src}' a '{destino_final}': {e2}") from e2
        return destino_final
    else:
        destino_final = unique_dest(dest)

    try:
        shutil.move(src, destino_final)
    except OSError as e:
        raise OSError(f"Error moviendo '{src}' a '{destino_final}': {e}") from e
    return destino_final


def _unique_dest_almacen(dest: str) -> str:
    """Igual que `unique_dest`, pero vía `existe_ruta` (funciona con `gs://…`
    y con rutas locales por igual). `os.path.splitext` es seguro sobre una URI
    `gs://…`: solo toca la extensión, no el separador."""
    from atom_core.almacen import existe_ruta

    if not existe_ruta(dest):
        return dest
    nombre, extension = os.path.splitext(dest)
    contador = 1
    nuevo_dest = f"{nombre}_{contador}{extension}"
    while existe_ruta(nuevo_dest):
        contador += 1
        nuevo_dest = f"{nombre}_{contador}{extension}"
    return nuevo_dest


def _borrar_en_almacen(ruta: str) -> None:
    """Borra `ruta` (local o `gs://…`) tolerando que ya no exista (otro shard
    del mismo reparto puede haberla quitado ya), igual que hace el camino
    local de `safe_move` con `os.remove`."""
    from atom_core.almacen import abrir_almacen

    almacen, prefijo = abrir_almacen(ruta)
    try:
        almacen.borrar(prefijo)
    except FileNotFoundError:
        pass


def _contenido_identico_almacen(a: str, b: str) -> bool:
    """True si `a` y `b` (locales o `gs://`) tienen el mismo contenido: primero
    tamano (metadatos), luego md5. Si ambos son `gs://` y los dos blobs traen
    `md5_hash` en sus metadatos se comparan esos (sin descargar); si falta en
    alguno, o alguno es local, se calcula el md5 sobre copias locales (mismo
    cálculo exacto). Cualquier duda (fichero ausente) cuenta como distinto."""
    import hashlib

    from atom_core.almacen import abrir_almacen, abrir_para_lectura, es_uri_gcs, tamano_de

    try:
        if tamano_de(a) != tamano_de(b):
            return False

        if es_uri_gcs(a) and es_uri_gcs(b):
            alm_a, pref_a = abrir_almacen(a)
            alm_b, pref_b = abrir_almacen(b)
            md5_a = alm_a.md5_base64(pref_a) if hasattr(alm_a, "md5_base64") else None
            md5_b = alm_b.md5_base64(pref_b) if hasattr(alm_b, "md5_base64") else None
            if md5_a and md5_b:
                return md5_a == md5_b

        def _md5(ruta: str) -> str:
            h = hashlib.md5()
            with abrir_para_lectura(ruta) as ruta_local, open(ruta_local, "rb") as f:
                for trozo in iter(lambda: f.read(1 << 20), b""):
                    h.update(trozo)
            return h.hexdigest()

        return _md5(a) == _md5(b)
    except FileNotFoundError:
        return False


def _safe_move_almacen(src: str, dest: str, modo: str, descartar_origen_si_existe: bool) -> str | None:
    """Camino `gs://…` de `safe_move`: mismos modos y misma resolución de
    colisión que el POSIX, pero por debajo de `atom_core.almacen`.

    Decisión de semántica: si origen y destino resuelven al MISMO `Almacen`
    (mismo bucket, o el mismo backend local vía `abrir_almacen`), se usa
    `Almacen.mover` — un movimiento dentro del propio backend (rename de
    blob en GCS, `os.replace` en local), sin pasar por un temporal. Si son
    almacenes DISTINTOS (dos buckets distintos, o mezcla local↔`gs://`), no
    hay operación atómica posible entre backends: se COPIA leyendo con
    `abrir_para_lectura` (baja a un temporal local si hace falta) y
    publicando con `publicar_en`, y el origen se borra solo DESPUÉS de que
    esa escritura haya terminado con éxito. Si `publicar_en` lanza, el
    origen queda intacto — perder una imagen por un fallo de red a medio
    camino es inaceptable.
    """
    from atom_core.almacen import abrir_almacen, abrir_para_lectura, existe_ruta, publicar_en

    if modo == MODO_OBVIAR:
        if existe_ruta(dest):
            if descartar_origen_si_existe:
                almacen_src, prefijo_src = abrir_almacen(src)
                almacen_dest, prefijo_dest = abrir_almacen(dest)
                if almacen_src is almacen_dest and prefijo_src == prefijo_dest:
                    return None  # misma clave: nada que descartar
                if _contenido_identico_almacen(src, dest):
                    _borrar_en_almacen(src)
                    return None
                # Mismo nombre con bytes distintos: son dos fotos. Se conserva
                # el origen con nombre unico junto al destino (como la rama POSIX).
                distinto = _unique_dest_almacen(dest)
                try:
                    with abrir_para_lectura(src) as ruta_local:
                        publicar_en(ruta_local, distinto)
                except OSError as e:
                    raise OSError(f"Error moviendo '{src}' a '{distinto}': {e}") from e
                _borrar_en_almacen(src)
                return distinto
            return None
        destino_final = dest
    elif modo == MODO_SOBRESCRIBIR:
        destino_final = dest
        # `os.path.isdir` (el guardarraíl de la rama local contra pisar un
        # directorio) no tiene equivalente en GCS: no hay directorios vacíos
        # ni objetos "directorio", así que no se comprueba ahí. Sí se
        # conserva para el lado local cuando el destino es una ruta normal.
        if not es_uri_gcs(destino_final) and os.path.isdir(destino_final):
            raise OSError(f"Error moviendo '{src}' a '{destino_final}': el destino es un directorio")
    else:
        destino_final = _unique_dest_almacen(dest)

    almacen_src, prefijo_src = abrir_almacen(src)
    almacen_dest, prefijo_dest = abrir_almacen(destino_final)

    try:
        if almacen_src is almacen_dest:
            # Si origen y destino ya resuelven a la MISMA clave, no hay nada
            # que mover: llamar a `.mover()` de todos modos es redundante y,
            # sobre `AlmacenGCS`, sin este guardarrail el copy+delete internos
            # podian borrar el propio objeto (ver el no-op ya añadido en
            # `AlmacenGCS.mover`). Doble comprobación a propósito, igual que
            # ya hace el modo `obviar` un poco más arriba.
            if prefijo_src != prefijo_dest:
                almacen_src.mover(prefijo_src, prefijo_dest)
        else:
            with abrir_para_lectura(src) as ruta_local:
                publicar_en(ruta_local, destino_final)
            _borrar_en_almacen(src)
    except OSError as e:
        raise OSError(f"Error moviendo '{src}' a '{destino_final}': {e}") from e
    return destino_final


def safe_copy2(src: str, dest: str) -> str:
    """
    Copia `src` (preservando metadatos) a un destino único derivado de `dest`
    (sin sobreescribir archivos existentes). Relanza `OSError` añadiendo contexto
    de las rutas implicadas.

    Arguments:
    ---------
    - src - ruta de origen del archivo a copiar.
    - dest - ruta de destino deseada.
    """
    destino_final = unique_dest(dest)
    try:
        shutil.copy2(src, destino_final)
    except OSError as e:
        # Preservar la subclase concreta (p. ej. FileNotFoundError): algunos
        # llamadores hacen `except FileNotFoundError` a propósito para tolerar
        # CSVs ausentes. Reenvolver en un OSError base rompía ese manejo y
        # abortaba todo el pipeline en vez de saltar el archivo que falta.
        raise type(e)(f"Error copiando '{src}' a '{destino_final}': {e}") from e
    return destino_final


def run_external(cmd: list[str], timeout: float | None = 300) -> subprocess.CompletedProcess:
    """
    Ejecuta un comando externo de forma segura (siempre en lista, nunca shell string),
    capturando stdout/stderr. Lanza `ExternalToolError` si el proceso termina con
    returncode distinto de 0, o si se supera el timeout.

    Arguments:
    ---------
    - cmd - lista con el comando y sus argumentos.
    - timeout - segundos máximos de espera antes de abortar (None = sin límite).
    """
    try:
        resultado = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise ExternalToolError(f"Timeout ejecutando {cmd}: {e}") from e

    if resultado.returncode != 0:
        raise ExternalToolError(
            f"Comando {cmd} falló con returncode {resultado.returncode}: {resultado.stderr}"
        )
    return resultado


class Utils:
    """
    Clase que utilizaremos para programar funciones auxiliares y generales necesarias para llevar a cabo diferentes procesos y que no
    tienen cabida en otras clases.

    Methods
    -------
    get_images_from_dir(self, input_folder) -> list[str]
    extract_number_from_string(self, input_string) -> str
    """

    def __init__(self, organizer_logger: OrganizerLogger) -> None:
        self.organizer_logger = organizer_logger

    def get_images_from_dir(self, input_folder: str, exclude_patterns: list[str] = None, solo_fuente: bool = False) -> list[str]:
        """
        Función que obtiene las imágenes del directorio de entrada.

        Arguments:
        ---------
        - input_folder - carpeta de entrada.
        - exclude_patterns - lista de strings que si están presentes en el nombre del archivo, lo excluyen del resultado.
        - solo_fuente - si True, restringe a EXTS_FUENTE (excluye .tif/.tiff/.dng, que son salidas del pipeline, no fuentes a convertir/girar/comprimir).
        """
        exts = EXTS_FUENTE if solo_fuente else EXTS_IMAGEN
        # `listar_ficheros` solo entra en juego con `gs://…`; en local se deja
        # el `os.listdir` de siempre, sin pasar por la capa URI-aware, para no
        # arriesgar ninguna diferencia en el camino que ya usan a diario el
        # escritorio y la Raspberry Pi.
        nombres = listar_ficheros(input_folder) if es_uri_gcs(input_folder) else os.listdir(input_folder)
        files = natsorted(nombres)
        images = [file for file in files if os.path.splitext(file)[1].lower() in exts] # Si queremos obtener imágenes con diferentes extensiones, las cambiamos aquí.

        if exclude_patterns:
            images = [img for img in images if not any(pattern in img for pattern in exclude_patterns)]

        return images

    def get_tiff_images_from_dir(self, input_folder: str, exclude_patterns: list[str] = None) -> list[str]:
        """
        Función que obtiene las imágenes del directorio de entrada.

        Arguments:
        ---------
        - input_folder - carpeta de entrada.
        - exclude_patterns - lista de strings que si están presentes en el nombre del archivo, lo excluyen del resultado.
        """
        files = natsorted(os.listdir(input_folder))
        images = [file for file in files if file.endswith(('tif', 'tiff', 'TIF', 'TIFF'))] # Si queremos obtener imágenes con diferentes extensiones, las cambiamos aquí.

        if exclude_patterns:
            images = [img for img in images if not any(pattern in img for pattern in exclude_patterns)]

        return images

    def get_tmcs_from_dir(self, input_folder: str) -> list[str]:
        """
        Función que obtiene los archivos tmc del directorio de entrada.

        Arguments:
        ---------
        - input_folder - carpeta de entrada.
        """
        files = os.listdir(input_folder)
        tmcs = [file for file in files if file.endswith(('TMC', 'tmc'))]   # Si queremos obtener archivos con diferentes extensiones, las cambiamos aquí.
        return tmcs

    def get_logs_from_dir(self, input_folder: str) -> list[str]:
        """
        Función que obtiene los archivos log del directorio de entrada.

        Arguments:
        ---------
        - input_folder - carpeta de entrada.
        """
        files = os.listdir(input_folder)
        logs = [file for file in files if os.path.splitext(file)[1] == ".log"]   # Si queremos obtener archivos con diferentes extensiones, las cambiamos aquí.
        return logs

    def extract_number_from_string(self, input_string: str) -> str:
        """
        Función que extrae los números que existen dentro de un string, junto con "-" y ".", para tener en cuenta los negativos.

        Arguments:
        ---------
        - input_string - string de entrada del que queremos.
        """
        return ''.join([n for n in input_string if n.isdigit() or n=="-"or n=="." ])


    def hide_folder_on_windows(self, folder: str) -> None:
        """Marca `folder` como oculta en Windows (atributo FILE_ATTRIBUTE_HIDDEN).

        El prefijo `_` basta para que ordene al final, pero en el Explorador sigue a
        la vista. Es SOLO cosmético: el contenido se lee igual esté oculta o no, así
        que un fallo aquí no puede afectar al pipeline y se traga en silencio. En
        Linux/macOS no hace nada (no existe el atributo).
        """
        if os.name != "nt":
            return
        try:
            import ctypes

            FILE_ATTRIBUTE_HIDDEN = 0x02
            ctypes.windll.kernel32.SetFileAttributesW(str(folder), FILE_ATTRIBUTE_HIDDEN)
        except Exception:
            pass

    def prepare_output_folder(self, output_folder: str, words_list: list[str]) -> None:
        """
        Función que gestiona la carpeta de salida, comprobando que las carpetas que se encuentran en la lista de entrada existen. Si no es así las crea.

        Arguments:
        ---------
        - output_folder - carpeta de salida.
        - words_list - lista de carpetas para comprobar y, si no existen, crear.
        """
        if es_uri_gcs(output_folder):
            # En GCS no hay directorios que crear: el prefijo aparece solo en
            # cuanto se sube el primer objeto ahí dentro (ver `publicar_en`).
            return
        # `exist_ok=True` y no el `if w not in list_dir` a secas: entre el listado y
        # el makedirs hay una ventana en la que otro proceso puede haber creado la
        # misma carpeta, y entonces esto reventaba con FileExistsError. Deja de ser
        # teórico desde que el trabajo se reparte entre N tareas que escriben en el
        # MISMO destino (atom_core/sharding): las N llaman aquí con ["RGB",
        # "TERMICA"] nada más arrancar, a la vez.
        for w in words_list:
            os.makedirs(os.path.join(output_folder, w), exist_ok=True)  # Crea carpeta si no existe

    def get_nombres_columnas(self, columns_list: list[str]) -> dict[str, str]:
        """
        Función que devuelve un diccionario con clave, la variable que quiero leer y el valor de esa variable en el idioma del estadillo

        Arguments:
        ---------
        - columns_list: los valores de las columnas de un dataframe que se comprobarán.
        """

        EN = {"Empresa":"Enterprise","Trabajo":"Project","Fecha":"Date","Piloto":"Pilot","Equipo_de_vuelo":"Flight_equipment","Pitch":"Pitch",
              "Hora_de_inicio":"Initial_hour","Hora_final":"Final_hour","PB":"PB","Vuelo":"Flight","Desplazado":"Displaced","Vel_vuelo":"Flight_speed",
              "Alt_vuelo":"Flight_height","Vel_de_aire":"Air_speed","Temp_aire":"Air_temp","Nubes":"Clouds","Radiacion":"Radiation","Tiempo_vuelo":"Flight_time",
              "Dist_Recorrida":"Dist_Travelled","Set_Bat_1":"Set_Bat_1","Set_Bat_2":"Set_Bat_2","Set_Bat_3":"Set_Bat_3","Volt_inicial":"Initial_volt",
              "Volt_final":"Final_volt","GB1/":"GB1/","GB2/":"GB2/","Anotaciones":"Annotations","Termica":"REC","RGB":"RGB","Cali_Ini":"Initial_Cali"
              ,"Cali_Final":"Final_Cali","Tipologia":"Typology","Vuelo_abortado":"Flight_aborted"}

        ES = {"Empresa":"Empresa","Trabajo":"Trabajo","Fecha":"Fecha","Piloto":"Piloto","Equipo_de_vuelo":"Equipo_de_vuelo","Pitch":"Pitch",
              "Hora_de_inicio":"Hora_de_inicio","Hora_final":"Hora_final","PB":"PB","Vuelo":"Vuelo","Desplazado":"Desplazado","Vel_vuelo":"Vel_vuelo",
              "Alt_vuelo":"Alt_vuelo","Vel_de_aire":"Vel_de_aire","Temp_aire":"Temp_aire","Nubes":"Nubes","Radiacion":"Radiacion","Tiempo_vuelo":"Tiempo_vuelo",
              "Dist_Recorrida":"Dist_Recorrida","Set_Bat_1":"Set_Bat_1","Set_Bat_2":"Set_Bat_2","Set_Bat_3":"Set_Bat_3","Volt_inicial":"Volt_inicial",
              "Volt_final":"Volt_final","GB1/":"GB1/","GB2/":"GB2/","Anotaciones":"Anotaciones","Termica":"Termica","RGB":"RGB","Cali_Ini":"Cali_Ini"
              ,"Cali_Final":"Cali_Final","Tipologia":"Tipologia","Vuelo_abortado":"Vuelo_abortado"}

        if "Vuelo" in columns_list:  # Comprobamos que en la lista de los nombres de las columnas está Vuelo (nombres por lo tanto en español), si no lo está,
            # por ahora será inglés la otra opción.
            return ES
        else:
            return EN

    def get_program_dir_installation(self, program_name: str):
        """
        Returns the installation directory for the specified program_name. No siempre funciona, pero puede ser útil para otros desarrollos.

        Arguments:
        ---------
        - program_name - nombre del programa que se quiere buscar.
        """
        # winreg solo existe en Windows: import diferido para que el resto del
        # módulo (y la app) pueda importarse en Linux/macOS. Fuera de Windows no
        # hay registro que consultar, así que degradamos al valor por defecto.
        try:
            import winreg
        except ImportError:
            self.organizer_logger.logger.info(
                f"winreg no disponible en esta plataforma; no se puede localizar {program_name}."
            )
            return None

        # Open the uninstall registry key
        key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, "SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Uninstall")

        # Get the number of subkeys (installed programs)
        num_subkeys = winreg.QueryInfoKey(key)[0]

        # Loop through each subkey
        for i in range(num_subkeys):
            # Get the name of the subkey
            subkey_name = winreg.EnumKey(key, i)

            # Open the subkey
            subkey = winreg.OpenKey(key, subkey_name)

            # Get the display name and installation directory values
            try:
                display_name = winreg.QueryValueEx(subkey, "DisplayName")[0]
                install_dir = winreg.QueryValueEx(subkey, "InstallLocation")[0]
            except OSError:
                # If the DisplayName or InstallLocation values don't exist, skip this subkey
                continue

            if display_name.lower() == program_name.lower():
                self.organizer_logger.logger.info(f"El directorio de instalación para {program_name} es {install_dir}")
                return install_dir


        # If the program_name is not found, return None
        self.organizer_logger.logger.info(f"{program_name} no está instalado en este ordenador.")
        return None

    def rename_log(self, nombre_archivo):
        """
        Renombra el log con otro nombre si ya existe, utilizando números correlativos.

        Arguments:
        ---------
        - nombre_archivo - nombre del archivo que no se quiere sobrescribir.
        """
        # Verificar si el archivo ya existe
        if os.path.exists(nombre_archivo):
            # Obtener el nombre y la extensión del archivo
            nombre, extension = os.path.splitext(nombre_archivo)

            # Inicializar un contador
            contador = 1

            # Generar un nuevo nombre de archivo con un número correlativo
            nuevo_nombre = f"{nombre}_{contador}{extension}"

            # Mientras el archivo con el nuevo nombre ya exista, seguir aumentando el contador
            while os.path.exists(nuevo_nombre):
                contador += 1
                nuevo_nombre = f"{nombre}_{contador}{extension}"

            # Renombrar el archivo con el nuevo nombre
            # os.rename(nombre_archivo, nuevo_nombre)
            self.organizer_logger.logger.info(f"El archivo {nombre_archivo} ha sido renombrado como {nuevo_nombre}")
            return nuevo_nombre

        return nombre_archivo

    def return_thermoviewer_path(self) -> str:
        """
        Función para encontrar la ruta del Thermoviewer.
        A priori se añaden solo dos posibles Paths al programa ThermoViewer, si el programa está en otros distintos el script se interrumpirá
        """

        ruta_thermoviewer = r"C:/Program Files (x86)/ThermoViewer/ThermoViewer.exe"
        if not os.path.exists(ruta_thermoviewer):
            ruta_thermoviewer = r"C:/Windows/ThermoViewer/ThermoViewer.exe"
            if not os.path.exists(ruta_thermoviewer):
                self.organizer_logger.logger.info('ERROR: NO SE HA ENCONTRADO INSTALACION DEL PROGRAMA THERMOVIEWER')
        return ruta_thermoviewer


    def check_size(self, file: str, min_size: int) -> bool:
        """
        Comprueba si el tamaño del archivo de entrada es mayor que el tamaño mínimo del argumento. Si es mayor, devuelve un True y si es menor, devuelve un False.

        Arguments:
        ---------
        - file - nombre del archivo del que se quiere comparar el tamaño.
        - min_size - tamaño mínimo que tiene que tener el archivo a comparar.
        """
        size_file = os.path.getsize(os.path.join(file))
        self.organizer_logger.logger.info("El tamaño del archivo {0} es: {1}".format(file, str(size_file)))
        if size_file > min_size:
            return True
        else:
            return False

    def contar_imagenes_or_tmc(self, folder: str, tmc: bool = False, exclude_patterns: list[str] = None, exclude_folders: list[str] = None, filtro_nombre = None, recursivo: bool = True) -> int:
        """
        Cuenta las imágenes que hay dentro de todos los directorios que existen en la carpeta de entrada.
        Devuelve el número de imágenes existentes dentro de la carpeta de entrada y de todos sus subdirectorios.

        Arguments:
        ---------
        - folder - nombre de la carpeta en la que se quieren contar las imágenes.
        - tmc - si True, cuenta archivos TMC en lugar de imágenes.
        - exclude_patterns - lista de strings que si están presentes en el nombre del archivo, lo excluyen del conteo.
        - exclude_folders - lista de nombres de carpetas que se excluirán del recorrido junto con todos sus subdirectorios.
        - filtro_nombre - callable nombre -> bool. Solo se cuentan los archivos que
          lo pasan. Lo usa el reparto entre tareas (`sharding.toca_imagen`) para
          contar SOLO las imágenes de una tarea: el total esperado de un shard es
          el suyo, no el del destino entero.
        - recursivo - si False, cuenta SOLO el nivel superior de `folder`, sin
          bajar a los subdirectorios. Lo necesita quien cuenta la ENTRADA de una
          fase que escribe dentro de su propia carpeta de entrada (`struct`:
          lee de `TERMICA/` y `RGB/` y escribe en `TERMICA/PBx/PBx_Vy/`). Ahí el
          árbol entero mete en el total lo ya organizado de una pasada anterior
          —que nadie va a mover— y el run acaba en falso "No hay
          correspondencia". El mismo universo que recorren `os.listdir` en
          `organizar_imagenes_en_vuelos` y `get_images_from_dir` en
          `_contar_sobrantes_propios`.
        """
        excluded_folders_set = set(exclude_folders) if exclude_folders else set()
        # SIN_ORDENAR es una carpeta de aparcado de imágenes huérfanas (fuera del
        # estadillo): nunca es contenido válido que deba contarse en el total
        # esperado de ninguna fase. Excluirla siempre evita el falso "no hay
        # correspondencia entre número inicial y final" en las fases posteriores
        # a la Estructura de carpetas (que cuentan sobre output_folder).
        excluded_folders_set.add("SIN_ORDENAR")
        contador = 0
        if es_uri_gcs(folder):
            # `almacen.listar` es siempre recursivo (en GCS no hay "bajar de
            # nivel": listar YA trae todo lo que cuelga del prefijo). Se
            # reconstruyen aquí los mismos criterios que aplica el `os.walk` de
            # abajo (exclusión de carpeta a CUALQUIER nivel, y `recursivo=False`
            # cortando al primer nivel) filtrando por la profundidad del path
            # relativo, en vez de por el recorrido del propio `os.walk`.
            almacen, prefijo = abrir_almacen(folder)
            for relativo in almacen.listar(prefijo):
                resto = relativo[len(prefijo):].strip("/") if prefijo else relativo
                if not resto:
                    continue
                partes = resto.split("/")
                archivo = partes[-1]
                directorios_intermedios = partes[:-1]
                if excluded_folders_set & set(directorios_intermedios):
                    continue
                if not recursivo and directorios_intermedios:
                    continue
                if exclude_patterns and any(pattern in archivo for pattern in exclude_patterns):
                    continue
                if filtro_nombre is not None and not filtro_nombre(archivo):
                    continue
                if not tmc and os.path.splitext(archivo)[1].lower() in EXTS_IMAGEN:
                    contador += 1
                elif tmc and archivo.endswith(('tmc', 'TMC')):
                    contador += 1
            return contador

        for ruta, directorios, archivos in os.walk(folder):
            directorios[:] = [d for d in directorios if d not in excluded_folders_set]
            for archivo in archivos:
                if exclude_patterns and any(pattern in archivo for pattern in exclude_patterns):
                    continue
                if filtro_nombre is not None and not filtro_nombre(archivo):
                    continue
                if not tmc and os.path.splitext(archivo)[1].lower() in EXTS_IMAGEN:  # mismo predicado que get_images_from_dir (evita descuadre total/procesadas → falso "no correspondencia" en fase Separación)
                    contador += 1
                elif tmc and archivo.endswith(('tmc', 'TMC')):
                    contador += 1
            if not recursivo:
                # `os.walk` produce primero la propia carpeta, así que cortar
                # tras la primera vuelta deja exactamente su nivel superior. Una
                # carpeta inexistente no produce nada y devuelve 0, igual que en
                # el modo recursivo.
                break
        return contador

    def change_to_rational(self, number):
        """convert a number to rational
        Keyword arguments: number
        return: tuple like (1, 2), (numerator, denominator)
        """
        f = Fraction(str(number))
        return (f.numerator, f.denominator)

    def check_suffix_within_the_name(self, file_name: str, suffix_list: str):
        """Esta función comprueba si alguno de las terminaciones que se encuentran en la lista están incluidas dentro del nombre del archivo

        Arguments:
        ---------
        file_name: el nombre del archivo que se quiere comprobar
        suffix_list: la lista de terminaciones que se cubren desde el interfaz
        """
        for suffix in tuple(suffix_list.rsplit(",")):
            position = file_name.find(suffix)
            if position != -1:
                return file_name[:position + len(suffix)] # Devuelve las letras del archivo desde 0 hasta la última letra del sufijo. No devuelve lo que hay posteriormente.
        return file_name

    def logging_time(self, progress_callback = None, start_time: float = 0.0, start: bool = True):
        if start:
            return time.perf_counter()
        else:
            processed_time = time.perf_counter() - start_time

            # Calculamos horas, minutos y segundos completos.
            hours = int(processed_time // 3600)
            minutes = int((processed_time % 3600) // 60)
            seconds = int(processed_time % 60)

            # Construimos el mensaje según la duración.
            if hours > 0:
                progress_callback.emit(f"\nEl tiempo de procesado ha sido de {hours} horas, {minutes} minutos y {seconds} segundos.")
                return f"El tiempo de procesado ha sido de {hours} horas, {minutes} minutos y {seconds} segundos."
            elif minutes > 0:
                progress_callback.emit(f"\nEl tiempo de procesado ha sido de {minutes} minutos y {seconds} segundos.")
                return f"El tiempo de procesado ha sido de {minutes} minutos y {seconds} segundos."
            else:
                progress_callback.emit(f"\nEl tiempo de procesado ha sido de {processed_time:.2f} segundos.")
                return f"El tiempo de procesado ha sido de {processed_time:.2f} segundos."


"""Configuraciones inmutables que capturan el estado de la UI en el hilo GUI.

Módulo PURO (solo `dataclasses` de stdlib, sin dependencias de Qt) para que las funciones
de negocio de `gui.py` puedan recibir todos sus parámetros ya
resueltos (`RunConfig`) en vez de leer widgets `self.le_*`/`self.sb_*`/`self.cb_*`/`self.rb_*`
directamente desde el hilo del `Worker` (QThreadPool), que es indefinido en Qt.

`MainWindow._capture_run_config()` es el único punto que debe leer los widgets, y siempre
se ejecuta en el hilo GUI, antes de arrancar el `Worker`.
"""


# --- criterio de rotación: valores que NO se deben tener que tocar -----------
# El giro se decide comparando el GimbalYawDegree con ±90 (gui.py:2388-2391):
#   rotar 90  si  90 - subs_to_angle < yaw <  90 + add_to_angle
#   rotar 270 si -90 - subs_to_angle < yaw < -90 + add_to_angle
# El margen NO es un ajuste fino: es lo que hace que el intervalo EXISTA. Con 0
# queda `90 > yaw > 90`, que está vacío, y entonces no rota nada nunca, pase lo
# que pase con las imágenes. Ese era el valor por defecto, y es la razón de que
# ningún vuelo saliera girado.
#
# 80 sale de los vuelos reales, no de un número redondo:
#   - ZARATAN (4632 térmicas, rejilla de inspección): yaw entre -101.6 y -97.7.
#     Un margen estrecho (±10 -> intervalo (-100, -80)) ya dejaría fuera parte
#     del vuelo. Con 80 -> (-170, -10), entra todo.
#   - PLANTA_B (vuelo suelto): hay tomas con yaw -1.4, que NO se deben rotar. Un
#     margen de 90 -> (-180, 0) las rotaría por error; con 80 caen en la zona
#     muerta de ±10 alrededor de 0 y 180 y se clasifican bien.
# O sea: 80 era el mayor margen que distinguía "cámara perpendicular a la línea
# de vuelo" de "cámara alineada con ella".
# 2026-10-07 (decisión de Rodrigo): el default pasa a 45 -> cuadrante más cercano.
# Con 80, un yaw -18 (KL91, casi norte) caía en (-170, -10) y se giraba 270 por
# error. Con 45: 90 -> (45, 135), 270 -> (-135, -45), el resto = 0 (incluido 180,
# no existe banda 180: un vuelo mirando al sur no se gira).
ROTATION_YAW_MARGIN = 45
# Máximo admitido: con más de 45 las bandas de 90 y 270 se solapan con las de
# 0/180 y un mismo yaw cae en dos cuadrantes.
ROTATION_YAW_MARGIN_MAX = 45
# Porcentaje MÍNIMO de imágenes del vuelo que deben coincidir para aplicar la
# decisión a todo el vuelo (pipeline.py:1177). 50 = mayoría simple. El 95 del
# comentario original es frágil: un vuelo con un 6% de tomas raras se quedaría
# SIN rotar nada. Y 0 es peor todavía: una sola imagen desviada arrastra al
# vuelo entero, porque basta con que su categoría sea la primera no vacía.
ROTATION_MIN_AGREEMENT_PCT = 50

# Sufijo de la copia girada del JPG térmico. LEGADO: solo lo generó la v3.4.5.
#
# Aquella versión giraba a una copia aparte para no re-encodar el `*_T.JPG` (es un
# R-JPEG propietario de DJI: al re-guardarlo con PIL se pierde el payload
# radiométrico y ya no se puede volver a convertir a TIFF). Pero eso dejaba la
# salida DUPLICADA —la girada con otro nombre y la original sin girar— y Cas lo
# rechazó (2026-08-05): desde 3.4.6 el JPG térmico se gira EN SU SITIO, al final,
# cuando el conversor ya ha terminado con él.
#
# La constante se mantiene porque los listados del pipeline siguen excluyendo el
# patrón: si se re-procesa una carpeta salida de 3.4.5, sus `_ROT` no pueden
# entrar en la conversión ni descuadrar `jpg_count == tiff_count`.
ROTATED_JPG_SUFFIX = "_ROT"

# Subcarpeta de `CSVs/` donde las versiones anteriores dejaban el criterio de giro
# (`<vuelo>_Videofiles.csv`). Ya NO se escribe: el giro va a la tabla `vuelos` del
# manifiesto (`GenStructFolder.registrar_giro_vuelo`). Se conserva solo para que
# `read_auto_rotate_degree` pueda LEER ese CSV (y los de ubicaciones aún más
# antiguas) al re-procesar carpetas de versiones previas.
CRITERIO_DIRNAME = "_criterio"


def sane_rotation_criteria(add_to_angle, subs_to_angle, max_error):
    """
    Devuelve (add_to_angle, subs_to_angle, max_error) utilizables, sustituyendo
    por el valor sano cualquiera que sea 0, negativo o no numérico.

    Ninguno de los tres tiene un uso legítimo en <= 0: margen 0 es un intervalo
    de decisión vacío y un porcentaje de acuerdo 0 acepta cualquier minoría. Se
    sanea en un único punto porque los valores llegan por tres caminos distintos
    (formulario webview, `advanced`, y los spinbox de la GUI Qt) y basta con que
    uno de ellos traiga un 0 para que el vuelo entero se quede sin rotar.
    """
    def _sano(valor, defecto, maximo=None):
        try:
            if float(valor) <= 0:
                return defecto
            if maximo is not None and float(valor) > maximo:
                return maximo
            return valor
        except (TypeError, ValueError):
            return defecto

    return (_sano(add_to_angle, ROTATION_YAW_MARGIN, ROTATION_YAW_MARGIN_MAX),
            _sano(subs_to_angle, ROTATION_YAW_MARGIN, ROTATION_YAW_MARGIN_MAX),
            _sano(max_error, ROTATION_MIN_AGREEMENT_PCT))


@dataclass(frozen=True)
class CompressRgbsConfig:
    input_folder: str
    output_folder: str
    compress_level: int
    include_subfolders: bool


@dataclass(frozen=True)
class GenMetaLocationConfig:
    input_folder: str
    flight_height: float
    calculate_proyected_distance: bool
    mode_meta: bool
    mode_location: bool
    mode_location_and_meta: bool


@dataclass(frozen=True)
class SplitImagesConfig:
    input_folder: str
    output_folder: str
    end_rgb_extra_files: str
    end_thermo_files: str
    end_rgb_files: str
    estad: str
    choose_mode_size: bool
    max_size: str
    compress_rgb: bool
    compress_level: int
    rename_images: bool
    mismatch_hours: int
    mismatch_minutes: int
    organize_images: bool
    cropping_rgb: bool
    cropping_mode_auto: bool
    crop_percentage: str
    gen_meta_location: bool
    gen_thumbnails: bool
    seconds_range: float
    include_v: bool
    calculate_proyected_distance: bool
    flight_height: float
    gen_thumbnails_rotate_90: bool
    gen_thumbnails_add_to_angle: int
    gen_thumbnails_max_error: int
    gen_thumbnails_subs_to_angle: int
    choose_mode_auto: bool
    gen_thumbnails_rgb: bool
    gen_thumbnails_termica: bool
    convert_to_tif: bool
    convert_to_tif_dron_selector: str
    convert_to_tif_emissivity: float
    convert_to_tif_humidity: float
    convert_to_tif_temp_auto: int
    convert_to_tif_up_temperature: float
    convert_to_tif_low_temperature: float
    convert_to_tiff_rotate_90: bool
    convert_to_tiff_rotate_minus_90: bool
    convert_to_tiff_rotate_auto: bool
    convert_to_tif_solo_seleccion_atom: bool
    convert_to_tif_create_gray_scale_images: bool
    # Que hacer cuando el destino ya tiene un fichero en la ruta exacta que toca.
    # Default `sobrescribir`: la segunda pasada manda. El historico `unico`
    # (sufijos `_1`) NO es una opcion aqui — era la causa de que reorganizar
    # PRUEBA dejara 5.049 objetos a partir de 2.516.
    modo_destino: str = MODO_SOBRESCRIBIR
    # orientación de la planta de la inspección elegida ("Horizontal",
    # "Vertical", "Varias"), tal cual, sin normalizar. Vacío si no hay
    # inspección elegida o si la API de la Suite todavía no manda el campo
    # (ver `atom_core/inspecciones.py`, decisión 2026-09-28).
    orientacion: str = ""
    # Cámara RGB que se recorta cuando la tanda trae `_W` y `_Z` ("Z" | "W";
    # ver `atom_core.camara_rgb`). Sin `_Z` en la tanda no tiene efecto.
    camara_rgb: str = "Z"
    # True si la cámara vino pedida explícitamente (`--camara-rgb`), no de Config.ini/defecto:
    # una cámara explícita que contradice la del índice guardado es error.
    camara_rgb_explicita: bool = False
    # JSON con `[params]` y `[advanced]` con los que se lanzo el run; lo rellena
    # `organize.run_task` y lo guarda el manifiesto en `ejecuciones.params_json`.
    params_run_json: str = ""


@dataclass(frozen=True)
class GenThumbnailsConfig:
    input_folder: str
    rgb: bool
    termica: bool
    termica_2: bool
    add_to_angle: int
    subs_to_angle: int
    max_error: int
    choose_mode_auto: bool
    rotate_90: bool
    aerotools_input_folder: str
    aerotools_rgb: bool
    aerotools_termica: bool
    aerotools_add_to_angle: int
    aerotools_subs_to_angle: int
    aerotools_max_error: int


@dataclass(frozen=True)
class RenameImagesConfig:
    output_folder: str


@dataclass(frozen=True)
class ExtractionConfig:
    folder: str
    output_folder: str
    estad: str
    auto: bool
    pre_extraction: bool
    extraction: bool
    temp_max: int
    temp_min: int


@dataclass(frozen=True)
class GenStructFolderConfig:
    output_folder: str
    estad: str
    organize_images: bool
    include_v: bool
    seconds_range: float
    mismatch_hours: int
    mismatch_minutes: int
    modo_destino: str = MODO_SOBRESCRIBIR


@dataclass(frozen=True)
class RgbAerotoolsConfig:
    input_folder: str
    output_folder: str
    estad: str
    logs_folder: str
    compress_rgb: bool
    compress_level: int
    geotagging: bool
    organize_images: bool
    rename_images: bool
    mismatch_hours: int
    mismatch_minutes: int
    seconds_range_image_estad: float
    seconds_range_log_estad: float


@dataclass(frozen=True)
class ManualGeotaggingConfig:
    select_images_folder: str
    select_log: str
    logs_folder: str
    estad: str
    rgb_aerotools_logs_folder: str


@dataclass(frozen=True)
class ConvertToTifConfig:
    input_folder: str
    create_gray_scale_images: bool
    solo_seleccion_atom: bool
    temp_auto: int
    emissivity: float
    humidity: float
    low_temperature: float
    up_temperature: float
    rotate_90: bool
    rotate_minus_90: bool
    rotate_auto: bool
    dron_selector: str


@dataclass(frozen=True)
class RgbCroppingConfig:
    output_folder: str
    choose_mode_auto: bool
    crop_percentage: str


@dataclass(frozen=True)
class TifRotatingConfig:
    input_folder_2: str
    rotate_180: bool
    rotate_90: bool
    rotate_minus_90: bool
    forzar_giro: bool = False


@dataclass(frozen=True)
class RunConfig:
    compress_rgbs: CompressRgbsConfig
    gen_meta_location: GenMetaLocationConfig
    split_images: SplitImagesConfig
    gen_thumbnails: GenThumbnailsConfig
    rename_images: RenameImagesConfig
    extraction: ExtractionConfig
    gen_struct_folder: GenStructFolderConfig
    rgb_aerotools: RgbAerotoolsConfig
    manual_geotagging: ManualGeotaggingConfig
    convert_to_tif: ConvertToTifConfig
    rgb_cropping: RgbCroppingConfig
    tif_rotating: TifRotatingConfig


def can_start(busy: bool, active_threads: int) -> bool:
    """
    Determina si se puede lanzar un nuevo procesado.

    Arguments:
    ---------
    - busy - flag manual que indica si MainWindow considera que ya hay un procesado en curso.
    - active_threads - QThreadPool.globalInstance().activeThreadCount() (o el pool de la instancia), número de hilos actualmente ejecutando un Worker.
    """
    return not busy and active_threads == 0


class StopGate:
    """
    Puerta que gestiona el flag de parada de un procesado completo (un run_thread), garantizando
    que solo se resetea a False UNA vez al inicio de dicho procesado (arm()), y que ninguna llamada
    intermedia durante las subfases puede pisar un stop=True ya solicitado por el usuario.
    """

    def __init__(self) -> None:
        self._stop = False
        self._armed = False

    def arm(self) -> None:
        """
        Prepara la puerta para un nuevo procesado. Debe llamarse UNA vez al arrancar (equivalente
        a prepare_log:1932). Si ya está armada (hay un procesado en curso y alguna subfase
        intermedia vuelve a llamar a esta función, como ocurre hoy en 17 puntos de
        gui.py), es un no-op: no resetea `self._stop`.
        """
        if not self._armed:
            self._stop = False
            self._armed = True

    def request_stop(self) -> None:
        """Marca que el usuario ha pulsado 'Parar'. Persiste hasta el próximo disarm()."""
        self._stop = True

    def is_stopped(self) -> bool:
        """Devuelve el estado actual del flag de parada."""
        return self._stop

    def disarm(self) -> None:
        """
        Se llama al terminar TODO el run_thread (thread_complete), para permitir un arm() limpio
        en el siguiente procesado que lance el usuario.
        """
        self._armed = False


#: Coste de RAM que se le presupone a un worker del pool, en MB. Una imagen de 48 MP
#: descomprimida ocupa ~144 MB, y PIL tiene el original y el transpuesto vivos a la vez;
#: sumando su `_CROP` y el intérprete del proceso hijo, ~600 MB es un presupuesto holgado.
MB_POR_WORKER = 600

#: Núcleos que se dejan libres SIEMPRE. Sin esto el pool ocupa la máquina entera y el
#: usuario ve la aplicación (y el resto de su ordenador) congelada mientras procesa.
NUCLEOS_RESERVADOS = 1


def _en_cloud_run() -> bool:
    """¿Estamos dentro de un Cloud Run Job en vez del ordenador del usuario?

    La reserva de núcleos existe para que la interfaz no se congele mientras el pool
    trabaja. En un contenedor headless no hay interfaz que proteger y el vCPU reservado
    es capacidad alquilada que se queda parada, así que ahí no se reserva nada.
    """
    return bool(os.environ.get("CLOUD_RUN_TASK_INDEX") or os.environ.get("K_SERVICE")
                or os.environ.get("CLOUD_RUN_JOB") or os.environ.get("CLOUD_RUN_EXECUTION"))


def _leer_texto(ruta: str):
    try:
        with open(ruta, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return None


def _cuota_cgroup_cpu():
    """vCPU que el cgroup permite al contenedor (`cpu.max` v2 o `cfs_quota` v1), REDONDEADA
    al entero más cercano (Cloud Run da cuotas como 399000/100000 en 4 vCPU: truncar daba 3), o None
    si no hay tope. `os.cpu_count()` ve los núcleos del HOST, no los del contenedor."""
    v2 = _leer_texto("/sys/fs/cgroup/cpu.max")
    try:
        if v2:
            cuota, periodo = v2.split()[:2]
            if cuota != "max":
                return max(1, round(int(cuota) / int(periodo)))
            return None
        cuota = _leer_texto("/sys/fs/cgroup/cpu/cpu.cfs_quota_us")
        periodo = _leer_texto("/sys/fs/cgroup/cpu/cpu.cfs_period_us")
        if cuota and periodo and int(cuota) > 0:
            return max(1, round(int(cuota) / int(periodo)))
    except (ValueError, ZeroDivisionError):
        pass
    return None


def cpus_efectivas() -> int:
    """vCPU REALES de este proceso: afinidad de CPU y cuota del cgroup (el menor).
    Es la base de todos los tamaños de pool (RGB procesos, térmica hilos, exiftool)."""
    try:
        n = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        n = os.cpu_count() or 1
    cuota = _cuota_cgroup_cpu()
    if cuota and _en_cloud_run():
        # En Cloud Run la cuota es lo que se paga; la afinidad a veces da 3 con 4 vCPU.
        return max(1, cuota)
    return max(1, min(n, cuota) if cuota else n)


def memoria_cgroup_mb():
    """RAM libre (MB) dentro del límite del cgroup (`memory.max` - `memory.current`, o v1),
    o None si el contenedor no tiene tope."""
    for limite_p, uso_p in (("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory.current"),
                            ("/sys/fs/cgroup/memory/memory.limit_in_bytes",
                             "/sys/fs/cgroup/memory/memory.usage_in_bytes")):
        limite = _leer_texto(limite_p)
        if limite is None or limite == "max":
            continue
        try:
            limite_b = int(limite)
            if limite_b >= 1 << 60:  # v1 sin tope
                continue
            uso_b = int(_leer_texto(uso_p) or 0)
        except ValueError:
            continue
        return max(0.0, (limite_b - uso_b) / (1024 * 1024))
    return None


def memoria_limite_cgroup_mb():
    """Límite de RAM (MB) del cgroup (`memory.max` v2 / `limit_in_bytes` v1), o None."""
    for ruta in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        limite = _leer_texto(ruta)
        if limite is None or limite == "max":
            continue
        try:
            b = int(limite)
        except ValueError:
            continue
        if b < 1 << 60:
            return round(b / (1024 * 1024), 1)
    return None


def workers_termica() -> int:
    """Hilos máximos de la fase térmica. En Cloud Run, uno por vCPU (cada imagen en
    vuelo lanza su `dji_irp`/libdirp, que SÍ consume CPU); fuera, el techo I/O de siempre.
    `ATOM_IO_WORKERS` manda en ambos casos."""
    if _en_cloud_run() and not int(os.environ.get("ATOM_IO_WORKERS", "0") or 0):
        return cpus_efectivas()
    return max_io_workers()


def max_io_workers() -> int:
    """
    Cuántos hilos usar para trabajo I/O-bound (leer EXIF, mover ficheros).

    Son hilos, no procesos: el tiempo se va esperando al disco o —en Cloud Run— a la
    red de gcsfuse, así que conviene tener bastantes más que núcleos para solapar
    latencias. `ATOM_IO_WORKERS` permite forzar el valor desde el entorno.
    """
    return int(os.environ.get("ATOM_IO_WORKERS", "0") or 0) or min(32, cpus_efectivas() * 4)


def arranque_io() -> int:
    """Con cuántos trabajadores ARRANCA una fase I/O-bound (hilos que esperan a
    un proceso externo, como la conversión térmica).

    No usa `workers_para_lote`: esa función dimensiona por RAM contando
    `MB_POR_WORKER` por trabajador porque piensa en PROCESOS que decodifican
    imágenes de 48 MP (la fase RGB). Un hilo que solo espera a `dji_irp` no
    ocupa esa memoria, así que ese cálculo deja la fase arrancando muy por
    debajo de lo que la máquina aguanta (medido: arranca en ~7 con techo 32).

    El doble de núcleos es el arranque habitual para trabajo I/O-bound: hay
    que solapar más esperas que núcleos, pero cada tarea lanza un proceso
    externo que SÍ consume CPU, así que no se arranca directamente en el techo
    de `max_io_workers`. A partir de ahí manda el `ControladorAdaptativo`, que
    sube o baja según el throughput real.
    """
    return max(1, min(max_io_workers(), cpus_efectivas() * 2))


def _memoria_disponible_mb():
    """
    RAM disponible en MB, o None si no se puede averiguar.

    `psutil` está en requirements, pero se importa aquí dentro y con red de seguridad a
    propósito: si en el ejecutable congelado no viajara, el pool tiene que seguir
    funcionando (limitado solo por CPU) en vez de tumbar el procesado entero.
    """
    try:
        import psutil

        disponible = psutil.virtual_memory().available / (1024 * 1024)
    except Exception:
        disponible = None
    # En un contenedor la RAM que cuenta es la del cgroup, no la del host.
    cgroup = memoria_cgroup_mb()
    if cgroup is not None:
        disponible = cgroup if disponible is None else min(disponible, cgroup)
    return disponible


def workers_para_lote(mb_por_worker: int = MB_POR_WORKER) -> int:
    """
    Cuántos procesos puede permitirse ESTA máquina, ahora mismo.

    El pool corre en el ordenador del usuario, no en un servidor: abrir un proceso por
    núcleo con imágenes de 48 MP dentro puede agotar la RAM de un portátil y llevarse por
    delante el procesado (o el resto de lo que tenga abierto). Se elige el menor de:

    - los núcleos utilizables, dejando `NUCLEOS_RESERVADOS` libres para que la interfaz
      siga respondiendo;
    - los que caben en la memoria disponible a razón de `mb_por_worker` cada uno.

    Nunca devuelve menos de 1: con la máquina al límite se procesa de uno en uno, que es
    exactamente lo que hacía la versión secuencial.

    Arguments:
    ---------
    - mb_por_worker - RAM que se le presupone a cada proceso. Súbelo en fases que abran
      imágenes más grandes, bájalo en las que solo muevan ficheros.
    """
    nucleos = cpus_efectivas()
    reservados = 0 if _en_cloud_run() else NUCLEOS_RESERVADOS
    limite = max(1, (nucleos or 1) - reservados)

    disponible = _memoria_disponible_mb()
    if disponible is not None and mb_por_worker > 0:
        limite = min(limite, int(disponible // mb_por_worker))

    return max(1, limite)


#: Segundos que se le conceden a un worker por item antes de dar el lote por colgado.
#: Rotar y subir un JPG de 48 MP son ~1-3 s; 120 s es un techo que el trabajo real no
#: roza nunca y que a la vez no deja un pool bloqueado corriendo indefinidamente.
SEGUNDOS_POR_ITEM = 120

#: Suelo del timeout del lote, para que un lote de dos imágenes no herede un margen ridículo.
TIMEOUT_MINIMO_LOTE = 300


def _contexto_multiproceso():
    """
    Contexto de multiprocessing con el que abrir el pool.

    `fork` (el default en Linux) copia el proceso entero, hilos NO incluidos pero SÍ sus
    locks: si en el instante del fork un hilo de fondo —los latidos de `RunReporter`, el
    QueueListener del logger— tenía tomado un lock de `logging`/`ssl`, el hijo lo hereda
    cerrado para siempre, porque el hilo que lo soltaría no existe ahí. El worker se queda
    bloqueado sin lanzar excepción y el pool no cierra jamás.

    `spawn` arranca el hijo limpio. Cuesta unos cientos de ms más por proceso, y es lo que
    la aplicación de escritorio ya usa en Windows, así que el código es compatible con él
    de fábrica (los `worker_fn` son funciones de módulo y los entrypoints tienen su guard
    `if __name__ == "__main__"`). `ATOM_MP_START` permite volver a `fork` si hiciera falta.
    """
    metodo = os.environ.get("ATOM_MP_START", "spawn")
    try:
        return multiprocessing.get_context(metodo)
    except ValueError:  # Método no soportado en esta plataforma.
        return multiprocessing.get_context()


def _matar_pool(executor) -> None:
    """
    Desmonta un pool que se ha quedado colgado, sin esperarlo.

    Salir del `with ProcessPoolExecutor` llama a `shutdown(wait=True)`, que hace `join()`
    de los hijos sin timeout: si uno está bloqueado, el cierre se cuelga igual que el lote.
    Aquí se cancela lo pendiente y se matan los procesos a mano para que el pipeline pueda
    seguir (o terminar con error) en vez de quedarse esperando.
    """
    # Los handles se recogen ANTES del shutdown: `ProcessPoolExecutor` pone `_processes`
    # a None al apagarse, y entonces ya no hay a quién matar.
    procesos = list((getattr(executor, "_processes", None) or {}).values())
    try:
        executor.shutdown(wait=False, cancel_futures=True)
    except Exception:
        pass
    for proc in procesos:
        try:
            proc.kill()
        except Exception:
            pass


def run_batch(items, worker_fn, worker_args_fn, on_progress=None, max_workers=None, mb_por_worker=MB_POR_WORKER):
    """
    Reparte `items` en un ProcessPoolExecutor, ejecutando worker_fn(*worker_args_fn(item)) para
    cada uno. Un item que lanza excepción NO tumba el lote: se captura, se registra, y se sigue
    con los demás. Llama a on_progress(pct) tras completar cada item.

    Arguments:
    ---------
    - items - lista de items a procesar.
    - worker_fn - función de módulo (picklable) a ejecutar en cada proceso worker.
    - worker_args_fn - función que, dado un item, devuelve la tupla de argumentos posicionales
      para worker_fn.
    - on_progress - callback opcional invocado con el porcentaje (0-100) tras cada item completado.
    - max_workers - número de procesos del pool. None (lo normal) lo decide
      `workers_para_lote` según los núcleos y la RAM libres de la máquina del usuario, en
      vez de dejar que ProcessPoolExecutor abra uno por núcleo.
    - mb_por_worker - RAM que se le presupone a cada proceso, para ese cálculo.

    Returns:
    --------
    dict con "results" (lista de resultados de los items exitosos) y "errors"
    (lista de tuplas (item, str(exception)) de los que fallaron).
    """
    results = []
    errors = []
    total = len(items)
    if total == 0:
        return {"results": results, "errors": errors}

    if max_workers is None:
        max_workers = workers_para_lote(mb_por_worker)
    max_workers = max(1, min(max_workers, total))  # Abrir más procesos que items no acelera nada.

    # Techo de tiempo para el lote entero. Sin él, un worker que no entrega su resultado
    # —muerto por el OOM del cgroup, o bloqueado en una escritura a gcsfuse que no vuelve—
    # deja `as_completed` esperando para siempre: el pipeline se queda mudo, sin excepción
    # ni log, y en Cloud Run eso son horas de Job facturadas sin hacer nada.
    tandas = math.ceil(total / max_workers)
    timeout_lote = max(TIMEOUT_MINIMO_LOTE, SEGUNDOS_POR_ITEM * tandas)

    current = 0
    colgado = False
    executor = ProcessPoolExecutor(max_workers=max_workers, mp_context=_contexto_multiproceso())
    try:
        future_to_item = {
            executor.submit(worker_fn, *worker_args_fn(item)): item for item in items
        }
        try:
            for future in as_completed(future_to_item, timeout=timeout_lote):
                item = future_to_item[future]
                current += 1
                try:
                    results.append(future.result())
                except Exception as exc:
                    errors.append((item, str(exc)))
                if on_progress is not None:
                    on_progress(safe_pct(current, total))
        except FuturesTimeoutError:
            # El lote se da por perdido, pero como error explícito y con nombres: los items
            # que no entregaron resultado se reportan como fallidos igual que cualquier otro
            # error, para que el pipeline siga su curso y quede escrito qué se quedó atrás.
            colgado = True
            for future, item in future_to_item.items():
                if not future.done():
                    errors.append((item, f"el worker no entregó resultado en {timeout_lote}s (lote colgado)"))
    finally:
        if colgado:
            _matar_pool(executor)
        else:
            executor.shutdown(wait=True)

    return {"results": results, "errors": errors}


# --- Giro del TIFF térmico: intención del front vs. default del backend -------
#
# El select de giro manda TRES bools mutuamente excluyentes dentro de
# `advanced`, y `run_task` los aplica con `replace(cfg, **coerced)`, así que
# PISAN el default de `_default_split_config` (rotate_auto=True).
#
# Problema (v3.4.4, log real de un usuario): los tres a false son IDÉNTICOS en dos
# escenarios opuestos — el usuario eligió «Sin giro», o el front es anterior a
# v3.4.3, donde `initialState` forzaba el índice 0 de todos los selects y
# mandaba los tres a false sin que nadie tocara nada. Desde el log no se podía
# decidir cuál era, y por tanto tampoco si el backend debía obedecer.
#
# `__tif_rot_mode` rompe el empate: es un SENTINEL de intención que solo manda
# el front nuevo. No es un ajuste y no existe en `SplitImagesConfig` (la
# coerción de `run_task` lo descarta por `k in hints`). Si no llega, la
# elección no es expresable y los flags de giro no se aplican.
TIF_ROTATION_INTENT_KEY = "__tif_rot_mode"
TIF_ROTATION_KEYS = (
    "convert_to_tiff_rotate_auto",
    "convert_to_tiff_rotate_90",
    "convert_to_tiff_rotate_minus_90",
)


def resolve_tif_rotation_intent(advanced):
    """
    Devuelve `(advanced_saneado, aviso_o_None)`.

    Si `advanced` trae flags de giro pero NO el sentinel, se eliminan los flags
    (el front no puede expresar intención -> manda el default del backend) y se
    devuelve el aviso para el log. Con sentinel, `advanced` se devuelve intacto.
    """
    if not advanced:
        return advanced, None
    if advanced.get(TIF_ROTATION_INTENT_KEY) is not None:
        return advanced, None
    if not any(k in advanced for k in TIF_ROTATION_KEYS):
        return advanced, None
    limpio = {k: v for k, v in advanced.items() if k not in TIF_ROTATION_KEYS}
    return limpio, ("Giro del TIFF: el front no manda __tif_rot_mode (build anterior "
                    "a v3.4.5); se ignoran sus flags de giro y se aplica el criterio "
                    "automático del backend.")


# Segmentos de nombre (separados por `_`, `-`, `.` o cambio camelCase) que delatan un
# secreto. Coincidencia por segmento COMPLETO: `keyframe`/`monkey` no se enmascaran.
_SEGMENTOS_SECRETOS_PARAMS = frozenset({
    "token", "password", "passwd", "pwd", "secret", "key", "apikey", "pin", "auth",
    "bearer", "cookie", "dsn", "credential", "credentials", "credencial", "credenciales",
    "authorization"})
_PARES_SECRETOS_PARAMS = (("api", "key"), ("access", "key"), ("private", "key"), ("client", "secret"))
_RE_CORTE_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_RE_CREDENCIAL_URL = re.compile(r"(?P<esq>[A-Za-z][A-Za-z0-9+.\-]*://)(?P<cred>[^/\s@]+)@")


def _clave_es_secreta(clave) -> bool:
    texto = _RE_CORTE_CAMEL.sub("_", str(clave))
    segs = [x for x in re.split(r"[_\-.\s]+", texto.lower()) if x]
    if any(x in _SEGMENTOS_SECRETOS_PARAMS for x in segs):
        return True
    return any(segs[i:i + 2] == list(par) for par in _PARES_SECRETOS_PARAMS
               for i in range(len(segs) - 1))


def _enmascarar_valor(v):
    if isinstance(v, dict):
        return {str(k): ("***" if _clave_es_secreta(k) else _enmascarar_valor(x))
                for k, x in v.items() if not isinstance(x, (bytes, bytearray))}
    if isinstance(v, (list, tuple, set, frozenset)):
        return [_enmascarar_valor(x) for x in v if not isinstance(x, (bytes, bytearray))]
    if isinstance(v, str):
        return _RE_CREDENCIAL_URL.sub(r"\g<esq>***@", v)
    return v


def enmascarar_params(d) -> dict:
    """Copia de `d` apta para telemetria/manifiesto/logs: claves con aspecto de secreto ->
    "***" (a cualquier profundidad, dicts y listas anidados), credenciales de URL
    (`user:pass@host`) -> `***@host` y sin valores binarios. Unica implementacion
    (app_webview y organize)."""
    return _enmascarar_valor(d or {})
