"""«Subido» = verificado contra el bucket: estado por PB (ok/fallo/sin_verificar), verificación
final con PB ausente, 412 con tamaño distinto e historial append-only. Sin red."""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from atom_core import cloud_upload as cu
from atom_core import historial_subidas as hs
from atom_core import subida_resultado as sr
from tests.test_completitud_resultado import _manifiesto, _salida
from tests.test_cloud_upload import gcs  # noqa: F401  (fixture)
from tests.test_rust_subida import ARBOL, Falso, OAuthProv, _no_red, _plan, hecho, instalar
from tests.test_subida_resultado import PREFIJO, ProveedorFalso

PREF = PREFIJO


def _item(rel: str, size: int = 10) -> cu.UploadItem:
    return cu.UploadItem(local=Path("/x") / rel, remote=PREF + rel, size=size)


# ---------------------------------------------------------------- ProgresoPorPB

def test_pb_todo_fallido_no_es_terminado_ni_ok():
    items = [_item("TERMICA/PB1/PB1_V1/a.tiff"), _item("TERMICA/PB1/PB1_V1/b.tiff")]
    p = sr.ProgresoPorPB(items, PREF)
    for it in items:
        p.marcar(it, False)
    (g,) = p.lista()
    assert g["fallidas"] == 2 and g["terminado"] is False and g["estado"] == sr.PB_FALLO


def test_pb_en_vivo_nunca_es_ok_sin_verificar():
    items = [_item("TERMICA/PB1/PB1_V1/a.tiff")]
    p = sr.ProgresoPorPB(items, PREF)
    p.marcar(items[0], True)
    (g,) = p.lista()
    assert g["estado"] != sr.PB_OK  # solo `verificar_por_pb` puede dar ok


def test_verificar_por_pb_ok_fallo_y_sin_verificar():
    a, b, c = (_item(f"TERMICA/PB{n}/PB{n}_V1/a_T.tiff") for n in (1, 2, 3))
    extra = [_item(f"RGB/PB{n}/PB{n}_V1/a_W.JPG") for n in (1, 2, 3)]
    p = sr.ProgresoPorPB([a, b, c, *extra], PREF)
    for it in (a, b, c, *extra):
        p.marcar(it, True)
    frescos = {a.remote: cu.RemoteObject(a.remote, 10), c.remote: cu.RemoteObject(c.remote, 99),
               **{e.remote: cu.RemoteObject(e.remote, 10) for e in extra}}
    por = {g["pb"]: g for g in sr.verificar_por_pb(p.lista(), [a, b, c, *extra], frescos, PREF)}
    assert por["PB1"]["estado"] == sr.PB_OK and por["PB1"]["terminado"] is True
    assert por["PB2"]["estado"] == sr.PB_FALLO and por["PB2"]["pendientes"] == 1  # hecho pero no está en el bucket
    assert por["PB3"]["estado"] == sr.PB_FALLO and por["PB3"]["distintos"] == 1  # otro tamaño
    sin = {g["pb"]: g for g in sr.verificar_por_pb(p.lista(), [a, b, c, *extra], None, PREF)}
    assert {g["estado"] for g in sin.values()} == {sr.PB_SIN_VERIFICAR}  # nunca ok sin listar


def test_verificar_por_pb_fallidas_es_fallo_aunque_no_se_pueda_listar():
    a = _item("TERMICA/PB1/PB1_V1/a.tiff")
    p = sr.ProgresoPorPB([a], PREF)
    p.marcar(a, False)
    (g,) = sr.verificar_por_pb(p.lista(), [a], None, PREF)
    assert g["estado"] == sr.PB_FALLO


# ---------------------------------------------------------------- verificación final

def test_subida_completa_da_pb_ok(tmp_path, gcs):
    v = [("1", "1"), ("2", "1")]
    _manifiesto(tmp_path, v)
    _salida(tmp_path, v)
    r = sr.subir_resultado(tmp_path, 7, sr.MODO_URGENCIA, auth=None, proveedor=ProveedorFalso(), concurrency=1)
    assert r.ok and {g["estado"] for g in r.por_pb if g["pb"].startswith("PB")} == {sr.PB_OK}
    assert r.a_dict()["por_pb"]


