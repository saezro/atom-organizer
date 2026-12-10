"""Recolector único de avisos (`atom_core.avisos`): categorías, severidades, tope y CSV."""
import csv
import dataclasses

from atom_core import avisos as av
from atom_core.avisos import Recolector
from atom_core.cierre import (PREFIJO_ERROR, PREFIJO_SIN_FICHERO, PREFIJO_SIN_FICHERO_ANTERIORES,
                              contar_errores_extra,
                              separar_problemas, verificar)
from atom_core.manifiesto import Manifiesto

from tests.test_cierre_organizado import _cfg, _crear_fichero, _fila_rgb


def _por_codigo(rec):
    return {c["codigo"]: c for c in rec.lista()}


def test_deduplica_por_codigo_y_topa_ejemplos_a_10():
    rec = Recolector()
    for i in range(25):
        rec.agregar("sin_fichero_destino", 1, f"/o/img_{i}.jpg")
    cats = rec.lista()
    assert len(cats) == 1
    assert cats[0]["n"] == 25
    assert len(cats[0]["ejemplos"]) == av.MAX_EJEMPLOS == 10


def test_misma_emision_repetida_no_cuenta_dos_veces():
    # El índice y el cierre dicen lo mismo (con o sin salto de línea/prefijo/viñeta).
    rec = Recolector()
    linea = "AVISO: día 2026-01-02 sin estadillo (30 fotos) → irán a SIN_ORDENAR"
    rec.set_fase(1)  # índice
    rec.agregar_texto("\n" + linea + "\n")
    rec.set_fase(2)  # cierre: eco del mismo aviso
    rec.agregar_texto(linea)
    rec.agregar_texto("  - " + linea[len("AVISO: "):])
    c = _por_codigo(rec)["dias_sin_estadillo"]
    assert c["n"] == 30 and c["ejemplos"] == ["2026-01-02 (30 fotos)"]
    # otro día sí suma
    rec.agregar_texto("AVISO: día 2026-01-03 sin estadillo (5 fotos) → irán a SIN_ORDENAR")
    assert _por_codigo(rec)["dias_sin_estadillo"]["n"] == 35


def test_mismas_lineas_en_la_misma_fase_son_grupos_distintos_y_suman():
    # SIN_ORDENAR idéntico por grupos distintos; `omitidas:{n}` y `nodisp:{n}` con la misma cifra.
    rec = Recolector()
    rec.set_fase(1)
    for _ in range(3):
        rec.agregar_texto("AVISO: 7 fotos quedan en SIN_ORDENAR sin decisión (fuera; confianza 0.2: x)")
        rec.agregar_texto("AVISO: 4 imágenes omitidas por estar aún copiándose/subiendo (tamaño 0): a.jpg. Se recogerán")
        rec.agregar_texto("AVISO: 2 fichero(s) no estaban disponibles en el origen")
    c = _por_codigo(rec)
    assert c["sin_ordenar"]["n"] == 21 and c["omitidas_copiandose"]["n"] == 12 and c["no_disponibles"]["n"] == 6
    # y el eco en otra fase no suma
    rec.set_fase(2)
    rec.agregar_texto("AVISO: 7 fotos quedan en SIN_ORDENAR sin decisión (fuera; confianza 0.2: x)")
    assert _por_codigo(rec)["sin_ordenar"]["n"] == 21


def test_error_sin_codigo_va_a_error_general():
    rec = Recolector()
    rec.agregar_texto("ERROR: no se pudo escribir el manifiesto en /d/m.db: disco lleno")
    rec.agregar_texto("\nERROR: Fase T: excepción ValueError: boom\n")
    c = _por_codigo(rec)["error_general"]
    assert c["severidad"] == av.ERROR and c["n"] == 2
    assert any("manifiesto" in e for e in c["ejemplos"]) and any("Fase T" in e for e in c["ejemplos"])
    assert rec.n_errores() == 1


