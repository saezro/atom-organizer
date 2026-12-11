"""Un resultado NO es `ok` si falta algo que el organizado detectó: ficheros sin clasificar,
PB que no están en la subida o sin `CSVs/<PB>_V<n>_meta|location.csv` en el bucket (la Suite
no muestra el PB sin ellos), o un manifiesto que no se puede leer. Y no se sube un destino
que otro organizado tiene tomado (`run.lock`). Sin red: GCS falso."""
from __future__ import annotations

from pathlib import Path

import pytest

from atom_core import lock_destino
from atom_core import subida_resultado as sr
from atom_core.manifiesto import Manifiesto, NOMBRE_CARPETA_MANIFIESTO, NOMBRE_FICHERO_MANIFIESTO
from tests.test_cloud_upload import gcs  # noqa: F401  (fixture)
from tests.test_subida_resultado import PREFIJO, ProveedorFalso


@pytest.fixture(autouse=True)
def _sin_precheck_csv_local(monkeypatch):
    """Estos tests cubren la mecánica de subida / la verificación contra el bucket (CSV
    ausente incluido); el pre-chequeo «PB sin CSV en disco» tiene sus propios tests
    (tests/test_subido_real.py)."""
    monkeypatch.setattr(sr, "_pbs_sin_csv_local", lambda destino: [])


def _manifiesto(raiz: Path, vuelos: list[tuple[str, str]], extra=()) -> None:
    """Manifiesto legible con imágenes hechas y asignadas en cada `(pb, vuelo)`."""
    ruta = raiz / NOMBRE_CARPETA_MANIFIESTO / NOMBRE_FICHERO_MANIFIESTO
    ruta.parent.mkdir(parents=True, exist_ok=True)
    m = Manifiesto(ruta)
    m.crear_esquema()
    ej = m.abrir_ejecucion("/origen", "3.4.115")
    con = m._conexion()
    with con:
        for i, (pb, vuelo) in enumerate([*vuelos, *extra]):
            con.execute(
                "INSERT INTO imagenes (ruta_origen, clave, tipo, pb, vuelo, ruta_salida_original, "
                "unassigned, estado, ejecucion_id) VALUES (?,?,?,?,?,?,0,'hecho',?)",
                (f"/origen/{i}", f"k{i}", "RGB", pb, vuelo, str(raiz / f"RGB/PB{pb}/x{i}.JPG"), ej))
    m.cerrar()


def _salida(raiz: Path, vuelos: list[tuple[str, str]], csv=True, sin_clasificar=False) -> Path:
    """Árbol con imágenes y (si `csv`) los CSV de cada vuelo, como `cierre.etiqueta_vuelo`."""
    ficheros = {"ESTADILLOS/e.xlsx": b"est"}
    for pb, v in vuelos:
        ficheros[f"TERMICA/PB{pb}/PB{pb}_V{v}/A_T.tiff"] = b"t" * 10
        ficheros[f"RGB/PB{pb}/PB{pb}_V{v}/A_W_CROP.JPG"] = b"c" * 10
        if csv:
            ficheros[f"CSVs/PB{pb}_V{v}_meta.csv"] = b"m"
            ficheros[f"CSVs/PB{pb}_V{v}_location.csv"] = b"l"
    if sin_clasificar:
        ficheros["RGB_Extra/PB1/X.JPG"] = b"x"
    for rel, datos in ficheros.items():
        p = raiz / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(datos)
    return raiz


def _subir(raiz, modo=sr.MODO_URGENCIA):
    return sr.subir_resultado(raiz, 7, modo, auth=None, proveedor=ProveedorFalso(), concurrency=1)


def test_completo_es_ok(tmp_path, gcs):
    v = [("1", "1"), ("2", "1")]
    _manifiesto(tmp_path, v)
    _salida(tmp_path, v)
    r = _subir(tmp_path)
    assert r.ok and r.estado == "ok" and r.pbs_faltantes == [] and r.csv_faltantes == []
    assert r.a_dict()["motivo"] == ""