def test_pb_ausente_en_el_bucket_tras_subir_no_es_ok(tmp_path, gcs):
    """El bucket «pierde» los objetos de PB2 tras subir: PB2 fallo, global incompleta con el PB en el motivo."""
    v = [("1", "1"), ("2", "1")]
    _manifiesto(tmp_path, v)
    _salida(tmp_path, v)

    class SinPB2(ProveedorFalso):
        def listar_remotos(self, prefix):
            res = super().listar_remotos(prefix)
            return {k: o for k, o in res.items() if "/PB2/" not in k and "PB2_V1" not in k} if self.calls else res

    r = sr.subir_resultado(tmp_path, 7, sr.MODO_URGENCIA, auth=None, proveedor=SinPB2(), concurrency=1)
    por = {g["pb"]: g for g in r.por_pb}
    assert por["PB1"]["estado"] == sr.PB_OK and por["PB2"]["estado"] == sr.PB_FALLO
    assert not r.ok and r.estado == "incompleta" and r.reintentable
    assert "PB2" in r.motivo_incompleto() and "PB1 (" not in r.motivo_incompleto()


def test_no_poder_listar_el_bucket_es_sin_verificar(tmp_path, gcs):
    v = [("1", "1")]
    _manifiesto(tmp_path, v)
    _salida(tmp_path, v)
    prov = ProveedorFalso()
    prov.fallar_listado_tras_subir = True
    r = sr.subir_resultado(tmp_path, 7, sr.MODO_URGENCIA, auth=None, proveedor=prov, concurrency=1)
    assert not r.ok and not r.verificado
    assert {g["estado"] for g in r.por_pb} == {sr.PB_SIN_VERIFICAR}
    assert "sin verificar" in r.motivo_incompleto()


# ---------------------------------------------------------------- 412

def test_412_con_tamano_distinto_es_fallo_visible(tmp_path, monkeypatch):
    plan = _plan(tmp_path, ARBOL)
    ya = plan.items[0]
    remotos = {i.remote: cu.RemoteObject(i.remote, i.size) for i in plan.items}
    remotos[ya.remote] = cu.RemoteObject(ya.remote, ya.size + 5)  # el que está en el bucket difiere

    prov = OAuthProv()
    prov.listar_remotos = lambda prefix: remotos
    instalar(monkeypatch, Falso(lambda ll: [hecho(saltados_412=len(plan.items))]))
    _no_red(monkeypatch)
    r = cu.upload_plan(plan, prov, remotos={}, manifest=cu.Manifest(tmp_path / "m.json"))
    assert [f[0] for f in r.failed] == [ya.remote] and "conflicto 412" in r.failed[0][1]
    assert r.conflictos_412 == [ya.remote] and not r.ok


def test_412_con_mismo_tamano_cuenta_como_hecho(tmp_path, monkeypatch):
    plan = _plan(tmp_path, ARBOL)
    remotos = {i.remote: cu.RemoteObject(i.remote, i.size) for i in plan.items}
    prov = OAuthProv()
    prov.listar_remotos = lambda prefix: remotos
    instalar(monkeypatch, Falso(lambda ll: [hecho(saltados_412=len(plan.items))]))
    _no_red(monkeypatch)
    r = cu.upload_plan(plan, prov, remotos={}, manifest=cu.Manifest(tmp_path / "m.json"))
    assert r.ok and r.skipped_precondicion == len(plan.items)


def test_412_sin_poder_listar_queda_anotado(tmp_path, monkeypatch):
    plan = _plan(tmp_path, ARBOL)
    prov = OAuthProv()

    def boom(prefix):
        raise OSError("red caida")
    prov.listar_remotos = boom
    instalar(monkeypatch, Falso(lambda ll: [hecho(saltados_412=1)]))
    _no_red(monkeypatch)
    r = cu.upload_plan(plan, prov, remotos={}, manifest=cu.Manifest(tmp_path / "m.json"))
    assert "red caida" in r.verif_412_error


# ---------------------------------------------------------------- historial

def test_historial_append_only_rotacion_y_lectura(tmp_path):
    ruta = tmp_path / "historial_subidas.jsonl"
    fecha = datetime(2026, 12, 11, 12, 0, tzinfo=ZoneInfo("UTC"))
    for i in range(7):
        hs.registrar({"fecha": hs.ahora_madrid(fecha), "tipo": "resultado:urgencia", "n": i, "por_pb": []},
                     ruta, max_lineas=5)
    lineas = ruta.read_text(encoding="utf-8").splitlines()
    assert len(lineas) == 5 and [json.loads(x)["n"] for x in lineas] == [2, 3, 4, 5, 6]
    assert json.loads(lineas[0])["fecha"] == "2026-12-11T13:00:00+01:00"  # Europe/Madrid
    runs, avisos = hs.leer(3, ruta)
    assert [r["n"] for r in runs] == [6, 5, 4] and avisos == []


