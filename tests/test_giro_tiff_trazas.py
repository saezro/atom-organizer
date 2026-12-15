"""Rastro de giro: columnas del manifiesto (migracion idempotente) y bloqueo del
doble giro de la herramienta manual «Girar TIFF» (`GenStructFolder.rotate_tiff_image`)."""
import json
import os
import sqlite3

import numpy as np
from PIL import Image

from atom_core.manifiesto import Manifiesto
from pipeline import GenStructFolder


class _Cb:
    def __init__(self):
        self.msgs = []

    def emit(self, *a, **k):
        self.msgs.append(a[0] if a else "")


def _crear_manifiesto(raiz):
    carpeta = raiz / ".organizado"
    carpeta.mkdir(parents=True, exist_ok=True)
    m = Manifiesto(carpeta / "manifiesto.db")
    m.crear_esquema()
    return m


def _fila_tiff(m, ruta_tiff, giro=None):
    con = m._conexion()
    with con:
        con.execute(
            "INSERT INTO imagenes (ruta_origen, clave, tipo, ruta_salida_original, ruta_salida_tiff, giro_aplicado) "
            "VALUES (?, ?, 'TERMICA', 'x', ?, ?)", (ruta_tiff + ".jpg", ruta_tiff, ruta_tiff, giro))


def _tiff(ruta, ancho, alto):
    os.makedirs(os.path.dirname(ruta), exist_ok=True)
    Image.fromarray(np.zeros((alto, ancho), dtype=np.float32), mode="F").save(ruta)


def _gsf(logger):
    g = GenStructFolder(logger)
    g.current_image_number = 0
    g.total_images_number = 1
    return g


def test_migracion_idempotente_de_manifiesto_viejo(tmp_path):
    ruta = tmp_path / "viejo.db"
    m0 = Manifiesto(ruta)
    m0.crear_esquema()
    m0.cerrar()
    con = sqlite3.connect(ruta)  # simula un manifiesto de una version anterior
    con.execute("ALTER TABLE imagenes DROP COLUMN giro_aplicado")
    con.execute("ALTER TABLE ejecuciones DROP COLUMN params_json")
    con.commit()
    con.close()
    for _ in range(3):  # idempotente
        m = Manifiesto(ruta)
        m.crear_esquema()
        m.cerrar()
    con = sqlite3.connect(ruta)
    assert "params_json" in [c[1] for c in con.execute("PRAGMA table_info(ejecuciones)")]
    assert "giro_aplicado" in [c[1] for c in con.execute("PRAGMA table_info(imagenes)")]
    con.close()


def test_abrir_ejecucion_guarda_params_json(tmp_path):
    m = _crear_manifiesto(tmp_path)
    eid = m.abrir_ejecucion("/o", "t", {"params": {"giro_tiff": 90}, "advanced": {"convert_to_tiff_rotate_auto": True}})
    sin = m.abrir_ejecucion("/o", "t")
    con = m._conexion()
    guardado = json.loads(con.execute("SELECT params_json FROM ejecuciones WHERE id=?", (eid,)).fetchone()[0])
    assert guardado["advanced"]["convert_to_tiff_rotate_auto"] is True
    assert con.execute("SELECT params_json FROM ejecuciones WHERE id=?", (sin,)).fetchone()[0] is None


def test_registrar_y_leer_giro(tmp_path):
    m = _crear_manifiesto(tmp_path)
    ruta = str(tmp_path / "a.tiff")
    _fila_tiff(m, ruta)
    assert m.giro_aplicado_de_tiff(ruta) == (True, None)
    assert m.registrar_giro_aplicado(ruta, 90) == 1
    assert m.giro_aplicado_de_tiff(ruta) == (True, 90)
    assert m.giro_aplicado_de_tiff(str(tmp_path / "otra.tiff")) == (False, None)
    assert m.registrar_giro_aplicado(str(tmp_path / "otra.tiff"), 90) == 0