def test_sin_clasificar_no_es_ok_y_el_motivo_lo_dice(tmp_path, gcs):
    v = [("1", "1")]
    _manifiesto(tmp_path, v)
    _salida(tmp_path, v, sin_clasificar=True)
    r = _subir(tmp_path)
    assert r.ok_bucket and not r.ok and r.sin_clasificar == 1
    d = r.a_dict()
    assert d["ok"] is False and d["estado"] == "incompleta"
    assert "1 fichero sin clasificar, no subido" in d["motivo"] and "RGB_Extra/PB1/X.JPG" in d["motivo"]
    assert d["sin_clasificar_lista"][0]["ruta"] == "RGB_Extra/PB1/X.JPG"
    assert not r.reintentable  # repetir la subida no lo arregla


def test_varios_sin_clasificar_en_plural():
    r = sr.ResumenResultado(modo="urgencia", prefijo="P/", sin_clasificar=3,
                            sin_clasificar_lista=[{"ruta": "a", "motivo": "m"}])
    assert "3 ficheros sin clasificar, no subidos" in r.motivo_incompleto()


def test_pb_del_manifiesto_ausente_del_plan(tmp_path, gcs):
    _manifiesto(tmp_path, [("1", "1"), ("2", "1"), ("7", "3")])
    _salida(tmp_path, [("1", "1")])
    r = _subir(tmp_path)
    assert r.pbs_faltantes == ["PB2", "PB7"] and not r.ok
    assert "PB2, PB7" in r.motivo_incompleto()
    assert r.csv_faltantes == []  # un PB que falta entero no se repite como CSV


def test_csv_del_vuelo_ausente_en_el_bucket(tmp_path, gcs):
    v = [("1", "1"), ("1", "2")]
    _manifiesto(tmp_path, v)
    _salida(tmp_path, v)
    (tmp_path / "CSVs" / "PB1_V2_meta.csv").unlink()
    (tmp_path / "CSVs" / "PB1_V2_location.csv").unlink()
    r = _subir(tmp_path)
    assert r.csv_faltantes == ["PB1_V2"] and r.pbs_faltantes == [] and not r.ok
    assert "PB1_V2" in r.motivo_incompleto() and "CSV" in r.motivo_incompleto()


def test_basta_uno_de_meta_o_location(tmp_path, gcs):
    v = [("1", "1")]
    _manifiesto(tmp_path, v)
    _salida(tmp_path, v)
    (tmp_path / "CSVs" / "PB1_V1_location.csv").unlink()
    assert _subir(tmp_path).ok


def test_csv_ya_en_el_bucket_cuenta_aunque_no_este_en_local(tmp_path, gcs):
    v = [("1", "1")]
    _manifiesto(tmp_path, v)
    _salida(tmp_path, v)
    (tmp_path / "CSVs" / "PB1_V1_meta.csv").unlink()
    (tmp_path / "CSVs" / "PB1_V1_location.csv").unlink()
    previo = {PREFIJO + "CSVs/PB1_V1_meta.csv": sr.cu.RemoteObject(PREFIJO + "CSVs/PB1_V1_meta.csv", 1, "")}
    r = sr.subir_resultado(tmp_path, 7, sr.MODO_URGENCIA, auth=None, proveedor=ProveedorFalso(previo), concurrency=1)
    assert r.csv_faltantes == [] and r.ok


def test_pb_generales_no_exige_csv_ni_pb(tmp_path, gcs):
    _manifiesto(tmp_path, [("1", "1")], extra=[("GENERALES", "X")])
    _salida(tmp_path, [("1", "1")])
    assert _subir(tmp_path).ok


def test_manifiesto_ilegible_no_da_ok_y_avisa(tmp_path, gcs):
    """Un manifiesto que no se puede leer es, como un organizado sin terminar, un pre-chequeo
    que corta ANTES de subir: no se puede comprobar que el organizado terminó, así que no se
    sube nada (`OrganizadoSinTerminarError`), no un `resumen` incompleto tras subir."""
    v = [("1", "1")]
    _salida(tmp_path, v)
    m = tmp_path / NOMBRE_CARPETA_MANIFIESTO / NOMBRE_FICHERO_MANIFIESTO
    m.parent.mkdir(parents=True, exist_ok=True)
    m.write_bytes(b"esto no es sqlite")
    with pytest.raises(sr.OrganizadoSinTerminarError, match="manifiesto"):
        _subir(tmp_path)