def test_historial_linea_corrupta_se_avisa(tmp_path):
    ruta = tmp_path / "h.jsonl"
    ruta.write_text('{"n": 1}\nbasura\n', encoding="utf-8")
    runs, avisos = hs.leer(5, ruta)
    assert len(runs) == 1 and "ilegibles" in avisos[0]
    assert hs.leer(5, tmp_path / "no_existe.jsonl") == ([], [])


def test_entrada_de_resumen_lleva_estado_por_pb(tmp_path, gcs):
    v = [("1", "1")]
    _manifiesto(tmp_path, v)
    _salida(tmp_path, v)
    r = sr.subir_resultado(tmp_path, 7, sr.MODO_URGENCIA, auth=None, proveedor=ProveedorFalso(), concurrency=1)
    e = hs.entrada_de_resumen(r, tipo="resultado:urgencia", inspeccion_id=7, destino=tmp_path)
    assert e["estado"] == "ok" and e["prefijo"] == PREFIJO and e["verificado"] is True
    assert e["por_pb"] and e["por_pb"][0]["estado"] == "ok"
    err = hs.entrada_de_resumen(None, tipo="resultado:normal", inspeccion_id=7, destino=tmp_path, error="boom")
    assert err["estado"] == "error" and err["motivo"] == "boom"


# ---------------------------------------------------------------- pares RGB+térmica 1:1

def _par(pb: int, n_rgb: int, n_term: int, base="") -> list[cu.UploadItem]:
    its = [_item(f"RGB/PB{pb}/PB{pb}_V1/DJI_{i:04d}_W.JPG") for i in range(n_rgb)]
    its += [_item(f"TERMICA/PB{pb}/PB{pb}_V1/DJI_{i:04d}_T.tiff") for i in range(n_term)]
    return its


def _verif(items, frescos, normal=True, locales=None):
    p = sr.ProgresoPorPB(items, PREF)
    for it in items:
        p.marcar(it, True)
    return {g["pb"]: g for g in sr.verificar_por_pb(p.lista(), items, frescos, PREF, locales=locales, normal=normal)}


def _bucket(items):
    return {it.remote: cu.RemoteObject(it.remote, it.size) for it in items}


def test_par_completo_es_ok():
    its = _par(1, 3, 3)
    assert _verif(its, _bucket(its))["PB1"]["estado"] == sr.PB_OK


def test_pb_con_rgb_y_sin_termica_es_fallo_falta_termica():
    its = _par(6, 3, 0)  # TAMARICO: RGB completo, térmica 0
    g = _verif(its, _bucket(its))["PB6"]
    assert g["estado"] == sr.PB_FALLO and "falta térmica" in g["motivo_par"]


def test_pb_con_termica_y_sin_rgb_es_fallo_falta_rgb():
    its = _par(2, 0, 2)
    g = _verif(its, _bucket(its))["PB2"]
    assert g["estado"] == sr.PB_FALLO and "falta RGB" in g["motivo_par"]


def test_recuentos_no_cuadran_en_el_bucket_aunque_el_plan_este_completo():
    """PB19: 4 RGB y solo 2 térmicas en el bucket (la térmica quedó fuera del plan)."""
    its = _par(19, 4, 2)
    g = _verif(its, _bucket(its))["PB19"]
    assert g["estado"] == sr.PB_FALLO and "no cuadran" in g["motivo_par"] and "RGB 4 vs térmica 2" in g["motivo_par"]


def test_en_urgencia_no_se_exige_recuento_pero_si_presencia():
    its = _par(1, 4, 2)
    assert _verif(its, _bucket(its), normal=False)["PB1"]["estado"] == sr.PB_OK
    its6 = _par(6, 3, 0)
    assert _verif(its6, _bucket(its6), normal=False)["PB6"]["estado"] == sr.PB_FALLO


