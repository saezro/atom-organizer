"""Foto persistente del estado vivo (`estado_proceso`), cola de subidas desde la pestaña
«Proceso» y rechazo de subir un destino a medio organizar. Sin red ni hilos reales."""
from __future__ import annotations

import json

import pytest

import app_webview as aw
from atom_core import cola_subidas, estado_proceso as ep
from atom_core import lock_destino, subida_resultado as sr


class Reloj:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def _ep(tmp_path, reloj=None):
    reloj = reloj or Reloj()
    return ep.EstadoProceso(tmp_path / "e.json", reloj=reloj, ahora=lambda: 1000.0 + reloj.t), reloj


def _leer(tmp_path):
    return json.loads((tmp_path / "e.json").read_text(encoding="utf-8"))


def test_snapshot_resultado_con_por_pb_y_escritura_atomica(tmp_path):
    e, _ = _ep(tmp_path)
    e.actualizar("atom:resultado", {"kind": "start", "modo": "urgencia"})
    e.actualizar("atom:resultado", {
        "kind": "estado", "etapa": "urgentes", "modo": "normal", "urgentes": {"hechos": 3, "total": 10},
        "resto": {"hechos": 1, "total": 5}, "por_pb": [{"pb": "PB1", "ficheros_hechos": 3, "ficheros_total": 10}],
        "fichero_actual": "a.tiff", "eta": 42, "mbps": 80.0, "fallidas": 1})
    p = e.snapshot()["procesos"]["resultado"]
    assert p["estado"] == ep.EN_CURSO and p["fase"] == "urgentes"
    assert (p["hechos"], p["total"]) == (4, 15) and p["por_pb"][0]["pb"] == "PB1"
    assert p["fichero_actual"] == "a.tiff" and p["fallidas"] == 1
    assert _leer(tmp_path)["procesos"]["resultado"]["fase"] == "urgentes"  # el cambio de fase se guardó ya
    assert not list(tmp_path.glob("*.tmp"))  # tmp + os.replace: no deja temporales


def test_escritura_como_mucho_cada_2s_salvo_cambio_de_fase(tmp_path):
    e, reloj = _ep(tmp_path)
    est = {"kind": "estado", "etapa": "urgentes", "modo": "urgencia", "urgentes": {"hechos": 1, "total": 9}, "resto": {}}
    e.actualizar("atom:resultado", {"kind": "start"})
    e.actualizar("atom:resultado", est)                      # cambio de fase: se guarda
    reloj.t += 0.5
    e.actualizar("atom:resultado", {**est, "urgentes": {"hechos": 2, "total": 9}})
    assert _leer(tmp_path)["procesos"]["resultado"]["hechos"] == 1   # dentro de 2 s: no se escribe
    reloj.t += 2.0
    e.actualizar("atom:resultado", {**est, "urgentes": {"hechos": 5, "total": 9}})
    assert _leer(tmp_path)["procesos"]["resultado"]["hechos"] == 5   # pasaron 2 s: se escribe
    reloj.t += 0.1
    e.actualizar("atom:resultado", {**est, "etapa": "verificando", "urgentes": {"hechos": 9, "total": 9}})
    assert _leer(tmp_path)["procesos"]["resultado"]["fase"] == "verificando"  # fase nueva: inmediato


def test_volcar_escribe_lo_pendiente(tmp_path):
    e, reloj = _ep(tmp_path)
    est = {"kind": "estado", "etapa": "urgentes", "modo": "urgencia", "urgentes": {"hechos": 1, "total": 9}, "resto": {}}
    e.actualizar("atom:resultado", est)
    reloj.t += 0.2
    e.actualizar("atom:resultado", {**est, "urgentes": {"hechos": 8, "total": 9}})
    e.volcar()
    assert _leer(tmp_path)["procesos"]["resultado"]["hechos"] == 8


def test_organizar_fases_stats_y_fin(tmp_path):
    e, _ = _ep(tmp_path)
    e.actualizar("atom:progress", {"kind": "plan", "data": ["Índice", "Apply"]})
    e.actualizar("atom:progress", {"kind": "phase", "data": {"index": 2, "total": 2, "name": "Apply"}})
    e.actualizar("atom:progress", {"kind": "stats", "data": {"phase_name": "Apply", "done": 7, "total": 20}})
    p = e.snapshot()["procesos"]["organizar"]
    assert (p["fase"], p["hechos"], p["total"], p["estado"]) == ("Apply", 7, 20, ep.EN_CURSO)
    e.actualizar("atom:progress", {"kind": "done", "data": {"status": "ok"}})
    assert e.snapshot()["procesos"]["organizar"]["estado"] == ep.TERMINADO
    assert _leer(tmp_path)["procesos"]["organizar"]["estado"] == ep.TERMINADO