def test_girar_tiff_vertical_con_giro_registrado_se_omite_y_lo_dice(organizer_logger_stub, tmp_path):
    m = _crear_manifiesto(tmp_path)
    ruta = str(tmp_path / "TERMICA" / "a.tiff")
    _tiff(ruta, 30, 40)
    _fila_tiff(m, ruta, giro=90)
    m.cerrar()
    g, cb = _gsf(organizer_logger_stub), _Cb()
    g.rotate_tiff_image(os.path.dirname(ruta), "a.tiff", Image.ROTATE_270, cb, cb, cb)
    assert Image.open(ruta).size == (30, 40)  # intacta
    assert g.tiff_omitidos_giro == 1
    assert any("ya vertical" in x and "90 grados" in x and "omitida" in x for x in cb.msgs)
    assert "TIFF omitidas al girar" in g.get_summarize()


def test_girar_tiff_omite_si_ya_vertical(organizer_logger_stub, tmp_path):
    ruta = str(tmp_path / "a.tiff")
    _tiff(ruta, 30, 40)  # h > w, sin manifiesto
    g, cb = _gsf(organizer_logger_stub), _Cb()
    g.rotate_tiff_image(str(tmp_path), "a.tiff", Image.ROTATE_90, cb, cb, cb)
    assert Image.open(ruta).size == (30, 40)
    assert g.tiff_omitidos_giro == 1
    assert any("ya vertical" in x for x in cb.msgs)


def test_girar_tiff_gira_y_registra_y_segundo_intento_se_bloquea(organizer_logger_stub, tmp_path):
    m = _crear_manifiesto(tmp_path)
    ruta = str(tmp_path / "TERMICA" / "a.tiff")
    _tiff(ruta, 40, 30)
    _fila_tiff(m, ruta)
    g, cb = _gsf(organizer_logger_stub), _Cb()
    g.rotate_tiff_image(os.path.dirname(ruta), "a.tiff", Image.ROTATE_270, cb, cb, cb)
    assert Image.open(ruta).size == (30, 40)
    assert m.giro_aplicado_de_tiff(ruta) == (True, 90)
    assert g.tiff_omitidos_giro == 0
    g.rotate_tiff_image(os.path.dirname(ruta), "a.tiff", Image.ROTATE_270, cb, cb, cb)
    assert Image.open(ruta).size == (30, 40)  # no se gira otra vez
    assert g.tiff_omitidos_giro == 1


def test_girar_tiff_carpeta_mixta_solo_gira_horizontales(organizer_logger_stub, tmp_path):
    m = _crear_manifiesto(tmp_path)
    carpeta = tmp_path / "TERMICA"
    horiz = [str(carpeta / f"h{i}.tiff") for i in range(2)]
    vert = [str(carpeta / f"v{i}.tiff") for i in range(3)]
    for r in horiz:
        _tiff(r, 40, 30)
        _fila_tiff(m, r)
    for r in vert:
        _tiff(r, 30, 40)
        _fila_tiff(m, r, giro=90)  # con giro registrado: aun asi, vertical = omitida
    g, cb = _gsf(organizer_logger_stub), _Cb()
    for r in horiz + vert:
        g.rotate_tiff_image(str(carpeta), os.path.basename(r), Image.ROTATE_270, cb, cb, cb)
    assert all(Image.open(r).size == (30, 40) for r in horiz + vert)
    assert g.tiff_omitidos_giro == 3
    assert "TIFF omitidas al girar" in g.get_summarize()


def test_girar_tiff_horizontal_con_giro_registrado_se_corrige(organizer_logger_stub, tmp_path):
    """giro_aplicado es informativo: una TIFF que sigue horizontal SI se gira."""
    m = _crear_manifiesto(tmp_path)
    ruta = str(tmp_path / "TERMICA" / "a.tiff")
    _tiff(ruta, 40, 30)
    _fila_tiff(m, ruta, giro=90)
    g, cb = _gsf(organizer_logger_stub), _Cb()
    g.rotate_tiff_image(os.path.dirname(ruta), "a.tiff", Image.ROTATE_270, cb, cb, cb)
    assert Image.open(ruta).size == (30, 40)
    assert g.tiff_omitidos_giro == 0


def test_enmascarar_params_local_y_en_run_json():
    import utils
    r = utils.enmascarar_params({"token": "x", "API_KEY": "y", "origen": "/o", "b": b"zz"})
    assert r == {"token": "***", "API_KEY": "***", "origen": "/o"}
    assert utils.enmascarar_params(None) == {}