def test_pb_solo_en_local_o_bucket_fuera_del_plan_sale_como_fallo():
    plan = _par(1, 2, 2)
    fuera = _par(7, 2, 0)  # en disco y en el bucket pero NO en el plan
    g = _verif(plan, _bucket(plan + fuera), locales=plan + fuera)
    assert g["PB1"]["estado"] == sr.PB_OK
    assert g["PB7"]["estado"] == sr.PB_FALLO and "falta térmica" in g["PB7"]["motivo_par"]


def test_falta_tipo_en_local_es_fallo_aun_sin_poder_listar_el_bucket():
    its = _par(6, 3, 0)
    assert _verif(its, None)["PB6"]["estado"] == sr.PB_FALLO


def test_motivo_global_nombra_el_pb_y_el_tipo():
    r = sr.ResumenResultado(modo="normal", prefijo=PREF, por_pb=[
        {"pb": "PB6", "estado": "fallo", "motivo_par": "falta térmica en el bucket (RGB 3, térmica 0)"}])
    assert not r.ok and "PB6" in r.motivo_incompleto() and "falta térmica" in r.motivo_incompleto()


def test_subida_completa_pero_sin_termica_en_un_pb_no_da_ok(tmp_path, gcs):
    v = [("1", "1"), ("2", "1")]
    _manifiesto(tmp_path, v)
    _salida(tmp_path, v)
    for pb in ("1", "2"):  # el RGB `_W` original de cada PB (el par de la térmica)
        w = tmp_path / "RGB" / f"PB{pb}" / f"PB{pb}_V1" / "A_W.JPG"
        w.write_bytes(b"r" * 10)
    for f in (tmp_path / "TERMICA" / "PB2").rglob("*_T.tiff"):
        f.unlink()
    r = sr.subir_resultado(tmp_path, 7, sr.MODO_NORMAL, auth=None, proveedor=ProveedorFalso(), concurrency=1)
    por = {g["pb"]: g for g in r.por_pb}
    assert por["PB1"]["estado"] == sr.PB_OK and por["PB2"]["estado"] == sr.PB_FALLO
    assert not r.ok and "falta térmica" in r.motivo_incompleto()


# ---------------------------------------------------------------- «PB N listo» y FIN con tipo

def test_texto_pb_listo_lleva_el_tipo():
    assert cu._texto_pb_listo("PB6", ["RGB"]) == "PB 6 listo para analizar · subido: RGB"
    assert "RGB + térmica" in cu._texto_pb_listo("PB6", ["RGB", "térmica"])
    assert "tipo sin identificar" in cu._texto_pb_listo("PB6", [])


def test_pb_listo_de_rust_trae_tipos_del_plan(tmp_path, monkeypatch):
    ficheros = {"RGB/PB6/PB6_V1/A_W.JPG": b"r" * 5, "TERMICA/PB7/PB7_V1/A_T.tiff": b"t" * 5}
    plan = _plan(tmp_path, ficheros)
    evs = [dict(kind="pb_listo", pb="PB6", ficheros=1, bytes=5), dict(kind="pb_listo", pb="PB7", ficheros=1, bytes=5), hecho()]
    instalar(monkeypatch, Falso(lambda ll: evs))
    _no_red(monkeypatch)
    lineas, eventos = [], []
    cu.upload_plan(plan, OAuthProv(), remotos={}, manifest=cu.Manifest(tmp_path / "m.json"),
                   on_progress=lineas.append, on_evento=eventos.append)
    assert any("PB 6 listo" in l and "subido: RGB" in l for l in lineas), lineas
    assert any("PB 7 listo" in l and "subido: térmica" in l for l in lineas), lineas
    assert {e["pb"]: e["tipos"] for e in eventos if e["kind"] == "pb_listo"} == {"PB6": ["RGB"], "PB7": ["térmica"]}


def test_fin_lista_tipos_y_pb_esperados_fuera_del_plan(tmp_path, monkeypatch, caplog):
    plan = _plan(tmp_path, {"RGB/PB1/PB1_V1/A_W.JPG": b"r", "TERMICA/PB1/PB1_V1/A_T.tiff": b"t"})
    plan.pbs_fuera_del_plan = ["PB6", "PB7", "PB19"]
    plan.errores_escaneo = ["/x/PB19: PermissionError: denegado"]
    instalar(monkeypatch, Falso(lambda ll: [hecho(subidos=2)]))
    _no_red(monkeypatch)
    lineas = []
    cu.upload_plan(plan, OAuthProv(), remotos={}, manifest=cu.Manifest(tmp_path / "m.json"),
                   on_progress=lineas.append)
    fin = "\n".join(lineas)
    assert "FIN por tipo: RGB 1 · térmica 1" in fin
    assert "PB esperados que NO estaban en el plan" in fin and "PB6, PB7, PB19" in fin
    assert "no pudo leer" in fin