def test_resultado_done_no_ok_queda_incompleta_con_motivo(tmp_path):
    e, _ = _ep(tmp_path)
    e.actualizar("atom:resultado", {"kind": "start"})
    e.actualizar("atom:resultado", {"kind": "done", "continua": True, "ok": True})
    assert e.snapshot()["procesos"]["resultado"]["estado"] == ep.EN_CURSO   # le queda el resto
    e.actualizar("atom:resultado", {"kind": "done", "continua": False, "ok": False,
                                    "motivo": "2 ficheros sin clasificar, no subidos."})
    p = e.snapshot()["procesos"]["resultado"]
    assert p["estado"] == ep.INCOMPLETA and p["ok"] is False and "sin clasificar" in p["motivo"]


def test_crudos_ignora_el_scope_estadillo_y_sigue_stats(tmp_path):
    e, _ = _ep(tmp_path)
    e.actualizar("atom:cloud", {"kind": "start", "scope": "estadillo"})
    assert "crudos" not in e.snapshot()["procesos"]
    e.actualizar("atom:cloud", {"kind": "start", "files": 10, "bytes": 99})
    e.actualizar("atom:cloud", {"kind": "stats", "files_done": 4, "files_total": 10, "mbps": 50, "fichero_actual": "x"})
    p = e.snapshot()["procesos"]["crudos"]
    assert (p["hechos"], p["total"], p["fichero_actual"]) == (4, 10, "x")


def test_huerfano_en_curso_se_marca_interrumpido_al_arrancar(tmp_path):
    e, _ = _ep(tmp_path)
    e.actualizar("atom:resultado", {"kind": "start"})
    e.actualizar("atom:progress", {"kind": "plan", "data": []})
    e.actualizar("atom:progress", {"kind": "done", "data": {"status": "ok"}})   # este SÍ terminó
    e.volcar()
    nuevo = ep.EstadoProceso(tmp_path / "e.json")           # otro arranque de la app
    procesos = nuevo.snapshot()["procesos"]
    assert procesos["resultado"]["estado"] == ep.INTERRUMPIDO and procesos["resultado"]["mensaje"]
    assert procesos["organizar"]["estado"] == ep.TERMINADO
    assert _leer(tmp_path)["procesos"]["resultado"]["estado"] == ep.INTERRUMPIDO   # y queda escrito


def test_fichero_corrupto_se_aparta_y_avisa(tmp_path):
    (tmp_path / "e.json").write_text("{no json", encoding="utf-8")
    nuevo = ep.EstadoProceso(tmp_path / "e.json")
    assert nuevo.snapshot()["procesos"] == {} and nuevo.snapshot()["avisos"]
    assert list(tmp_path.glob("e.json.corrupto-*"))


def test_evento_raro_no_lanza(tmp_path):
    e, _ = _ep(tmp_path)
    e.actualizar("atom:resultado", {"kind": "estado", "urgentes": "no es un dict"})
    e.actualizar("canal:desconocido", {"kind": "x"})
    e.actualizar("atom:progress", None)


# ---- Api -----------------------------------------------------------------

@pytest.fixture
def api(monkeypatch, tmp_path):
    monkeypatch.setattr(cola_subidas, "_ruta_cola", lambda: tmp_path / "cola.json")
    a = aw.Api(broker=True)
    monkeypatch.setattr(a, "cola_listar", lambda **k: {"ok": True, "jobs": []})
    return a


def test_proceso_actual_devuelve_foto_y_colas(api, tmp_path):
    cola_subidas.encolar(str(tmp_path), "@resultado", 7, tipo=cola_subidas.TIPO_RESULTADO)
    api._push_resultado({"kind": "start"})
    api._push_resultado({"kind": "estado", "etapa": "urgentes", "modo": "urgencia",
                         "urgentes": {"hechos": 2, "total": 4}, "resto": {}, "por_pb": []})
    r = api.proceso_actual()
    assert r["ok"] and r["snapshot"]["procesos"]["resultado"]["hechos"] == 2
    assert len(r["cola_subidas"]["pendientes"]) == 1 and r["cola_organizar"]["ok"]
    assert set(r["vivo"]) == {"organizar", "resultado", "crudos"}


def test_proceso_actual_tras_reinicio_marca_interrumpido(monkeypatch, tmp_path):
    monkeypatch.setattr(cola_subidas, "_ruta_cola", lambda: tmp_path / "cola.json")
    a = aw.Api(broker=True)
    a._push_resultado({"kind": "start"})
    a._estado_proceso().volcar()
    b = aw.Api(broker=True)                                   # arranque nuevo
    monkeypatch.setattr(b, "cola_listar", lambda **k: {"ok": True, "jobs": []})
    assert b.proceso_actual()["snapshot"]["procesos"]["resultado"]["estado"] == ep.INTERRUMPIDO


