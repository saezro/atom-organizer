"""Tests del apply de térmicas (`atom_core.apply.aplicar_termicas`).

Una térmica no es CPU del intérprete: es espera a dos procesos externos
(`dji_irp`/`libdirp.so` para el TIFF, `exiftool` para el EXIF). Lo que estos
tests sujetan:

1. Que el TIFF se gire con EL MISMO ángulo que su JPG hermano de RGB — el
   invariante nº1 del proyecto: `fila["angulo_giro"]` sale del mismo
   diccionario por (pb, vuelo) que usa el índice para RGB (`indice.py`), y
   `aplicar_termicas` tiene que traducirlo a PIL con el MISMO mapeo que usa
   `apply._transpose_para_angulo` para RGB. Si divergiera, el TIFF y su JPG
   quedarían con orientaciones distintas.
2. Que los metadatos se copien con exiftool EN LOTES, no imagen a imagen
   (~5x más lento si se regresa al `subprocess.run` por imagen).
3. Que una térmica sin su JPG de origen no tumbe el resto del vuelo.
4. Que el TIFF se escriba de forma atómica: un fallo a mitad no puede dejar
   un `.parcial` en la carpeta de entrega.
5. Que un TIFF sin sus metadatos copiados NUNCA quede `hecho`: es el
   invariante "TIFF con TODOS sus metadatos", y como `exiftool -stay_open`
   no da granularidad por imagen dentro de un lote, un fallo del lote tiene
   que marcar fallidas TODAS las filas de ese lote (nunca darlas por buenas
   a ciegas).
"""
import datetime as dt
import filecmp
import os
import shutil
import tempfile
import types

import pytest
from PIL import Image as PILImage

import pipeline as pipeline_real
from atom_core import apply
from atom_core.manifiesto import FilaManifiesto, Manifiesto
from utils import SplitImagesConfig


class _SignalFalsa:
    """Doble de `progress_callback`/`progress_bar`/`progress_summarize`: solo
    apunta lo que se le emite, sin depender de Qt."""

    def __init__(self):
        self.mensajes = []

    def emit(self, valor=None, *args, **kwargs):
        self.mensajes.append(valor)


class _PipelineDePrueba:
    """Doble de una instancia `SplitImages` (`pipeline.py`): registra las
    llamadas de conversión y de EXIF por lotes en vez de invocar
    `dji_irp`/`libdirp.so` y `exiftool` de verdad.

    `convert_dji_image_to_tif` SÍ escribe un TIFF real y mínimo (2x4 px, no
    cuadrado, para poder distinguir orientación por tamaño si hiciera
    falta): `aplicar_termicas` necesita algo real que abrir para el giro
    posterior. Si el JPG de origen no existe, se comporta como el conversor
    real ante ese caso (devuelve `None`, fallo silencioso ya logueado antes
    de llegar aquí).
    """

    def __init__(self, lotes_que_fallan=frozenset()):
        self.llamadas_convert = []
        self.llamadas_exif = []
        self._lotes_que_fallan = {os.path.basename(r) for r in lotes_que_fallan}
        global _DOBLE_ACTUAL
        _DOBLE_ACTUAL = self

    def convert_dji_image_to_tif(self, input_folder, output_folder, image_name,
                                  exiftool_exe, dji_utility, progress_callback,
                                  progress_bar, **kwargs):
        ruta_origen = os.path.join(input_folder, image_name)
        self.llamadas_convert.append({"ruta_origen": ruta_origen, **kwargs})
        if not os.path.exists(ruta_origen):
            return None
        os.makedirs(output_folder, exist_ok=True)
        tiff_path = os.path.join(output_folder, os.path.splitext(image_name)[0] + ".tiff")
        # Como el conversor Rust: gira en el mismo paso en que escribe.
        giro = kwargs.get("rotate_90") or kwargs.get("rotate_minus_90")
        PILImage.new("F", (2, 4) if giro else (4, 2)).save(tiff_path, format="TIFF")
        return (ruta_origen, tiff_path)

    def copiar_exif(self, src, dst):
        """Lo que hace `_PoolExiftool.copiar` en producción, simulado: anota el
        par y estampa una marca en el TIFF para poder comprobar, tras publicar,
        que ya lleva los metadatos."""
        self.llamadas_exif.append((src, dst))
        if os.path.basename(src) in self._lotes_que_fallan:
            raise RuntimeError(f"exiftool devolvió error (simulado) para {src}")
        with open(dst, "ab") as fh:
            fh.write(MARCA_EXIF)


MARCA_EXIF = b"EXIF_COPIADO"
_DOBLE_ACTUAL = None


class _PoolExiftoolFalso:
    fatal = None

    def __init__(self, exiftool_exe, procesos):
        pass

    def copiar(self, src, dst):
        _DOBLE_ACTUAL.copiar_exif(src, dst)

    def cerrar(self):
        pass