# ---------------------------------------------------------------- escaneo

def test_escaneo_anota_las_carpetas_ilegibles_en_vez_de_tragarselas(tmp_path, monkeypatch):
    import os
    (tmp_path / "RGB" / "PB1").mkdir(parents=True)
    (tmp_path / "RGB" / "PB1" / "a_W.JPG").write_bytes(b"x")
    (tmp_path / "RGB" / "PB6").mkdir()
    (tmp_path / "RGB" / "PB6" / "b_W.JPG").write_bytes(b"x")
    real = os.scandir

    def scandir(p="."):
        if str(p).endswith("PB6"):
            raise PermissionError(13, "en uso", str(p))
        return real(p)
    monkeypatch.setattr(os, "scandir", scandir)
    plan = cu.build_plan(tmp_path, "P", suffixes=())
    assert [i.remote for i in plan.items] == ["P/RGB/PB1/a_W.JPG"]
    assert len(plan.errores_escaneo) == 1 and "PB6" in plan.errores_escaneo[0]
    sel = sr.seleccionar(tmp_path, "P")
    assert sel.errores_escaneo and any("NO están en el plan" in a for a in sel.avisos)
    r = sr.ResumenResultado(modo="normal", prefijo="P/", errores_escaneo=sel.errores_escaneo)
    assert not r.ok and "no pudo leer" in r.motivo_incompleto()


# ---------------------------------------------------------------- sin clasificar -> nunca OK

def test_termica_tif_sin_clasificar_en_pb6_nunca_da_ok(tmp_path, gcs):
    """TAMARICO: térmica `.tif` (extensión no reconocida) en PB6 -> sin clasificar, nunca sube,
    y el run NO da ok con el motivo «térmica sin clasificar» mencionando PB6."""
    v = [("1", "1"), ("6", "1")]
    _manifiesto(tmp_path, v)
    _salida(tmp_path, v)
    tiff = tmp_path / "TERMICA" / "PB6" / "PB6_V1" / "A_T.tiff"
    tiff.rename(tiff.with_suffix(".tif"))  # extensión que `clasificar` no reconoce
    r = sr.subir_resultado(tmp_path, 7, sr.MODO_NORMAL, auth=None, proveedor=ProveedorFalso(), concurrency=1)
    assert not r.ok and r.sin_clasificar >= 1
    (x,) = [x for x in r.sin_clasificar_lista if x["pb"] == "PB6"]
    assert x["tipo"] == "térmica" and "térmica sin clasificar" in x["motivo"]
    assert "PB6" in r.motivo_incompleto() and "térmica sin clasificar" in r.motivo_incompleto()


def test_termica_sin_sufijo_t_sin_clasificar(tmp_path, gcs):
    v = [("6", "1")]
    _manifiesto(tmp_path, v)
    _salida(tmp_path, v)
    sin_t = tmp_path / "TERMICA" / "PB6" / "PB6_V1" / "A.tiff"
    (tmp_path / "TERMICA" / "PB6" / "PB6_V1" / "A_T.tiff").rename(sin_t)  # sin el sufijo `_T`
    r = sr.subir_resultado(tmp_path, 7, sr.MODO_NORMAL, auth=None, proveedor=ProveedorFalso(), concurrency=1)
    assert not r.ok
    (x,) = [x for x in r.sin_clasificar_lista if x["ruta"].endswith("A.tiff")]
    assert x["pb"] == "PB6" and x["tipo"] == "térmica"