def test_vinetas_sin_clasificar_bajo_cabecera_de_errores_no_se_pierden():
    rec = Recolector()
    rec.agregar_texto("\nHA HABIDO ERRORES: el cierre encontró imágenes que NO se han procesado:\n"
                      "  - algo raro que nadie clasificó\n")
    c = _por_codigo(rec)["error_general"]
    assert c["n"] == 1 and "algo raro" in c["ejemplos"][0]


def test_colision_cuenta_destinos_en_ambas_lineas():
    rec = Recolector()
    rec.agregar_texto("[colisión] 2 destino(s) ya ocupados por otra imagen: 5 imagen(es) NO se escribieron para no sobrescribir")
    rec.agregar_texto("[colisión] 3 destino(s) recibieron imágenes de MÁS de un origen distinto: a, b, c")
    assert _por_codigo(rec)["colision_destino"]["n"] == 5


def test_csv_con_nombre_unico_si_ya_existe(tmp_path):
    rec = Recolector()
    rec.agregar("sin_fichero_destino", 1, "/x")
    r1 = rec.escribir_csv(str(tmp_path), "20260101_101010_123")
    r2 = rec.escribir_csv(str(tmp_path), "20260101_101010_123")
    assert r1 != r2 and csv_existe(r1) and csv_existe(r2)


def csv_existe(ruta):
    import os
    return os.path.exists(ruta)


def test_detalle_completo_al_csv_y_panel_con_diez(tmp_path):
    rec = Recolector()
    rec.agregar_texto("ERROR: Sin fichero en destino: 30 imágenes sin fichero en destino [40 rutas]. Ejemplos: a")
    rutas = [f"/o/{i}.jpg: 'hecho' pero /d/{i}.jpg no existe" for i in range(40)]
    import json
    rec.agregar_texto(av.STATS_AVISOS_DETALLE_PREFIX + json.dumps({"codigo": "sin_fichero_destino", "detalle": rutas}))
    c = _por_codigo(rec)["sin_fichero_destino"]
    assert c["n"] == 30 and len(c["ejemplos"]) == 10
    ruta = rec.escribir_csv(str(tmp_path), "r")
    with open(ruta, newline="", encoding="utf-8-sig") as fh:
        filas = [f for f in csv.reader(fh) if f[1] == "sin_fichero_destino"]
    assert len(filas) == 41 - 1  # cabecera aparte: 40 rutas


def test_severidades():
    rec = Recolector()
    rec.agregar_texto(f"{PREFIJO_ERROR}{PREFIJO_SIN_FICHERO}500 imágenes sin fichero en destino. Ejemplos: a")
    rec.agregar_texto("[colisión] 2 destino(s) recibieron imágenes de varios orígenes")
    rec.agregar_texto("AVISO: 4 imágenes omitidas por estar aún copiándose/subiendo (tamaño 0): a.jpg. Se recogerán")
    rec.agregar_texto("AVISO: 7 fotos quedan en SIN_ORDENAR sin decisión (fuera; confianza 0.2: x)")
    rec.agregar_texto("AVISO: 2 JPG sin EOI útil en la cola (posible truncado en origen): a.jpg. El decode")
    rec.agregar_texto("[AVISO] 3 JPEG(s) RGB rechazados antes de procesar: truncados")
    rec.agregar_texto("A: 1 imágenes JPG térmicas pero 0 TIFF. No coinciden.".replace("A: ", "PB1/V1: "))
    # ruido técnico: info, nunca amarillo
    rec.agregar_texto("[paralelismo] bajo a 3 trabajadores")
    rec.agregar_texto("Indice: sin respuesta de /x/a.jpg tras 30 s; se marca como lenta")
    rec.agregar_texto("[reintento] otra vez")
    rec.agregar_texto("AVISO: Make ilegible en 2 ficheros (se indexan igualmente): a.jpg")
    rec.agregar_texto("AVISO: consenso de giro dudoso en PB1 RGB: x")
    rec.agregar_texto("AVISO: PB1 V1: el ángulo de giro cambia de 0º a 90º")
    rec.agregar_texto("AVISO: Índice · 3 térmicas (T) sin su RGB (W) pareja (se organizan igual). Por vuelo: x.")
    rec.agregar_texto("Revisión del índice · aplicada recomendación: 3 fotos → PB1")
    sev = {c["codigo"]: c["severidad"] for c in rec.lista()}
    assert sev["sin_fichero_destino"] == sev["colision_destino"] == av.ERROR
    for cod in ("omitidas_copiandose", "sin_ordenar", "jpg_truncados", "discrepancia_vuelo"):
        assert sev[cod] == av.AVISO, cod
    for cod in ("paralelismo", "espera_lectura", "reintento", "make_ilegible", "giro_dudoso",
                "cambio_angulo", "t_sin_rgb", "revision_aplicada"):
        assert sev[cod] == av.INFO, cod
    assert _por_codigo(rec)["jpg_truncados"]["n"] == 5  # EOI + rechazadas, una sola categoría
    # lo pintable nunca incluye info
    assert {c["severidad"] for c in rec.visibles()} == {av.ERROR, av.AVISO}
    assert rec.n_errores() == 2 and rec.n_avisos() == 4