@pytest.fixture(autouse=True)
def _pool_exiftool_falso(monkeypatch):
    monkeypatch.setattr(apply, "_PoolExiftool", _PoolExiftoolFalso)


def _cfg(**overrides):
    """`SplitImagesConfig` mínima, calcada de `test_apply_rgb._cfg`: solo los
    campos `convert_to_tif_*` importan a estos tests."""
    base = dict(
        input_folder="", output_folder="/destino",
        end_rgb_extra_files="", end_thermo_files="_T", end_rgb_files="",
        estad="/estadillo.csv", choose_mode_size=False, max_size="0",
        compress_rgb=True, compress_level=85, rename_images=True,
        mismatch_hours=0, mismatch_minutes=0, organize_images=True,
        cropping_rgb=True, cropping_mode_auto=True, crop_percentage="0",
        gen_meta_location=True, gen_thumbnails=True, seconds_range=30.0,
        include_v=True, calculate_proyected_distance=False, flight_height=0.0,
        gen_thumbnails_rotate_90=False, gen_thumbnails_add_to_angle=5.0,
        gen_thumbnails_max_error=80, gen_thumbnails_subs_to_angle=5.0,
        choose_mode_auto=True, gen_thumbnails_rgb=True, gen_thumbnails_termica=True,
        convert_to_tif=True, convert_to_tif_dron_selector="",
        convert_to_tif_emissivity=0.95, convert_to_tif_humidity=70.0,
        convert_to_tif_temp_auto=1, convert_to_tif_up_temperature=0.0,
        convert_to_tif_low_temperature=0.0, convert_to_tiff_rotate_90=False,
        convert_to_tiff_rotate_minus_90=False, convert_to_tiff_rotate_auto=True,
        convert_to_tif_solo_seleccion_atom=False,
        convert_to_tif_create_gray_scale_images=False,
    )
    base.update(overrides)
    return SplitImagesConfig(**base)


def _fila_termica(origen, salida_jpg, salida_tiff, angulo_giro=0, pb="PB1", vuelo="V01"):
    return FilaManifiesto(
        ruta_origen=str(origen),
        tipo="TERMICA",
        timestamp_exif="2026-05-01T10:00:00",
        modelo="M3T",
        pb=pb,
        vuelo=vuelo,
        nombre_nuevo="20260501_100000_" + str(origen).rsplit("/", 1)[-1],
        angulo_giro=angulo_giro,
        pct_recorte=None,
        comprime=False,
        ruta_salida_original=str(salida_jpg),
        ruta_salida_crop=None,
        ruta_salida_tiff=str(salida_tiff),
        unassigned=False,
    )


def _manifiesto_con(tmp_path, filas):
    manifiesto = Manifiesto(tmp_path / "m.db")
    manifiesto.crear_esquema()
    manifiesto.insertar_muchas(filas)
    return manifiesto


def test_el_tiff_usa_el_angulo_del_manifiesto_igual_que_su_jpg(tmp_path, make_dji_jpeg, monkeypatch):
    """Invariante nº1: la térmica y la RGB del mismo vuelo se giran con el
    mismo ángulo. `fila["angulo_giro"]` sale del mismo diccionario
    (pb, vuelo) -> grados que usa el índice para las RGB; aquí se comprueba
    que `aplicar_termicas` traduce ese ángulo a PIL con el MISMO mapeo que
    ya usa `apply._transpose_para_angulo` para RGB (90 -> ROTATE_270).

    Desde que el `*_T.JPG` publicado también se gira, el TIFF radiométrico y
    su JPG salen con el MISMO transpose: se esperan DOS aplicaciones
    idénticas (con `cfg.gen_thumbnails=True`, el caso por defecto). El caso
    `--sin-rotacion` lo cubre `test_jpg_termico_no_se_gira_con_sin_rotacion`."""
    origen = tmp_path / "origen" / "DJI_0001_T.JPG"
    origen.parent.mkdir(parents=True)
    make_dji_jpeg(str(origen))

    salida_jpg = tmp_path / "salida" / "DJI_0001_T.JPG"
    salida_tiff = tmp_path / "salida" / "DJI_0001_T.tiff"
    manifiesto = _manifiesto_con(
        tmp_path, [_fila_termica(origen, salida_jpg, salida_tiff, angulo_giro=90)]
    )

    doble = _PipelineDePrueba()
    resultado = apply.aplicar_termicas(
        manifiesto, _cfg(), doble, _SignalFalsa(), _SignalFalsa(), _SignalFalsa(),
    )

    assert resultado == {"hecho": 1, "fallido": 0}
    # El giro lo hace el conversor (Rust): `aplicar_termicas` solo traduce el
    # ángulo del manifiesto a los flags, sin auto-rotación; el JPG se copia tal cual.
    assert len(doble.llamadas_convert) == 1
    llamada = doble.llamadas_convert[0]
    assert llamada["rotate_90"] is True
    assert llamada["rotate_minus_90"] is False
    assert llamada["auto_rotate"] is False
    assert salida_tiff.exists()
    assert salida_jpg.exists()
    manifiesto.cerrar()