def test_sin_clasificar_escribe_csv_completo_en_logs(tmp_path, gcs):
    v = [("1", "1")]
    _manifiesto(tmp_path, v)
    _salida(tmp_path, v)
    (tmp_path / "RGB_Extra" / "PB1").mkdir(parents=True)
    (tmp_path / "RGB_Extra" / "PB1" / "x.JPG").write_bytes(b"x")
    r = sr.subir_resultado(tmp_path, 7, sr.MODO_URGENCIA, auth=None, proveedor=ProveedorFalso(), concurrency=1)
    assert r.sin_clasificar_csv and Path(r.sin_clasificar_csv).exists()
    import csv
    with open(r.sin_clasificar_csv, encoding="utf-8-sig") as fh:
        filas = list(csv.DictReader(fh))
    assert filas[0]["ruta"] == "RGB_Extra/PB1/x.JPG"
    assert r.a_dict()["sin_clasificar_csv"] == r.sin_clasificar_csv


def test_motivo_completitud_lista_hasta_10_ejemplos_y_resto(tmp_path, gcs):
    v = [("1", "1")]
    _manifiesto(tmp_path, v)
    _salida(tmp_path, v)
    (tmp_path / "RGB_Extra" / "PB1").mkdir(parents=True)
    for i in range(12):
        (tmp_path / "RGB_Extra" / "PB1" / f"x{i}.JPG").write_bytes(b"x")
    r = sr.subir_resultado(tmp_path, 7, sr.MODO_URGENCIA, auth=None, proveedor=ProveedorFalso(), concurrency=1)
    assert r.sin_clasificar == 12
    m = r.motivo_incompleto()
    assert m.count(".JPG:") == 10 and "+2 más" in m


# ---------------------------------------------------------------- organizado sin terminar: pre-chequeo

def test_pb19_en_curso_rechaza_la_subida_y_no_sube_nada(tmp_path, gcs):
    """TAMARICO: el plan se armó antes de que terminara de organizar PB19 (en_curso). La subida
    se rechaza ANTES de tocar el bucket: ni una llamada de red, nada subido."""
    v = [("1", "1"), ("19", "1")]
    _manifiesto(tmp_path, v)
    _salida(tmp_path, v)
    import sqlite3
    from atom_core.manifiesto import NOMBRE_CARPETA_MANIFIESTO, NOMBRE_FICHERO_MANIFIESTO
    ruta = tmp_path / NOMBRE_CARPETA_MANIFIESTO / NOMBRE_FICHERO_MANIFIESTO
    con = sqlite3.connect(ruta)
    con.execute("UPDATE imagenes SET estado='en_curso' WHERE pb='19'")
    con.commit()
    con.close()
    prov = ProveedorFalso()
    with pytest.raises(sr.OrganizadoSinTerminarError, match="PB19"):
        sr.subir_resultado(tmp_path, 7, sr.MODO_NORMAL, auth=None, proveedor=prov, concurrency=1)
    assert not prov.calls  # nada se subió


def test_organizado_sin_terminar_vacio_cuando_todo_hecho(tmp_path, gcs):
    v = [("1", "1")]
    _manifiesto(tmp_path, v)
    _salida(tmp_path, v)
    assert sr.organizado_sin_terminar(tmp_path) == ""




# ---------------------------------------------------------------- QA: md5 412, CSV, urgencia, ajenas

def test_412_con_md5_distinto_es_fallo_visible(tmp_path, monkeypatch):
    plan = _plan(tmp_path, ARBOL)
    ya = plan.items[0]
    remotos = {i.remote: cu.RemoteObject(i.remote, i.size) for i in plan.items}
    remotos[ya.remote] = cu.RemoteObject(ya.remote, ya.size, md5="AAAAAAAAAAAAAAAAAAAAAA==")  # mismo tamaño, otro contenido
    prov = OAuthProv()
    prov.listar_remotos = lambda prefix: remotos
    instalar(monkeypatch, Falso(lambda ll: [hecho(saltados_412=len(plan.items))]))
    _no_red(monkeypatch)
    r = cu.upload_plan(plan, prov, remotos={}, manifest=cu.Manifest(tmp_path / "m.json"))
    assert [f[0] for f in r.failed] == [ya.remote] and "md5" in r.failed[0][1]
    assert r.conflictos_412 == [ya.remote] and not r.ok


def test_pb_sin_csv_bloquea_antes_del_plan(tmp_path, gcs):
    v = [("1", "1"), ("2", "1")]
    _manifiesto(tmp_path, v)
    _salida(tmp_path, v)
    (tmp_path / "CSVs" / "PB2_V1_meta.csv").unlink()
    (tmp_path / "CSVs" / "PB2_V1_location.csv").unlink()
    assert "PB2 sin CSV" in sr.organizado_sin_terminar(tmp_path)
    prov = ProveedorFalso()
    with pytest.raises(sr.OrganizadoSinTerminarError, match="PB2 sin CSV"):
        sr.subir_resultado(tmp_path, 7, sr.MODO_NORMAL, auth=None, proveedor=prov, concurrency=1)
    assert not prov.calls