def test_cola_subidas_quitar_y_reintentar(api, monkeypatch, tmp_path):
    j = cola_subidas.encolar(str(tmp_path), "@resultado", 7, tipo=cola_subidas.TIPO_RESULTADO)
    cola_subidas.agotar(j["id"], "boom", aw.MAX_INTENTOS_RESULTADO)
    lanzado = []
    monkeypatch.setattr(api, "_lanzar_drenado", lambda: lanzado.append(1))
    monkeypatch.setattr(api._credencial, "actual", lambda: {"estado": aw.ESTADO_OK})
    assert api.cola_subidas_reintentar(j["id"]) == {"ok": True, "lanzado": True}
    job = cola_subidas.pendientes()[0]
    assert job["intentos"] == 0 and job["ultimo_error"] == "" and lanzado == [1]
    assert api.cola_subidas_quitar(j["id"]) == {"ok": True}
    assert cola_subidas.pendientes() == []
    assert api.cola_subidas_quitar(j["id"])["ok"] is False
    assert api.cola_subidas_reintentar("nope")["ok"] is False


def test_reintentar_sin_sesion_no_lanza_y_lo_dice(api, monkeypatch, tmp_path):
    j = cola_subidas.encolar(str(tmp_path), "@resultado", 7, tipo=cola_subidas.TIPO_RESULTADO)
    monkeypatch.setattr(api._credencial, "actual", lambda: {"estado": aw.ESTADO_SIN_CREDENCIAL})
    r = api.cola_subidas_reintentar(j["id"])
    assert r["ok"] and r["lanzado"] is False and r["aviso"]


def test_no_se_quita_una_subida_en_curso(api, tmp_path):
    j = cola_subidas.encolar(str(tmp_path), "@resultado", 7, tipo=cola_subidas.TIPO_RESULTADO)
    api.__dict__["_jobs_subida_activos"] = {j["id"]}
    assert api.cola_subidas_quitar(j["id"])["ok"] is False and len(cola_subidas.pendientes()) == 1


def test_agotado_no_lo_relanza_el_drenado(api, monkeypatch, tmp_path):
    j = cola_subidas.encolar(str(tmp_path), "@resultado", 7, tipo=cola_subidas.TIPO_RESULTADO)
    cola_subidas.agotar(j["id"], "x", aw.MAX_INTENTOS_RESULTADO)
    monkeypatch.setattr(api._credencial, "actual", lambda: {"estado": aw.ESTADO_OK})
    monkeypatch.setattr(api, "resultado_subir", lambda *a, **k: pytest.fail("agotado: no se relanza solo"))
    assert api.cloud_drenar(dormir=lambda s: None) == {"lanzados": 0}


def test_trabajo_en_curso_para_confirmar_el_cierre(api):
    assert api._trabajo_en_curso() == []
    api._running, api._subiendo_resultado, api._uploading = True, True, True
    assert len(api._trabajo_en_curso()) == 3


def test_metodos_nuevos_expuestos_en_modo_servidor():
    from atom_core.webserver import METODOS_EXPUESTOS
    assert {"proceso_actual", "cola_subidas_quitar", "cola_subidas_reintentar"} <= METODOS_EXPUESTOS
    for m in ("proceso_actual", "cola_subidas_quitar", "cola_subidas_reintentar"):
        assert callable(getattr(aw.Api, m))


# ---- subida y run.lock -----------------------------------------------------

def _organizado(raiz):
    (raiz / ".organizado").mkdir(exist_ok=True)
    (raiz / ".organizado" / "manifiesto.db").write_bytes(b"x")


def test_resultado_subir_rechaza_destino_con_run_lock_tomado(api, monkeypatch, tmp_path):
    _organizado(tmp_path)
    monkeypatch.setattr(sr, "subir_resultado", lambda *a, **k: pytest.fail("no debe subir"))
    lock = lock_destino.adquirir(str(tmp_path))
    try:
        r = api.resultado_subir(str(tmp_path), 7, "urgencia", False)
    finally:
        lock_destino.liberar(lock)
    assert r["started"] is False and r["destino_ocupado"] is True
    assert "se está organizando" in r["reason"]
    assert cola_subidas.pendientes() == []      # rechazada: ni siquiera se encola


def test_cloud_upload_rechaza_destino_con_run_lock_tomado(api, tmp_path):
    lock = lock_destino.adquirir(str(tmp_path))
    try:
        r = api.cloud_upload(str(tmp_path))
    finally:
        lock_destino.liberar(lock)
    assert r["started"] is False and r["destino_ocupado"] is True and "organizando" in r["reason"]
    assert api._uploading is False