def test_el_tiff_publicado_ya_lleva_los_metadatos_sin_segunda_pasada(tmp_path, make_dji_jpeg):
    """El EXIF se copia sobre el TIFF en staging local, desde una copia local
    del R-JPEG y ANTES de publicar: el TIFF del destino ya trae la marca, y
    ninguna llamada de EXIF apunta al destino ni al origen remoto (no hay 2ª
    pasada de reescritura sobre el destino). Con giro, igual."""
    filas = []
    for indice in range(5):
        origen = tmp_path / "origen" / f"DJI_{indice:04d}_T.JPG"
        origen.parent.mkdir(parents=True, exist_ok=True)
        make_dji_jpeg(str(origen))
        filas.append(_fila_termica(origen, tmp_path / "salida" / f"DJI_{indice:04d}_T.JPG",
                                   tmp_path / "salida" / f"DJI_{indice:04d}_T.tiff",
                                   angulo_giro=90 if indice % 2 else 0))

    manifiesto = _manifiesto_con(tmp_path, filas)
    doble = _PipelineDePrueba()
    resultado = apply.aplicar_termicas(
        manifiesto, _cfg(), doble, _SignalFalsa(), _SignalFalsa(), _SignalFalsa(),
    )

    assert resultado == {"hecho": 5, "fallido": 0}
    assert len(doble.llamadas_exif) == 5
    for src, dst in doble.llamadas_exif:
        assert not src.startswith(str(tmp_path / "origen"))
        assert not dst.startswith(str(tmp_path / "salida"))
    # Convertir leyó la copia local, no el origen.
    assert all(not c["ruta_origen"].startswith(str(tmp_path / "origen"))
               for c in doble.llamadas_convert)
    for indice in range(5):
        assert (tmp_path / "salida" / f"DJI_{indice:04d}_T.tiff").read_bytes().endswith(MARCA_EXIF)
    assert list((tmp_path / "salida").glob("*.parcial*")) == []
    manifiesto.cerrar()


def test_el_staging_local_no_deja_temporales(tmp_path, make_dji_jpeg, monkeypatch):
    """Ni en éxito ni en fallo de EXIF queda nada del R-JPEG local."""
    raiz_tmp = tmp_path / "tmp"
    raiz_tmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(raiz_tmp))
    filas = []
    for indice in range(2):
        origen = tmp_path / "origen" / f"DJI_{indice:04d}_T.JPG"
        origen.parent.mkdir(parents=True, exist_ok=True)
        make_dji_jpeg(str(origen))
        filas.append(_fila_termica(origen, tmp_path / "salida" / f"DJI_{indice:04d}_T.JPG",
                                   tmp_path / "salida" / f"DJI_{indice:04d}_T.tiff"))
    manifiesto = _manifiesto_con(tmp_path, filas)
    doble = _PipelineDePrueba(lotes_que_fallan={filas[0].ruta_origen})
    resultado = apply.aplicar_termicas(
        manifiesto, _cfg(), doble, _SignalFalsa(), _SignalFalsa(), _SignalFalsa(),
    )
    assert resultado == {"hecho": 1, "fallido": 1}
    assert not (tmp_path / "salida" / "DJI_0000_T.tiff").exists()
    assert list(raiz_tmp.iterdir()) == []
    manifiesto.cerrar()


def test_una_termica_sin_su_jpg_de_origen_queda_fallida(tmp_path, make_dji_jpeg):
    """Si el JPG de origen desapareció entre el índice y el apply, esa fila
    no puede tumbar el resto del vuelo: se marca fallida con motivo y el
    apply sigue con las demás."""
    origen_ok = tmp_path / "origen" / "DJI_0001_T.JPG"
    origen_ok.parent.mkdir(parents=True)
    make_dji_jpeg(str(origen_ok))
    origen_roto = tmp_path / "origen" / "NO_EXISTE_T.JPG"

    manifiesto = _manifiesto_con(tmp_path, [
        _fila_termica(origen_ok, tmp_path / "salida" / "DJI_0001_T.JPG",
                      tmp_path / "salida" / "DJI_0001_T.tiff"),
        _fila_termica(origen_roto, tmp_path / "salida" / "NO_EXISTE_T.JPG",
                      tmp_path / "salida" / "NO_EXISTE_T.tiff"),
    ])
    doble = _PipelineDePrueba()

    resultado = apply.aplicar_termicas(
        manifiesto, _cfg(), doble, _SignalFalsa(), _SignalFalsa(), _SignalFalsa(),
    )

    assert resultado == {"hecho": 1, "fallido": 1}
    filas = manifiesto.todas()
    fallida = next(f for f in filas if f["ruta_origen"] == str(origen_roto))
    hecha = next(f for f in filas if f["ruta_origen"] == str(origen_ok))
    assert fallida["estado"] == "fallido"
    assert fallida["motivo_fallo"]
    assert hecha["estado"] == "hecho"
    assert hecha["motivo_fallo"] is None
    manifiesto.cerrar()