def test_urgencia_sin_crop_locales_no_falla_por_falta_rgb_en_bucket():
    local = [_item("RGB/PB1/PB1_V1/DJI_0001_W.JPG"), _item("TERMICA/PB1/PB1_V1/DJI_0001_T.tiff")]
    subido = [local[1]]  # urgencia: solo la térmica; sin _CROP no hay RGB en el bucket
    g = _verif(subido, _bucket(subido), normal=False, locales=local)["PB1"]
    assert g["estado"] == sr.PB_OK and not g["motivo_par"]
    # con _CROP local sí se exige RGB en el bucket
    local2 = [*local, _item("RGB/PB1/PB1_V1/DJI_0001_W_CROP.JPG")]
    g2 = _verif(subido, _bucket(subido), normal=False, locales=local2)["PB1"]
    assert g2["estado"] == sr.PB_FALLO and "falta RGB en el bucket" in g2["motivo_par"]


def test_vetadas_no_bloquean_pero_pendientes_de_otra_ejecucion_si(tmp_path):
    """Multi-día: lo pendiente/fallido de una ejecución anterior (otro origen) bloquea igual;
    solo las vetadas «No se sobrescribe…» son un rechazo deliberado."""
    import sqlite3
    from atom_core.manifiesto import NOMBRE_CARPETA_MANIFIESTO, NOMBRE_FICHERO_MANIFIESTO
    v = [("1", "1")]
    _manifiesto(tmp_path, v)  # tanda actual: origen "/origen"
    ruta = tmp_path / NOMBRE_CARPETA_MANIFIESTO / NOMBRE_FICHERO_MANIFIESTO
    con = sqlite3.connect(ruta)
    ins = ("INSERT INTO imagenes (ruta_origen, clave, tipo, pb, vuelo, ruta_salida_original, unassigned, "
           "estado, motivo_fallo) VALUES (?,?,?,?,?,?,0,?,?)")
    con.execute(ins, ("/origen/c.jpg", "kx3", "RGB", "1", "1", "/s/c", "fallido",
                      "No se sobrescribe /s/c: ya existe y pertenece a otra imagen"))
    con.commit()
    assert sr.imagenes_sin_terminar(tmp_path) == (0, [], "")
    con.execute(ins, ("/otra_tanda/a.jpg", "kx1", "RGB", "7", "1", "/s/a", "pendiente", None))
    con.commit()
    assert sr.imagenes_sin_terminar(tmp_path) == (1, ["PB7"], "")
    con.execute(ins, ("/origen/d.jpg", "kx4", "RGB", "1", "1", "/s/d", "pendiente", None))
    con.commit()
    con.close()
    assert sr.imagenes_sin_terminar(tmp_path) == (2, ["PB1", "PB7"], "")


def test_multidia_pendiente_de_ayer_bloquea_con_pb3(tmp_path):
    import sqlite3
    from atom_core.manifiesto import Manifiesto, NOMBRE_CARPETA_MANIFIESTO, NOMBRE_FICHERO_MANIFIESTO
    ruta = tmp_path / NOMBRE_CARPETA_MANIFIESTO / NOMBRE_FICHERO_MANIFIESTO
    ruta.parent.mkdir(parents=True)
    m = Manifiesto(ruta)
    m.crear_esquema()
    ayer = m.abrir_ejecucion("/ayer", "3.4.115")
    hoy = m.abrir_ejecucion("/hoy", "3.4.115")
    con = m._conexion()
    ins = ("INSERT INTO imagenes (ruta_origen, clave, tipo, pb, vuelo, ruta_salida_original, unassigned, "
           "estado, ejecucion_id) VALUES (?,?,?,?,?,?,0,?,?)")
    with con:
        con.execute(ins, ("/ayer/a.jpg", "k1", "RGB", "3", "1", "/s/a", "pendiente", ayer))
        con.execute(ins, ("/hoy/b.jpg", "k2", "RGB", "4", "1", "/s/b", "hecho", hoy))
    m.cerrar()
    assert sr.imagenes_sin_terminar(tmp_path) == (1, ["PB3"], "")
    assert "PB3" in sr.organizado_sin_terminar(tmp_path)