def test_drenar_no_gasta_intentos_con_destino_ocupado(api, monkeypatch, tmp_path):
    _organizado(tmp_path)
    j = cola_subidas.encolar(str(tmp_path), "@resultado", 7, tipo=cola_subidas.TIPO_RESULTADO)
    monkeypatch.setattr(api._credencial, "actual", lambda: {"estado": aw.ESTADO_OK})
    monkeypatch.setattr(api, "_armar_vigia_aplazados", lambda incompleto=False: None)
    lock = lock_destino.adquirir(str(tmp_path))
    try:
        for _ in range(4):
            api.cloud_drenar(dormir=lambda s: None)
    finally:
        lock_destino.liberar(lock)
    assert cola_subidas.pendientes()[0]["id"] == j["id"] and cola_subidas.pendientes()[0]["intentos"] == 0


def test_se_encola_al_empezar_y_se_descarta_solo_con_ok(api, monkeypatch, tmp_path):
    _organizado(tmp_path)
    class _Hilo:
        def __init__(self, target=None, **_): self._t = target
        def start(self): self._t()
    monkeypatch.setattr(aw.threading, "Thread", _Hilo)
    monkeypatch.setattr(api, "_get_auth", lambda **k: type("A", (), {"es_password": True, "es_google": False, "identity": None})())
    visto = {}

    def sube(d, i, modo, a, **kw):
        visto["en_cola_durante"] = len(cola_subidas.pendientes())   # ya encolada MIENTRAS sube
        r = sr.ResumenResultado(modo=modo, prefijo="P/")
        r.sin_clasificar = 2
        r.sin_clasificar_lista = [{"ruta": "x", "motivo": "m"}]
        return r
    monkeypatch.setattr(sr, "subir_resultado", sube)
    api.resultado_subir(str(tmp_path), 7, "urgencia", False)
    assert visto["en_cola_durante"] == 1
    jobs = cola_subidas.pendientes()   # sin clasificar: NO ok -> sigue en la cola, agotado y con el motivo
    assert len(jobs) == 1 and jobs[0]["intentos"] >= aw.MAX_INTENTOS_RESULTADO
    assert "sin clasificar, no subidos" in jobs[0]["ultimo_error"]
    monkeypatch.setattr(sr, "subir_resultado", lambda d, i, modo, a, **kw: sr.ResumenResultado(modo=modo, prefijo="P/"))
    api.resultado_subir(str(tmp_path), 7, "urgencia", False)
    assert cola_subidas.pendientes() == []   # ok=True: se descarta


def test_error_tras_done_incompleto_no_pisa_incompleta(tmp_path):
    e, _ = _ep(tmp_path)
    e.actualizar("atom:resultado", {"kind": "start"})
    e.actualizar("atom:resultado", {"kind": "done", "ok": False, "motivo": "Faltan PB: PB2."})
    e.actualizar("atom:resultado", {"kind": "error", "text": "boom"})
    p = e.snapshot()["procesos"]["resultado"]
    assert p["estado"] == ep.INCOMPLETA and p["motivo"] == "Faltan PB: PB2." and "boom" in p["mensaje"]


def test_proceso_actual_no_consume_avisos_de_la_cola(tmp_path, monkeypatch):
    from atom_core import cola_organizar
    cola_subidas._AVISOS[:] = ["cola corrupta apartada"]
    try:
        a = aw.Api.__new__(aw.Api)
        monkeypatch.setattr(a, "_cola_asegurar_iniciada", lambda: None, raising=False)
        monkeypatch.setattr(cola_organizar, "listar", lambda: [])
        a._cola_pausada, a._cola_hilo, a._job_actual = False, None, None
        assert a.cola_listar(consumir_avisos=False)["avisos"] == ["cola corrupta apartada"]
        assert a.cola_listar()["avisos"] == ["cola corrupta apartada"]   # sigue llegando a la cola
        assert a.cola_listar()["avisos"] == []                            # y entonces sí se consume
    finally:
        cola_subidas._AVISOS.clear()


def test_cerrar_para_actualizar_marca_el_cierre_sin_confirmacion(monkeypatch):
    class _Hilo:
        def __init__(self, *a, **k): pass
        def start(self): pass
    monkeypatch.setattr(aw.threading, "Thread", _Hilo)
    a = aw.Api.__new__(aw.Api)
    assert a._cerrando_por_actualizacion is False
    a._cerrar_para_actualizar()
    assert a._cerrando_por_actualizacion is True  # `_confirmar_cierre` lo lee y deja cerrar