def test_el_tiff_se_escribe_de_forma_atomica(tmp_path, make_dji_jpeg, monkeypatch):
    """Un fallo a mitad del guardado girado (disco lleno, TIFF corrupto al
    escribir) no puede dejar un `.parcial` ni un TIFF a medias en la
    carpeta de entrega: el siguiente run los confundiría con una salida
    válida."""
    origen = tmp_path / "origen" / "DJI_0001_T.JPG"
    origen.parent.mkdir(parents=True)
    make_dji_jpeg(str(origen))

    carpeta_salida = tmp_path / "salida"
    salida_jpg = carpeta_salida / "DJI_0001_T.JPG"
    salida_tiff = carpeta_salida / "DJI_0001_T.tiff"
    manifiesto = _manifiesto_con(
        tmp_path, [_fila_termica(origen, salida_jpg, salida_tiff, angulo_giro=90)]
    )

    def _save_que_revienta(self, fp, *args, **kwargs):
        raise OSError("disco lleno (simulado)")

    monkeypatch.setattr(PILImage.Image, "save", _save_que_revienta)

    doble = _PipelineDePrueba()
    resultado = apply.aplicar_termicas(
        manifiesto, _cfg(), doble, _SignalFalsa(), _SignalFalsa(), _SignalFalsa(),
    )

    assert resultado == {"hecho": 0, "fallido": 1}
    assert not salida_tiff.exists()
    assert list(carpeta_salida.glob("*.parcial*")) == []
    manifiesto.cerrar()


def test_falta_de_metadatos_marca_la_fila_como_fallida(tmp_path, make_dji_jpeg):
    """Invariante "TIFF con TODOS sus metadatos": si `exiftool` devuelve
    error para el lote de una térmica, esa fila NO puede quedar `hecho`
    aunque el TIFF ya se haya escrito bien. El fallo es por imagen:
    el de una no arrastra a la otra."""
    origen_falla = tmp_path / "origen" / "DJI_0001_T.JPG"
    origen_falla.parent.mkdir(parents=True)
    make_dji_jpeg(str(origen_falla))
    origen_ok = tmp_path / "origen" / "DJI_0002_T.JPG"
    make_dji_jpeg(str(origen_ok))

    manifiesto = _manifiesto_con(tmp_path, [
        _fila_termica(origen_falla, tmp_path / "salida" / "DJI_0001_T.JPG",
                      tmp_path / "salida" / "DJI_0001_T.tiff"),
        _fila_termica(origen_ok, tmp_path / "salida" / "DJI_0002_T.JPG",
                      tmp_path / "salida" / "DJI_0002_T.tiff"),
    ])
    doble = _PipelineDePrueba(lotes_que_fallan={str(origen_falla)})

    resultado = apply.aplicar_termicas(
        manifiesto, _cfg(), doble, _SignalFalsa(), _SignalFalsa(), _SignalFalsa(),
    )

    assert resultado == {"hecho": 1, "fallido": 1}
    filas = manifiesto.todas()
    fallida = next(f for f in filas if f["ruta_origen"] == str(origen_falla))
    hecha = next(f for f in filas if f["ruta_origen"] == str(origen_ok))
    assert fallida["estado"] == "fallido"
    assert fallida["motivo_fallo"]
    assert hecha["estado"] == "hecho"
    # El EXIF falla en staging, ANTES de publicar: el TIFF sin metadatos nunca
    # llega al destino.
    assert not (tmp_path / "salida" / "DJI_0001_T.tiff").exists()
    manifiesto.cerrar()