def test_pb_1_2_sin_termica_no_se_cuela_por_pb1_completo():
    items = _par(1, 2, 2) + [_item(f"RGB/PB1_2/PB1_2_V1/DJI_{i:04d}_W.JPG") for i in range(2)]
    assert set(sr.contar_pares(i.remote[len(PREF):] for i in items)) == {"PB1", "PB1_2"}
    g = _verif(items, _bucket(items))
    assert g["PB1"]["estado"] == sr.PB_OK
    assert g["PB1_2"]["estado"] == sr.PB_FALLO and "falta térmica" in g["PB1_2"]["motivo_par"]
    pbs, _ = sr.comprobar_pbs([("1", "1"), ("1_2", "1")], items, None, PREF)
    assert pbs == ["PB1_2"]


def test_csv_prechequeo_solo_si_meta_location_activo(tmp_path, gcs):
    v = [("1", "1")]
    _manifiesto(tmp_path, v)
    _salida(tmp_path, v, csv=False)
    assert "PB1 sin CSV" in sr.organizado_sin_terminar(tmp_path)
    assert sr.organizado_sin_terminar(tmp_path, exigir_csv=False) == ""
    # comprobar_pbs: con CSV exigido falta el del vuelo; desactivado, no se exige
    items = _par(1, 1, 1)
    assert sr.comprobar_pbs(v, items, {}, PREF)[1] == ["PB1_V1"]
    assert sr.comprobar_pbs(v, items, {}, PREF, exigir_csv=False)[1] == []
    r = sr.subir_resultado(tmp_path, 7, sr.MODO_NORMAL, auth=None, proveedor=ProveedorFalso(),
                           concurrency=1, exigir_csv=False)
    assert sr.AVISO_CSV_DESACTIVADO in r.avisos and r.csv_faltantes == []
    with pytest.raises(sr.OrganizadoSinTerminarError, match="PB1 sin CSV"):
        sr.subir_resultado(tmp_path, 7, sr.MODO_NORMAL, auth=None, proveedor=ProveedorFalso(), concurrency=1)


def test_multivuelo_falta_solo_csv_de_v2_bloquea_nombrando_pbx_v2(tmp_path, gcs):
    v = [("1", "1"), ("1", "2")]
    _manifiesto(tmp_path, v)
    _salida(tmp_path, v)
    (tmp_path / "CSVs" / "PB1_V2_meta.csv").unlink()
    (tmp_path / "CSVs" / "PB1_V2_location.csv").unlink()
    assert sr._pbs_sin_csv_local(tmp_path) == ["PB1"]
    assert sr.organizado_sin_terminar(tmp_path)
    items = _par(1, 1, 1)
    frescos = {f"{PREF}CSVs/PB1_V1_meta.csv": cu.RemoteObject(f"{PREF}CSVs/PB1_V1_meta.csv", 1)}
    assert sr.comprobar_pbs(v, items, frescos, PREF)[1] == ["PB1_V2"]


def test_comprobar_pbs_marca_pb_sin_termica():
    items = _par(1, 2, 2) + _par(2, 3, 0)
    pbs, _ = sr.comprobar_pbs([("1", "1"), ("2", "1")], items, None, PREF)
    assert pbs == ["PB2"]


def test_412_sin_md5_local_no_se_acepta_por_tamano(tmp_path, monkeypatch):
    plan = _plan(tmp_path, ARBOL)
    ya = plan.items[0]
    remotos = {i.remote: cu.RemoteObject(i.remote, i.size) for i in plan.items}
    remotos[ya.remote] = cu.RemoteObject(ya.remote, ya.size, md5="AAAAAAAAAAAAAAAAAAAAAA==")
    ya.local.unlink()  # no se puede calcular el md5 local
    prov = OAuthProv()
    prov.listar_remotos = lambda prefix: remotos
    instalar(monkeypatch, Falso(lambda ll: [hecho(saltados_412=len(plan.items))]))
    _no_red(monkeypatch)
    r = cu.upload_plan(plan, prov, remotos={}, manifest=cu.Manifest(tmp_path / "m.json"))
    assert ya.remote in [f[0] for f in r.failed] and ya.remote in r.conflictos_412 and not r.ok