def test_no_dji_solo_jpg_es_aviso():
    rec = Recolector()
    rec.agregar_texto("\nAVISO: 5 ficheros no DJI ignorados (quedan en origen): a.jpg, b.xml, c.txt [JPG: 2]\n")
    c = _por_codigo(rec)
    assert c["no_dji_jpg"]["severidad"] == av.AVISO and c["no_dji_jpg"]["n"] == 2
    assert c["no_dji_otros"]["severidad"] == av.INFO and c["no_dji_otros"]["n"] == 3
    rec2 = Recolector()
    rec2.agregar_texto("AVISO: 2 ficheros no DJI ignorados (quedan en origen): a.xml, b.txt [JPG: 0]")
    assert "no_dji_jpg" not in _por_codigo(rec2)


def test_errores_del_indice_recogen_ejemplos_del_bloque():
    rec = Recolector()
    rec.agregar_texto("\nHa habido 2 error(es) en el Índice: 2 fichero(s) no se han podido leer:\n"
                      "  - /a.jpg: ilegible\n  - /b.jpg: ilegible\n")
    c = _por_codigo(rec)["error_lectura_indice"]
    assert c["severidad"] == av.ERROR and c["n"] == 2 and c["ejemplos"] == ["/a.jpg: ilegible", "/b.jpg: ilegible"]


def test_aviso_desconocido_no_se_pierde():
    rec = Recolector()
    rec.agregar_texto("AVISO: algo que nadie clasificó")
    c = _por_codigo(rec)["aviso_general"]
    assert c["severidad"] == av.AVISO and "algo que nadie clasificó" in c["ejemplos"][0]


def test_csv_con_cabecera_y_detalle_completo(tmp_path):
    rec = Recolector()
    for i in range(12):
        rec.agregar("sin_fichero_destino", 1, f"/o/img_{i}.jpg")
    rec.agregar_texto("[paralelismo] x")
    ruta = rec.escribir_csv(str(tmp_path / "dest"), "20260101_101010")
    assert ruta.endswith("LOGS/AVISOS_20260101_101010.csv") or ruta.endswith("LOGS\\AVISOS_20260101_101010.csv")
    with open(ruta, newline="", encoding="utf-8-sig") as fh:
        filas = list(csv.reader(fh))
    assert filas[0] == ["severidad", "codigo", "categoria", "n", "ejemplo", "accion"]
    sin = [f for f in filas[1:] if f[1] == "sin_fichero_destino"]
    assert len(sin) == 12 and sin[0][0] == "error" and sin[0][3] == "12"  # el CSV NO topa a 10
    assert any(f[1] == "paralelismo" and f[0] == "info" for f in filas[1:])  # info solo en CSV


def test_csv_sin_nada_no_escribe(tmp_path):
    assert Recolector().escribir_csv(str(tmp_path), "x") is None