def test_vuelos_del_manifiesto_sin_fichero_es_error_visible(tmp_path):
    vuelos, err = sr.vuelos_del_manifiesto(tmp_path)
    assert vuelos == [] and "manifiesto.db" in err


def test_cancelado_o_simulado_no_cruzan_manifiesto(tmp_path, gcs):
    _salida(tmp_path, [("1", "1")])
    (tmp_path / NOMBRE_CARPETA_MANIFIESTO).mkdir(exist_ok=True)
    (tmp_path / NOMBRE_CARPETA_MANIFIESTO / NOMBRE_FICHERO_MANIFIESTO).write_bytes(b"x")
    r = sr.subir_resultado(tmp_path, 7, sr.MODO_URGENCIA, auth=None, proveedor=ProveedorFalso(),
                           concurrency=1, simular=True)
    assert r.manifiesto_error == ""


def test_sin_clasificar_no_frena_el_resto_encadenado():
    r = sr.ResumenResultado(modo="urgencia", prefijo="P/", sin_clasificar=2)
    assert not r.ok and r.ok_bucket
    assert sr.decidir_resto(r, True) == (True, "")


# ---- run.lock -----------------------------------------------------------

def test_destino_libre_sin_lock_no_crea_nada(tmp_path):
    lock_destino.comprobar_libre(str(tmp_path))
    assert not (tmp_path / NOMBRE_CARPETA_MANIFIESTO).exists()


def test_destino_con_lock_tomado_se_rechaza_y_luego_se_libera(tmp_path):
    lock = lock_destino.adquirir(str(tmp_path))
    try:
        with pytest.raises(lock_destino.DestinoOcupado) as e:
            lock_destino.comprobar_libre(str(tmp_path))
        assert "se está organizando" in str(e.value)
    finally:
        lock_destino.liberar(lock)
    lock_destino.comprobar_libre(str(tmp_path))  # liberado: ya se puede subir


def test_comprobar_libre_no_pisa_el_propietario_del_lock(tmp_path):
    lock = lock_destino.adquirir(str(tmp_path))
    try:
        antes = Path(lock.ruta).read_bytes()
        with pytest.raises(lock_destino.DestinoOcupado):
            lock_destino.comprobar_libre(str(tmp_path))
        assert Path(lock.ruta).read_bytes() == antes
    finally:
        lock_destino.liberar(lock)


def test_wal_sin_checkpoint_se_respeta(tmp_path):
    """Filas `hecho` que solo están en el -wal (organizar muerto sin checkpoint) se ven."""
    import sqlite3
    ruta = tmp_path / NOMBRE_CARPETA_MANIFIESTO / NOMBRE_FICHERO_MANIFIESTO
    _manifiesto(tmp_path, [("1", "1")])
    con = sqlite3.connect(ruta)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA wal_autocheckpoint=0")
    con.execute("UPDATE imagenes SET pb='9'")
    con.commit()
    assert (ruta.parent / (ruta.name + "-wal")).stat().st_size > 0
    try:
        vuelos, err = sr.vuelos_del_manifiesto(tmp_path)
    finally:
        con.close()
    assert err == "" and vuelos == [("9", "1")]


def test_manifiesto_sin_pbs_con_plan_de_pb_no_es_ok(tmp_path, gcs):
    _manifiesto(tmp_path, [])
    _salida(tmp_path, [("1", "1")])
    r = _subir(tmp_path)
    assert not r.ok and "sin pbs registrados" in r.manifiesto_error.lower()


def test_manifiesto_sin_pbs_y_plan_sin_pb_es_legitimo(tmp_path, gcs):
    _manifiesto(tmp_path, [], extra=[("GENERALES", "X")])
    (tmp_path / "ESTADILLOS").mkdir()
    (tmp_path / "ESTADILLOS" / "e.xlsx").write_bytes(b"est")
    assert _subir(tmp_path).ok


def test_pb_con_guion_bajo_no_sale_faltante(tmp_path, gcs):
    v = [("1_2", "1")]
    _manifiesto(tmp_path, v)
    _salida(tmp_path, v)
    r = _subir(tmp_path)
    assert r.pbs_faltantes == [] and r.ok