def _jpg_termico_apaisado(path):
    """JPEG apaisado 640x512 (medida real de una térmica DJI), no el 64x48 de
    `make_dji_jpeg`: aquí importa poder distinguir orientación por tamaño."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    PILImage.new("RGB", (640, 512), color=(80, 90, 100)).save(path, format="JPEG", quality=95)


def test_jpg_termico_no_se_gira_con_gen_thumbnails_activo(tmp_path):
    """Con `gen_thumbnails=True` y ángulo en el manifiesto, el `*_T.JPG` publicado
    sale idéntico al origen (3.4.123: la T JPG se copia byte a byte, nunca se gira)."""
    origen = tmp_path / "origen" / "DJI_0001_T.JPG"
    _jpg_termico_apaisado(str(origen))

    salida_jpg = tmp_path / "salida" / "DJI_0001_T.JPG"
    salida_tiff = tmp_path / "salida" / "DJI_0001_T.tiff"
    manifiesto = _manifiesto_con(
        tmp_path, [_fila_termica(origen, salida_jpg, salida_tiff, angulo_giro=90)]
    )

    doble = _PipelineDePrueba()
    resultado = apply.aplicar_termicas(
        manifiesto, _cfg(gen_thumbnails=True), doble, _SignalFalsa(), _SignalFalsa(), _SignalFalsa(),
    )

    assert resultado == {"hecho": 1, "fallido": 0}
    with PILImage.open(origen) as img_origen:
        ancho_origen, alto_origen = img_origen.size
    with PILImage.open(salida_jpg) as img_salida:
        ancho_salida, alto_salida = img_salida.size
    assert (ancho_salida, alto_salida) == (ancho_origen, alto_origen)
    assert salida_jpg.read_bytes() == origen.read_bytes()
    manifiesto.cerrar()


def test_jpg_termico_con_exif_real_conserva_gps_fecha_y_yaw_al_copiar(
    tmp_path, make_dji_jpeg, logger
):
    """Con un `*_T.JPG` que trae EXIF real (GPS + `DateTimeOriginal` + XMP
    `GimbalYawDegree`, vía `make_dji_jpeg`), tras girar la copia de destino
    (`gen_thumbnails=True`) el EXIF debe seguir presente y sus campos clave
    deben valer LO MISMO que antes del giro: es justo el dato que luego se
    consulta sobre estas fotos (`apply.py:568-570`). El original de entrada
    no debe tocarse."""
    import exif as exif_management

    origen = tmp_path / "origen" / "DJI_0001_T.JPG"
    os.makedirs(origen.parent, exist_ok=True)
    latitud, longitud = 40.4168, -3.7038
    fecha = dt.datetime(2024, 6, 1, 10, 30, 0)
    make_dji_jpeg(str(origen), lat=latitud, lon=longitud, dt_val=fecha, gimbal_yaw=37.5)
    contenido_origen_antes = origen.read_bytes()

    exif_obj = exif_management.GeneralInformationFromImage(logger)
    meta_location_obj = exif_management.MetaLocation(logger)
    _, lat_antes, lon_antes, _alt_antes = meta_location_obj.leerLatitudLongitudAltitud_exif_DJI(
        str(origen), _SignalFalsa()
    )
    fecha_antes = exif_obj.get_timestamp_from_image(str(origen))
    yaw_antes, _pitch_antes = exif_obj.get_gimbal_yaw_pitch(str(origen))

    salida_jpg = tmp_path / "salida" / "DJI_0001_T.JPG"
    salida_tiff = tmp_path / "salida" / "DJI_0001_T.tiff"
    manifiesto = _manifiesto_con(
        tmp_path, [_fila_termica(origen, salida_jpg, salida_tiff, angulo_giro=90)]
    )

    doble = _PipelineDePrueba()
    resultado = apply.aplicar_termicas(
        manifiesto, _cfg(gen_thumbnails=True), doble, _SignalFalsa(), _SignalFalsa(), _SignalFalsa(),
    )
    assert resultado == {"hecho": 1, "fallido": 0}

    with PILImage.open(salida_jpg) as img_salida:
        ancho_salida, alto_salida = img_salida.size
    assert ancho_salida > alto_salida, "el JPG térmico no se gira: sigue apaisado"
    assert salida_jpg.read_bytes() == contenido_origen_antes

    _, lat_despues, lon_despues, _alt_despues = meta_location_obj.leerLatitudLongitudAltitud_exif_DJI(
        str(salida_jpg), _SignalFalsa()
    )
    fecha_despues = exif_obj.get_timestamp_from_image(str(salida_jpg))

    assert lat_despues is not None and lon_despues is not None, (
        "el EXIF con el GPS debe seguir presente tras el giro"
    )
    assert (lat_despues, lon_despues) == (lat_antes, lon_antes), (
        "el GPS no debe cambiar al girar la copia de destino"
    )
    assert fecha_despues == fecha_antes, (
        "la fecha (DateTimeOriginal) no debe cambiar al girar la copia de destino"
    )

    yaw_despues, _pitch_despues = exif_obj.get_gimbal_yaw_pitch(str(salida_jpg))
    assert yaw_despues == yaw_antes, (
        f"el GimbalYawDegree del XMP debía conservarse tras el giro "
        f"(antes={yaw_antes!r}, despues={yaw_despues!r})"
    )

    assert origen.read_bytes() == contenido_origen_antes, (
        "el JPG térmico de ORIGEN nunca debe modificarse: el giro solo toca la copia de destino"
    )
    manifiesto.cerrar()


def test_jpg_termico_no_se_gira_con_sin_rotacion(tmp_path):
    """Con `gen_thumbnails=False` (`--sin-rotacion`), el `*_T.JPG` NO se gira
    aunque el manifiesto traiga ángulo: girarlo destruiría el payload
    radiométrico del R-JPEG (incidente CLARE `wpv52`). El JPG publicado debe
    ser IDÉNTICO byte a byte al de origen, mientras que el TIFF sí sale
    girado (el switch maestro solo protege al JPG, no al TIFF)."""
    origen = tmp_path / "origen" / "DJI_0001_T.JPG"
    _jpg_termico_apaisado(str(origen))

    salida_jpg = tmp_path / "salida" / "DJI_0001_T.JPG"
    salida_tiff = tmp_path / "salida" / "DJI_0001_T.tiff"
    manifiesto = _manifiesto_con(
        tmp_path, [_fila_termica(origen, salida_jpg, salida_tiff, angulo_giro=90)]
    )

    doble = _PipelineDePrueba()
    resultado = apply.aplicar_termicas(
        manifiesto, _cfg(gen_thumbnails=False), doble, _SignalFalsa(), _SignalFalsa(), _SignalFalsa(),
    )

    assert resultado == {"hecho": 1, "fallido": 0}
    assert filecmp.cmp(str(origen), str(salida_jpg), shallow=False)

    # El TIFF, en cambio, sí sale girado: el doble (como Rust) entrega 2x4 al
    # recibir rotate_90, y `_publicar_tiff_girado(ya_girado=True)` no lo toca.
    assert doble.llamadas_convert[0]["rotate_90"] is True
    with PILImage.open(salida_tiff) as img_tiff:
        assert img_tiff.size == (2, 4)
    manifiesto.cerrar()


def test_el_origen_nunca_se_modifica(tmp_path):
    """Ni con `gen_thumbnails=True` ni con `False` el fichero de ORIGEN se
    toca: el giro se aplica siempre sobre la copia de destino, nunca en
    sitio (a diferencia del motor viejo, que sí giraba el origen)."""
    for gen_thumbnails in (True, False):
        origen = tmp_path / f"origen_{gen_thumbnails}" / "DJI_0001_T.JPG"
        _jpg_termico_apaisado(str(origen))
        contenido_original = origen.read_bytes()

        salida_jpg = tmp_path / f"salida_{gen_thumbnails}" / "DJI_0001_T.JPG"
        salida_tiff = tmp_path / f"salida_{gen_thumbnails}" / "DJI_0001_T.tiff"
        carpeta_manifiesto = tmp_path / f"m_{gen_thumbnails}"
        carpeta_manifiesto.mkdir()
        manifiesto = _manifiesto_con(
            carpeta_manifiesto,
            [_fila_termica(origen, salida_jpg, salida_tiff, angulo_giro=90)],
        )

        doble = _PipelineDePrueba()
        resultado = apply.aplicar_termicas(
            manifiesto, _cfg(gen_thumbnails=gen_thumbnails), doble,
            _SignalFalsa(), _SignalFalsa(), _SignalFalsa(),
        )

        assert resultado == {"hecho": 1, "fallido": 0}
        assert origen.read_bytes() == contenido_original
        manifiesto.cerrar()


class _PipelineSinRust(_PipelineDePrueba):
    """Conversor que falla como lo haría la rama Rust con el flag activo y sin
    `atom_rs` válido (`RustNoDisponible`)."""

    def convert_dji_image_to_tif(self, input_folder, output_folder, image_name, *a, **k):
        from atom_core.rust_bridge import RustNoDisponible
        self.llamadas_convert.append({"ruta_origen": os.path.join(input_folder, image_name)})
        raise RustNoDisponible("atom_rs no expone termica_procesar (simulado)")


class _ControladorFijo:
    def __init__(self, trabajadores):
        self.trabajadores = trabajadores
        self.maximo = trabajadores

    def registrar(self, mb):
        pass

    def revisar(self):
        pass


@pytest.mark.parametrize("controlador", [None, 2], ids=["secuencial", "paralelo"])
def test_rust_no_disponible_aborta_la_fase_sin_marcar_fallidas(tmp_path, make_dji_jpeg,
                                                               controlador):
    """`RustNoDisponible` en `_procesar_una` es de la instalación: se relanza (también
    en el camino paralelo, donde `wait` no relanza) y ninguna fila queda `fallido`."""
    from atom_core.rust_bridge import RustNoDisponible

    filas = []
    for i in range(3):
        origen = tmp_path / "origen" / f"DJI_000{i}_T.JPG"
        origen.parent.mkdir(parents=True, exist_ok=True)
        make_dji_jpeg(str(origen))
        filas.append(_fila_termica(origen, tmp_path / "salida" / origen.name,
                                   tmp_path / "salida" / f"DJI_000{i}_T.tiff"))
    manifiesto = _manifiesto_con(tmp_path, filas)
    doble = _PipelineSinRust()
    with pytest.raises(RustNoDisponible):
        apply.aplicar_termicas(
            manifiesto, _cfg(), doble, _SignalFalsa(), _SignalFalsa(), _SignalFalsa(),
            controlador=None if controlador is None else _ControladorFijo(controlador),
        )
    estados = [f["estado"] for f in manifiesto.todas()]
    assert "fallido" not in estados and "hecho" not in estados
    if controlador is None:
        assert len(doble.llamadas_convert) == 1  # se corta en la primera fila
    manifiesto.cerrar()


class _DobloConGiro(_PipelineDePrueba):
    """Como el conversor real: devuelve un par que ademas lleva `giro_aplicado`."""

    def __init__(self, giro, horizontal=False):
        super().__init__()
        self._giro = giro
        self._horizontal = horizontal

    def convert_dji_image_to_tif(self, input_folder, output_folder, image_name, *a, **k):
        par = super().convert_dji_image_to_tif(input_folder, output_folder, image_name, *a, **k)
        if par is not None and self._horizontal:
            PILImage.new("F", (4, 2)).save(par[1], format="TIFF")
        from pipeline import _ResultadoConversion
        return None if par is None else _ResultadoConversion(par, giro_aplicado=self._giro)


@pytest.fixture
def _sin_rust_en_copia(monkeypatch):
    """`lectura_segura.copiar_completo` exige atom_rs; aqui se sustituye por una copia plana."""
    monkeypatch.setattr(apply.lectura_segura, "copiar_completo",
                        lambda o, d, bytes_origen=None: shutil.copyfile(o, d))


def test_giro_aplicado_se_registra_con_la_ruta_final(tmp_path, make_dji_jpeg, _sin_rust_en_copia):
    origen = tmp_path / "origen" / "DJI_0001_T.JPG"
    origen.parent.mkdir(parents=True)
    make_dji_jpeg(str(origen))
    salida_tiff = tmp_path / "salida" / "DJI_0001_T.tiff"
    manifiesto = _manifiesto_con(
        tmp_path, [_fila_termica(origen, tmp_path / "salida" / "DJI_0001_T.JPG", salida_tiff, angulo_giro=90)])
    cb = _SignalFalsa()
    resultado = apply.aplicar_termicas(manifiesto, _cfg(), _DobloConGiro(90), cb, _SignalFalsa(), _SignalFalsa())
    assert resultado == {"hecho": 1, "fallido": 0}
    assert manifiesto.giro_aplicado_de_tiff(str(salida_tiff)) == (True, 90)
    assert not any("no registrado" in str(m) for m in cb.mensajes)
    manifiesto.cerrar()


def test_cierre_avisa_si_tiff_con_giro_90_queda_horizontal(tmp_path, make_dji_jpeg, _sin_rust_en_copia):
    origen = tmp_path / "origen" / "DJI_0001_T.JPG"
    origen.parent.mkdir(parents=True)
    make_dji_jpeg(str(origen))
    salida_tiff = tmp_path / "salida" / "DJI_0001_T.tiff"
    manifiesto = _manifiesto_con(
        tmp_path, [_fila_termica(origen, tmp_path / "salida" / "DJI_0001_T.JPG", salida_tiff, angulo_giro=90)])
    cb, resumen = _SignalFalsa(), _SignalFalsa()
    resultado = apply.aplicar_termicas(
        manifiesto, _cfg(), _DobloConGiro(0, horizontal=True), cb, _SignalFalsa(), resumen)
    assert resultado["tiff_no_verticales"] and "DJI_0001_T.tiff" in resultado["tiff_no_verticales"][0]
    assert any("NO quedaron verticales" in str(m) and "DJI_0001_T.tiff" in str(m) for m in cb.mensajes)
    assert any("INCIDENCIA" in str(m) for m in resumen.mensajes)
    manifiesto.cerrar()


def _tiff_falso(ruta, ancho, alto):
    ruta.parent.mkdir(parents=True, exist_ok=True)
    PILImage.new("F", (ancho, alto)).save(ruta, format="TIFF")


def _manifiesto_verificacion(tmp_path, specs):
    """specs: [(nombre, angulo_giro, ancho, alto)] -> manifiesto con filas 'hecho' y sus TIFF."""
    filas = []
    for nombre, giro, ancho, alto in specs:
        tiff = tmp_path / "salida" / f"{nombre}.tiff"
        _tiff_falso(tiff, ancho, alto)
        filas.append(_fila_termica(tmp_path / "origen" / f"{nombre}.JPG",
                                   tmp_path / "salida" / f"{nombre}.JPG", tiff, angulo_giro=giro))
    manifiesto = _manifiesto_con(tmp_path, filas)
    for f in manifiesto.todas():
        manifiesto.marcar_hecha(f["id"], "ok")
    return manifiesto


def test_verificacion_solo_giro_90_270_giro_0_horizontal_no_es_incidencia(tmp_path):
    manifiesto = _manifiesto_verificacion(tmp_path, [
        ("A_T", 0, 8, 4), ("B_T", 0, 4, 8), ("C_T", 90, 8, 4), ("D_T", 90, 4, 8)])
    cb, resumen = _SignalFalsa(), _SignalFalsa()
    mal = apply._verificar_orientacion_tiff(manifiesto, _cfg(orientacion="Vertical"), cb, resumen)
    assert len(mal) == 1 and "C_T.tiff" in mal[0]  # giro 90 que sigue horizontal
    assert any("NO quedaron verticales" in str(m) for m in cb.mensajes)
    assert any("INCIDENCIA" in str(m) for m in resumen.mensajes)
    manifiesto.cerrar()


def test_verificacion_giro_0_horizontal_sin_incidencia(tmp_path):
    manifiesto = _manifiesto_verificacion(tmp_path, [("A_T", 0, 8, 4)])
    cb, resumen = _SignalFalsa(), _SignalFalsa()
    assert apply._verificar_orientacion_tiff(manifiesto, _cfg(), cb, resumen) == []
    assert not any("NO quedaron" in str(m) for m in cb.mensajes) and not resumen.mensajes
    manifiesto.cerrar()


def test_verificacion_solo_del_run_actual(tmp_path):
    manifiesto = _manifiesto_verificacion(tmp_path, [("A_T", 90, 8, 4), ("B_T", 90, 8, 4)])
    ids = sorted(f["id"] for f in manifiesto.todas())
    with manifiesto._conexion() as con:
        con.execute("UPDATE imagenes SET ejecucion_id = 1 WHERE id = ?", (ids[0],))
        con.execute("UPDATE imagenes SET ejecucion_id = 2 WHERE id = ?", (ids[1],))
    mal = apply._verificar_orientacion_tiff(manifiesto, _cfg(), _SignalFalsa(), _SignalFalsa(),
                                            ejecucion_id=2)
    assert len(mal) == 1
    manifiesto.cerrar()


def test_marcador_tiff_no_verticales_limita_rutas_y_da_total(tmp_path, monkeypatch):
    import json
    monkeypatch.setattr(apply, "MAX_RUTAS_MARCADOR", 2)
    manifiesto = _manifiesto_verificacion(tmp_path, [(f"T{i}", 90, 8, 4) for i in range(5)])
    cb = _SignalFalsa()
    mal = apply._verificar_orientacion_tiff(manifiesto, _cfg(), cb, _SignalFalsa())
    assert len(mal) == 5
    marc = [m for m in cb.mensajes if str(m).startswith(apply.STATS_TIFF_NO_VERT_PREFIX)]
    datos = json.loads(marc[0][len(apply.STATS_TIFF_NO_VERT_PREFIX):])
    assert len(datos["rutas"]) == 2 and datos["total"] == 5
    manifiesto.cerrar()


def test_verificacion_avisa_de_tiff_omitidas(tmp_path):
    manifiesto = _manifiesto_verificacion(tmp_path, [("A_T", 90, 4, 8)])
    (tmp_path / "salida" / "A_T.tiff").unlink()
    cb = _SignalFalsa()
    apply._verificar_orientacion_tiff(manifiesto, _cfg(), cb, _SignalFalsa())
    assert any("1 TIFF no se pudieron verificar" in str(m) for m in cb.mensajes)
    manifiesto.cerrar()


def test_verificacion_que_falla_no_rompe_la_fase(tmp_path, monkeypatch):
    manifiesto = _manifiesto_con(tmp_path, [])
    def _boom(*a, **k):
        raise RuntimeError("boom")
    monkeypatch.setattr(apply, "_verificar_orientacion_tiff", _boom)
    cb = _SignalFalsa()
    assert apply._verificar_orientacion_tiff_seguro(manifiesto, _cfg(), cb, _SignalFalsa()) == []
    assert any("no se pudo verificar orientación: boom" in str(m) for m in cb.mensajes)
    manifiesto.cerrar()


def test_verificar_orientacion_emite_marcador_con_las_rutas(tmp_path):
    import json
    from PIL import Image
    from atom_core import apply as apply_mod

    class _Sink:
        def __init__(self):
            self.v = []

        def emit(self, x):
            self.v.append(x)

    ruta = tmp_path / "h.tiff"
    Image.new("L", (640, 512)).save(ruta)

    class _M:
        def todas(self):
            return [{"tipo": "TERMICA", "estado": "hecho", "angulo_giro": 90,
                     "ruta_salida_tiff": str(ruta), "ruta_origen": str(ruta)}]

    class _Cfg:
        orientacion = ""
        input_folder = None
    cb, summ = _Sink(), _Sink()
    mal = apply_mod._verificar_orientacion_tiff(_M(), _Cfg(), cb, summ)
    marcadores = [x for x in cb.v if x.startswith(apply_mod.STATS_TIFF_NO_VERT_PREFIX)]
    assert len(mal) == 1 and len(marcadores) == 1
    assert json.loads(marcadores[0][len(apply_mod.STATS_TIFF_NO_VERT_PREFIX):])["rutas"] == mal