def test_payload_y_cabecera():
    rec = Recolector()
    rec.agregar_texto("AVISO: día 2026-01-02 sin estadillo (3 fotos) → irán a SIN_ORDENAR")
    p = rec.payload("/o/LOGS/AVISOS_1.csv")
    assert p["n_avisos"] == 1 and p["n_errores"] == 0 and p["avisos_csv"].endswith("AVISOS_1.csv")
    assert av.texto_cabecera(0, 3) == "⚠ 3 tipos de aviso"
    assert av.texto_cabecera(2, 3) == "✖ 2 errores"
    assert av.texto_cabecera(0, 0) == ""


def test_cierre_agrupa_hecho_sin_fichero_en_un_unico_error(tmp_path):
    """Antes: hasta 3 líneas (sin ERROR) por imagen. Ahora UNA línea ERROR agrupada."""
    destino = tmp_path / "destino"
    man = Manifiesto(tmp_path / "m.db")
    man.crear_esquema()
    man.insertar_muchas([_fila_rgb(destino, f"/origen/{i}.JPG", "PB1", "V01") for i in range(6)])
    for fila in man.todas():
        man.marcar_hecha(fila["id"], verificacion="ok")   # 'hecho' sin crear ningún fichero
    cfg = dataclasses.replace(_cfg(destino), input_folder="/origen")
    problemas = verificar(man, cfg)
    sin = [p for p in problemas if PREFIJO_SIN_FICHERO in p]
    assert len(sin) == 1 and sin[0].startswith(PREFIJO_ERROR) and "6 imágenes sin fichero en destino" in sin[0]
    errores, avisos_ = separar_problemas(problemas)
    assert sin[0] in errores and contar_errores_extra(errores) == 1
    rec = Recolector()
    for p in problemas:
        rec.agregar_texto(p)
    c = _por_codigo(rec)["sin_fichero_destino"]
    assert c["severidad"] == av.ERROR and c["n"] == 6
    man.cerrar()


def test_cierre_pendientes_es_error_contado(tmp_path):
    destino = tmp_path / "destino"
    man = Manifiesto(tmp_path / "m.db")
    man.crear_esquema()
    man.insertar_muchas([_fila_rgb(destino, "/origen/A.JPG", "PB1", "V01"),
                         _fila_rgb(destino, "/origen/B.JPG", "PB1", "V01")])
    f0 = man.todas()[0]
    _crear_fichero(f0["ruta_salida_original"])
    man.marcar_hecha(f0["id"], verificacion="ok")
    problemas = verificar(man, dataclasses.replace(_cfg(destino), input_folder="/origen"))
    errores, _ = separar_problemas(problemas)
    assert len(errores) == 1 and "siguen 'pendiente'/'en_curso'" in errores[0]
    # no suma al n_fallos del marcador (no sale de `fallido`); el rojo lo da la categoría del recolector
    assert contar_errores_extra(errores) == 0
    rec = Recolector()
    rec.agregar_texto(errores[0])
    assert _por_codigo(rec)["cierre_pendientes"]["severidad"] == av.ERROR
    man.cerrar()


# --- run_task: el recolector llega en `done`, el CSV se escribe y `[paralelismo]` no ensucia el log ---
import csv as _csv  # noqa: E402

from atom_core import organize  # noqa: E402
from atom_core.paralelismo import _trazar  # noqa: E402
from utils import RenameImagesConfig  # noqa: E402


class _HostFalso:
    def __init__(self, acciones):
        self._acciones = acciones

    def correr(self, cfg, pcb, pbar, psum):
        for accion in self._acciones:
            accion(pcb, pbar, psum)


def _run(monkeypatch, tmp_path, acciones):
    monkeypatch.setitem(organize._TASKS, "avisos_test", ("correr", RenameImagesConfig))
    monkeypatch.setattr(organize, "HeadlessHost", lambda: _HostFalso(acciones))
    monkeypatch.setattr(organize, "_comprobar_rust", lambda emit: True)  # sin wheel atom_rs en CI
    eventos = []
    organize.run_task("avisos_test", {"output_folder": str(tmp_path)}, lambda k, p=None: eventos.append((k, p)))
    return eventos