def test_giro_forzado_gira_verticales_y_acumula_giro(organizer_logger_stub, tmp_path):
    m = _crear_manifiesto(tmp_path)
    ruta = str(tmp_path / "TERMICA" / "v.tiff")
    _tiff(ruta, 30, 40)
    _fila_tiff(m, ruta, giro=90)
    g, cb = _gsf(organizer_logger_stub), _Cb()
    g.rotate_tiff_image(os.path.dirname(ruta), "v.tiff", Image.ROTATE_270, cb, cb, cb, forzar_giro=True)
    assert Image.open(ruta).size == (40, 30)  # girada pese a ser vertical
    assert g.tiff_omitidos_giro == 0
    assert any("era vertical" in x and "forzado" in x for x in cb.msgs)
    assert m.giro_aplicado_de_tiff(ruta) == (True, 180)  # 90 previo + 90


def test_sin_forzar_omite_vertical_y_forzado_la_gira(organizer_logger_stub, tmp_path):
    ruta = str(tmp_path / "a.tiff")
    _tiff(ruta, 30, 40)
    g, cb = _gsf(organizer_logger_stub), _Cb()
    g.rotate_tiff_image(str(tmp_path), "a.tiff", Image.ROTATE_90, cb, cb, cb)
    assert Image.open(ruta).size == (30, 40) and g.tiff_omitidos_giro == 1
    g.rotate_tiff_image(str(tmp_path), "a.tiff", Image.ROTATE_90, cb, cb, cb, forzar_giro=True)
    assert Image.open(ruta).size == (40, 30)


def test_giro_180_nunca_tuvo_guarda(organizer_logger_stub, tmp_path):
    ruta = str(tmp_path / "a.tiff")
    _tiff(ruta, 30, 40)
    g, cb = _gsf(organizer_logger_stub), _Cb()
    g.rotate_tiff_image(str(tmp_path), "a.tiff", Image.ROTATE_180, cb, cb, cb)
    assert g.tiff_omitidos_giro == 0
    assert Image.open(ruta).size == (30, 40)


def test_forzar_giro_llega_desde_params_a_la_config():
    from atom_core.organize import _build_generic
    from utils import TifRotatingConfig
    base = {"input_folder_2": "x", "rotate_90": True}
    assert _build_generic(TifRotatingConfig, base).forzar_giro is False
    assert _build_generic(TifRotatingConfig, {**base, "forzar_giro": True}).forzar_giro is True


def test_enmascarar_params_recursivo_y_sin_falsos_positivos():
    import utils
    r = utils.enmascarar_params({
        "keyframe": 1, "monkey": 2, "apiKey": "a", "access_token": "b", "pin": "1234",
        "anidado": {"Password": "p", "lista": [{"cookie": "c", "ok": 1}, "x"], "dsn_url": "d"},
        "cred": "gs://bucket/x", "url": "https://user:pw@host/p", "n": 3, "blob": b"zz"})
    assert r["keyframe"] == 1 and r["monkey"] == 2 and r["n"] == 3 and "blob" not in r
    assert r["apiKey"] == r["access_token"] == r["pin"] == "***"
    assert r["anidado"]["Password"] == "***" and r["anidado"]["dsn_url"] == "***"
    assert r["anidado"]["lista"] == [{"cookie": "***", "ok": 1}, "x"]
    assert r["url"] == "https://***@host/p" and r["cred"] == "gs://bucket/x"


def test_es_destino_url():
    from atom_core.organize import _es_destino_url
    assert _es_destino_url("gs://b/x") and _es_destino_url("s3://b")
    assert not _es_destino_url("C:\\datos") and not _es_destino_url("/home/x") and not _es_destino_url("")


def test_migrar_columnas_tolera_duplicate_column(tmp_path, monkeypatch):
    import sqlite3
    from atom_core import manifiesto as mf
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE t (a INTEGER)")
    mf._alter_tolerante(con, "ALTER TABLE t ADD COLUMN b INTEGER")
    mf._alter_tolerante(con, "ALTER TABLE t ADD COLUMN b INTEGER")  # duplicate: no revienta
    try:
        mf._alter_tolerante(con, "ALTER TABLE nada ADD COLUMN c INTEGER")
        assert False
    except sqlite3.OperationalError:
        pass