def test_pb_prefijo_de_otro_no_cuenta_como_presente(tmp_path, gcs):
    """PB '1' no se da por subido por existir PB1_2_V1."""
    _manifiesto(tmp_path, [("1", "1"), ("1_2", "1")])
    _salida(tmp_path, [("1_2", "1")])
    assert _subir(tmp_path).pbs_faltantes == ["PB1"]


def test_pb_con_carpeta_legacy_include_v_false_cuenta_como_presente(tmp_path, gcs):
    """`include_v=False` (gui.py) crea `RGB/PB1/PB1_1/` (`indice._nombre_carpeta_vuelo`)."""
    _manifiesto(tmp_path, [("1", "1")])
    _salida(tmp_path, [("1", "1")])
    for base in ("RGB", "TERMICA"):
        (tmp_path / base / "PB1" / "PB1_V1").rename(tmp_path / base / "PB1" / "PB1_1")
    r = _subir(tmp_path)
    assert r.pbs_faltantes == []


def test_csv_con_sufijo_de_fecha_avisa_nombre_no_reconocido(tmp_path, gcs):
    v = [("1", "1")]
    _manifiesto(tmp_path, v)
    _salida(tmp_path, v)
    (tmp_path / "CSVs" / "PB1_V1_meta.csv").rename(tmp_path / "CSVs" / "PB1_V1_20250101_meta.csv")
    (tmp_path / "CSVs" / "PB1_V1_location.csv").rename(tmp_path / "CSVs" / "20250101_PB1_V1_location.csv")
    r = _subir(tmp_path)
    assert not r.ok
    m = r.motivo_incompleto()
    assert "CSV con nombre que la Suite no reconoce: " in m
    assert "PB1_V1_20250101_meta.csv" in m and "20250101_PB1_V1_location.csv" in m
    assert "Sin CSV meta/location" not in m


# ---- huecos de completitud ------------------------------------------------

def _poner_estado(raiz, estado, pb=None):
    import sqlite3
    ruta = raiz / NOMBRE_CARPETA_MANIFIESTO / NOMBRE_FICHERO_MANIFIESTO
    con = sqlite3.connect(ruta)
    con.execute("UPDATE imagenes SET estado=? WHERE ? IS NULL OR pb=?", (estado, pb, pb))
    con.commit()
    con.close()


@pytest.mark.parametrize("estado", ["pendiente", "fallido", "en_curso"])
def test_filas_sin_terminar_no_dan_ok_y_listan_los_pb(tmp_path, gcs, estado):
    """Organizar cancelado: solo GENERALES llegó a `hecho`, el resto sigue sin terminar. Se
    rechaza ANTES de construir el plan (no se sube nada de PB1 tampoco)."""
    _manifiesto(tmp_path, [("1", "1"), ("2", "1")], extra=[("GENERALES", "X")])
    _salida(tmp_path, [("1", "1"), ("2", "1")])
    _poner_estado(tmp_path, estado, "2")
    with pytest.raises(sr.OrganizadoSinTerminarError, match="PB2") as exc:
        _subir(tmp_path)
    assert "organizado sin terminar" in str(exc.value)


def test_generales_sin_terminar_no_cuenta(tmp_path, gcs):
    _manifiesto(tmp_path, [("1", "1")], extra=[("GENERALES", "X")])
    _salida(tmp_path, [("1", "1")])
    _poner_estado(tmp_path, "pendiente", "GENERALES")
    assert _subir(tmp_path).ok


def test_fila_sin_vuelo_avisa_y_no_es_ok(tmp_path, gcs):
    _manifiesto(tmp_path, [("1", "")])
    _salida(tmp_path, [("1", "1")])
    r = _subir(tmp_path)
    assert not r.ok and r.pb_sin_vuelo == ["PB1"]
    assert "PB1 sin vuelo en el manifiesto: no se puede verificar su CSV" in r.a_dict()["motivo"]