def test_done_trae_avisos_por_categoria_y_csv(monkeypatch, tmp_path):
    def acciones(pcb, pbar, psum):
        for i in range(40):  # 40 líneas, 2 categorías
            pcb.emit(f"\nAVISO: día 2026-01-{i % 28 + 1:02d} sin estadillo (2 fotos) → irán a SIN_ORDENAR\n")
        pcb.emit("\nAVISO: 3 imágenes omitidas por estar aún copiándose/subiendo (tamaño 0): a.jpg. Se recogerán\n")
        _trazar("[paralelismo] bajo a %d trabajadores", 3)

    eventos = _run(monkeypatch, tmp_path, [acciones])
    assert not [p for k, p in eventos if k == "error"], eventos[-3:]
    done = [p for k, p in eventos if k == "done"][0]
    assert done["status"] == "warning"
    assert done["n_avisos"] == 2 and done["n_errores"] == 0 and done["warnings"] == 2   # categorías, no 41 líneas
    assert {a["codigo"] for a in done["avisos"]} == {"dias_sin_estadillo", "omitidas_copiandose"}
    assert all(len(a["ejemplos"]) <= 10 for a in done["avisos"])
    assert done["avisos_csv"] and done["avisos_csv"].replace("\\", "/").count("/LOGS/AVISOS_") == 1
    with open(done["avisos_csv"], newline="", encoding="utf-8-sig") as fh:
        filas = list(_csv.reader(fh))
    assert filas[0][0] == "severidad" and any(f[1] == "paralelismo" for f in filas[1:])
    # el ruido técnico no llega al log crudo del modal
    logs = " ".join(str(p) for k, p in eventos if k in ("log", "summary"))
    assert "[paralelismo]" not in logs


def test_error_estructurado_pone_el_run_en_rojo(monkeypatch, tmp_path):
    def acciones(pcb, pbar, psum):
        pcb.emit("\nERROR: Sin fichero en destino: 9 imágenes sin fichero en destino. Ejemplos: x\n")

    eventos = _run(monkeypatch, tmp_path, [acciones])
    done = [p for k, p in eventos if k == "done"][0]
    assert done["status"] == "errors" and done["n_errores"] == 1
    assert done["avisos"][0]["codigo"] == "sin_fichero_destino"


def test_pendientes_sin_vuelo_siguen_siendo_aviso(tmp_path):
    """Fotos sin asignar pueden quedar pendientes a propósito (por colocar): no se suben a error."""
    destino = tmp_path / "destino"
    man = Manifiesto(tmp_path / "m.db")
    man.crear_esquema()
    man.insertar_muchas([dataclasses.replace(_fila_rgb(destino, "/origen/A.JPG", "PB1", "V01"),
                                             unassigned=True, pb=None, vuelo=None)])
    errores, avisos_ = separar_problemas(verificar(man, dataclasses.replace(_cfg(destino), input_folder="/origen")))
    assert errores == [] and any("sin asignar" in a for a in avisos_)
    rec = Recolector()
    rec.agregar_texto(avisos_[0])
    assert _por_codigo(rec)["pendientes_sin_asignar"]["severidad"] == av.AVISO
    man.cerrar()


def _man_con_hechas(tmp_path, destino, origenes):
    man = Manifiesto(tmp_path / "m.db")
    man.crear_esquema()
    man.insertar_muchas([_fila_rgb(destino, o, "PB1", "V01") for o in origenes])
    for fila in man.todas():
        man.marcar_hecha(fila["id"], verificacion="ok")
    return man


def test_filas_de_tandas_anteriores_sin_fichero_no_son_error(tmp_path):
    destino = tmp_path / "destino"
    man = _man_con_hechas(tmp_path, destino, ["/origen/A.JPG", "/origen/B.JPG", "/anterior/C.JPG", "/anterior/D.JPG"])
    for fila in man.todas():
        if fila["ruta_origen"].startswith("/origen/"):
            _crear_fichero(fila["ruta_salida_original"])
    detalle = {}
    problemas = verificar(man, dataclasses.replace(_cfg(destino), input_folder="/origen"), detalle=detalle)
    errores, avisos_ = separar_problemas(problemas)
    assert not [e for e in errores if PREFIJO_SIN_FICHERO in e]
    ant = [a for a in avisos_ if PREFIJO_SIN_FICHERO_ANTERIORES in a]
    assert len(ant) == 1 and "2 imágenes de tandas anteriores sin fichero" in ant[0]
    assert len(detalle["sin_fichero_anteriores"]) == 2 and "sin_fichero_destino" not in detalle
    rec = Recolector()
    for p in problemas:
        rec.agregar_texto(p)
    c = _por_codigo(rec)
    assert "sin_fichero_destino" not in c
    assert c["sin_fichero_anteriores"]["severidad"] == av.AVISO and c["sin_fichero_anteriores"]["n"] == 2
    man.cerrar()


def test_sin_fichero_cuenta_imagenes_y_detalle_lleva_todas_las_rutas(tmp_path):
    destino = tmp_path / "destino"
    man = Manifiesto(tmp_path / "m.db")
    man.crear_esquema()
    man.insertar_muchas([_fila_rgb(destino, f"/origen/{i}.JPG", "PB1", "V01",
                                   ruta_salida_crop=str(destino / f"crop_{i}.jpg")) for i in range(5)])
    for fila in man.todas():   # cada imagen con 2 salidas rotas (original + crop)
        man.marcar_hecha(fila["id"], verificacion="ok")
    detalle = {}
    problemas = verificar(man, dataclasses.replace(_cfg(destino), input_folder="/origen"), detalle=detalle)
    linea = [p for p in problemas if PREFIJO_SIN_FICHERO in p][0]
    assert "5 imágenes sin fichero en destino" in linea and "[10 rutas" in linea
    assert len(detalle["sin_fichero_destino"]) == 10   # el CSV lleva TODAS (no 3)
    man.cerrar()


# --- cola: resumen único «N errores · M tipos de aviso» y status errors != HECHO limpio ---
def _cerrar_en_cola(monkeypatch, tmp_path, done):
    import app_webview
    from atom_core import cola_organizar as E
    monkeypatch.setattr(E, "_ruta_cola", lambda: tmp_path / "cola_org.json")
    job = E.encolar({"origen": "/o", "destino": "/d"})["job"]
    api = app_webview.Api.__new__(app_webview.Api)
    monkeypatch.setattr(app_webview.Api, "_cola_subir_resultado", lambda *a, **k: None, raising=False)
    api._cola_cerrar_trabajo(job["id"], done, [], {})
    return E.obtener(job["id"])


def test_cola_resumen_una_sola_fuente_y_errors_no_es_hecho(monkeypatch, tmp_path):
    j = _cerrar_en_cola(monkeypatch, tmp_path, {
        "status": "errors", "errors": 1, "warnings": 7, "n_errores": 1, "n_avisos": 2,
        "n_procesadas": 9, "n_total": 10, "elapsed": 3})
    assert j["estado"] == "error" and "Terminado con errores" in j["error"]
    assert j["resumen"] == "9 de 10 imágenes · 1 error · 2 tipos de aviso · 3 s."
    assert "con error" not in j["resumen"]


def test_cola_warning_sigue_siendo_hecho(monkeypatch, tmp_path):
    j = _cerrar_en_cola(monkeypatch, tmp_path, {
        "status": "warning", "errors": 0, "warnings": 2, "n_errores": 0, "n_avisos": 2,
        "n_procesadas": 10, "n_total": 10})
    assert j["estado"] == "hecho" and j["resumen"] == "10 de 10 imágenes · 2 tipos de aviso."