def test_csv_nombre_invalido_no_sale_tambien_como_faltante(tmp_path, gcs):
    v = [("1", "1")]
    _manifiesto(tmp_path, v)
    _salida(tmp_path, v)
    (tmp_path / "CSVs" / "PB1_V1_meta.csv").rename(tmp_path / "CSVs" / "PB1_V1_20250101_meta.csv")
    (tmp_path / "CSVs" / "PB1_V1_location.csv").rename(tmp_path / "CSVs" / "20250101_PB1_V1_location.csv")
    r = _subir(tmp_path)
    assert not r.ok and r.csv_faltantes == [] and list(r.csv_nombre_invalido) == ["PB1_V1"]
    assert "CSV con nombre que la Suite no reconoce" in r.a_dict()["motivo"]


# ---- destino de solo lectura ---------------------------------------------

def _solo_lectura(raiz):
    """Quita escritura a `.organizado/` (y al manifiesto). Devuelve la función que la restaura."""
    import os
    d = raiz / NOMBRE_CARPETA_MANIFIESTO
    f = d / NOMBRE_FICHERO_MANIFIESTO
    f.chmod(0o444)
    d.chmod(0o555)
    if os.access(d, os.W_OK):
        d.chmod(0o755)
        f.chmod(0o644)
        pytest.skip("el usuario puede escribir aunque haya chmod (¿root?)")

    def restaurar():
        d.chmod(0o755)
        f.chmod(0o644)
    return restaurar


def test_destino_solo_lectura_sin_wal_se_lee_con_immutable(tmp_path):
    _manifiesto(tmp_path, [("1", "1")])
    restaurar = _solo_lectura(tmp_path)
    try:
        vuelos, err = sr.vuelos_del_manifiesto(tmp_path)
    finally:
        restaurar()
    assert err == "" and vuelos == [("1", "1")]


def test_destino_solo_lectura_con_wal_vacio_se_lee_con_immutable(tmp_path):
    _manifiesto(tmp_path, [("1", "1")])
    wal = tmp_path / NOMBRE_CARPETA_MANIFIESTO / (NOMBRE_FICHERO_MANIFIESTO + "-wal")
    wal.write_bytes(b"")
    restaurar = _solo_lectura(tmp_path)
    wal.chmod(0o444)
    try:
        vuelos, err = sr.vuelos_del_manifiesto(tmp_path)
    finally:
        restaurar()
    assert err == "" and vuelos == [("1", "1")]


def _copia_con_wal(origen, destino):
    """Copia `manifiesto.db` + `-wal` con datos (sin `-shm`), como un destino que se montó
    en solo lectura tras morir el organizar sin checkpoint."""
    import shutil
    import sqlite3
    ruta = origen / NOMBRE_CARPETA_MANIFIESTO / NOMBRE_FICHERO_MANIFIESTO
    _manifiesto(origen, [("1", "1")])
    con = sqlite3.connect(ruta)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA wal_autocheckpoint=0")
    con.execute("UPDATE imagenes SET pb='9'")
    con.commit()
    dst = destino / NOMBRE_CARPETA_MANIFIESTO
    dst.mkdir(parents=True)
    shutil.copy(ruta, dst / ruta.name)
    shutil.copy(ruta.with_name(ruta.name + "-wal"), dst / (ruta.name + "-wal"))
    con.close()
    assert (dst / (ruta.name + "-wal")).stat().st_size > 0
    return con


def test_destino_solo_lectura_con_wal_con_datos_es_error_claro(tmp_path):
    dest = tmp_path / "dst"
    _copia_con_wal(tmp_path / "org", dest)
    restaurar = _solo_lectura(dest)
    try:
        vuelos, err = sr.vuelos_del_manifiesto(dest)
    finally:
        restaurar()
    assert vuelos == [] and "manifiesto con cambios sin consolidar en destino de solo lectura" in err


def test_resultado_en_destino_solo_lectura_con_wal_da_manifiesto_error(tmp_path, gcs):
    dest = tmp_path / "dst"
    _copia_con_wal(tmp_path / "org", dest)
    _salida(dest, [("1", "1")])
    restaurar = _solo_lectura(dest)
    try:
        with pytest.raises(sr.OrganizadoSinTerminarError, match="sin consolidar en destino de solo lectura"):
            _subir(dest)
    finally:
        restaurar()
