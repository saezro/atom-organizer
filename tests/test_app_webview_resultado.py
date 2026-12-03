"""`Api.resultado_*` y el disparo automático al terminar un run. Sin red ni hilos reales."""
from __future__ import annotations

import threading

import pytest

import app_webview as aw
from atom_core import cola_subidas, subida_resultado as sr
from atom_core.google_auth import AuthError


@pytest.fixture(autouse=True)
def sin_cliente_oauth(monkeypatch):
    from atom_core import cloud_config
    monkeypatch.setattr(cloud_config, "load_client", lambda base_dir=None: None)


_HiloReal = threading.Thread  # el original, antes de que la fixture `api` lo sustituya


class _HiloInmediato:
    def __init__(self, target=None, args=(), kwargs=None, daemon=None, **_):
        self._t, self._a, self._k = target, args, kwargs or {}

    def start(self):
        self._t(*self._a, **self._k)


class _AuthPwd:
    es_password = True

    def is_logged_in(self):
        return True


def _marcar_organizado(raiz):
    (raiz / ".organizado").mkdir(exist_ok=True)
    (raiz / ".organizado" / "manifiesto.db").write_bytes(b"x")


@pytest.fixture
def api(monkeypatch, tmp_path):
    a = aw.Api(broker=True)
    monkeypatch.setattr(aw.threading, "Thread", _HiloInmediato)
    monkeypatch.setattr(a, "_get_auth", lambda **k: _AuthPwd())
    monkeypatch.setattr(a, "cloud_asegurar_estado", lambda: {})
    # Con hilos síncronos el vigía de aplazados dormiría de verdad: se prueba aparte.
    monkeypatch.setattr(a, "_armar_vigia_aplazados", lambda incompleto=False: None)
    monkeypatch.setattr(cola_subidas, "_ruta_cola", lambda: tmp_path / "cola.json")
    # El ciclo de reconexión real duerme y reintenta: aquí no corre (ver `sin_ciclo`).
    a.ciclos = []
    monkeypatch.setattr(aw, "_ciclo_comprobacion_arranque", lambda x: a.ciclos.append(x))
    a.eventos = []
    monkeypatch.setattr(a, "_push_resultado", a.eventos.append)
    _marcar_organizado(tmp_path)  # contrato: resultado_subir resuelve la raíz (con manifiesto)
    return a


def _resumen(modo, ok=True, cancelado=False):
    r = sr.ResumenResultado(modo=modo, prefijo="P/")
    r.cancelado = cancelado
    if not ok:
        r.fallidas = [("P/x", "boom")]
    return r


def test_urgencia_con_seguir_en_normal_encadena_los_dos_modos(api, monkeypatch, tmp_path):
    modos = []
    monkeypatch.setattr(sr, "subir_resultado", lambda destino, iid, modo, auth, **kw: modos.append(modo) or _resumen(modo))
    r = api.resultado_subir(str(tmp_path), 7, "urgencia", True)
    assert r == {"started": True}
    assert modos == ["urgencia", "normal"]
    dones = [e for e in api.eventos if e["kind"] == "done"]
    assert [d["modo"] for d in dones] == ["urgencia", "normal"]
    assert dones[0]["continua"] is True and dones[1]["continua"] is False


def test_si_urgencia_falla_no_sigue_en_normal(api, monkeypatch, tmp_path):
    modos = []
    monkeypatch.setattr(sr, "subir_resultado", lambda d, i, modo, a, **kw: modos.append(modo) or _resumen(modo, ok=False))
    api.resultado_subir(str(tmp_path), 7, "urgencia", True)
    assert modos == ["urgencia"]
    assert [e for e in api.eventos if e["kind"] == "done"][0]["continua"] is False


def test_encadenado_ok_lanza_resto_y_loguea(api, monkeypatch, tmp_path, caplog):
    modos = []
    monkeypatch.setattr(sr, "subir_resultado", lambda d, i, modo, a, **kw: modos.append(modo) or _resumen(modo))
    with caplog.at_level("INFO"):
        api.resultado_subir(str(tmp_path), 7, "urgencia", True)
    assert modos == ["urgencia", "normal"]
    msgs = [r.getMessage() for r in caplog.records]
    assert sum("resto en cola" in m for m in msgs) == 1 and sum("arranca el resto" in m for m in msgs) == 1
    assert api._subiendo_resultado is False  # una sola subida a la vez, liberada al final


def test_encadenado_con_fallos_no_lanza_resto_y_avisa(api, monkeypatch, tmp_path):
    modos = []
    monkeypatch.setattr(sr, "subir_resultado", lambda d, i, modo, a, **kw: modos.append(modo) or _resumen(modo, ok=False))
    api.resultado_subir(str(tmp_path), 7, "urgencia", True)
    assert modos == ["urgencia"]
    assert {"kind": "aviso", "text": "Resto no lanzado: urgentes con 1 fallos"} in api.eventos


def test_encadenado_cancelado_no_lanza_resto(api, monkeypatch, tmp_path):
    modos = []
    monkeypatch.setattr(sr, "subir_resultado", lambda d, i, modo, a, **kw: modos.append(modo) or _resumen(modo, cancelado=True))
    api.resultado_subir(str(tmp_path), 7, "urgencia", True)
    assert modos == ["urgencia"]
    assert any(e["kind"] == "aviso" and "Resto no lanzado" in e["text"] for e in api.eventos)


def test_desmarcar_el_resto_durante_urgentes_no_lo_lanza(api, monkeypatch, tmp_path):
    modos = []

    def sube(d, i, modo, a, **kw):
        modos.append(modo)
        assert api.resultado_encadenar(False) == {"ok": True, "activo": False}
        return _resumen(modo)
    monkeypatch.setattr(sr, "subir_resultado", sube)
    api.resultado_subir(str(tmp_path), 7, "urgencia", True)
    assert modos == ["urgencia"]
    assert api.resultado_encadenar(True)["ok"] is False  # sin subida en curso


def test_encadenar_sin_fase_de_resto_devuelve_ok_false_y_no_hace_push(api, monkeypatch, tmp_path):
    res = []

    def sube(d, i, modo, a, **kw):
        n = len(api.eventos)
        res.append((api.resultado_encadenar(False), len(api.eventos) - n))
        return _resumen(modo)
    monkeypatch.setattr(sr, "subir_resultado", sube)
    api.resultado_subir(str(tmp_path), 7, "urgencia", False)
    assert res[0][0]["ok"] is False and res[0][1] == 0
    assert [e for e in api.eventos if e["kind"] == "start"][0]["resto"] is False
    api.eventos.clear()
    api.resultado_subir(str(tmp_path), 7, "urgencia", True)
    assert [e for e in api.eventos if e["kind"] == "start"][0]["resto"] is True


def test_rechaza_modo_inspeccion_o_carpeta_invalidos(api, tmp_path):
    assert api.resultado_subir(str(tmp_path), 7, "rapido")["started"] is False
    assert "inspección" in api.resultado_subir(str(tmp_path), None)["reason"]
    assert "carpeta" in api.resultado_subir(str(tmp_path / "no-existe"), 7)["reason"]


def test_no_arranca_dos_a_la_vez(api, monkeypatch, tmp_path):
    api._subiendo_resultado = True
    r = api.resultado_subir(str(tmp_path), 7)
    assert r["started"] is False and "en curso" in r["reason"]


@pytest.fixture
def sin_ciclo(api):
    return api.ciclos


def _http(code):
    import urllib.error
    return urllib.error.HTTPError("http://x", code, "x", {}, None)


def test_fallo_de_red_se_encola_y_avisa_en_cola(api, monkeypatch, tmp_path, sin_ciclo):
    import urllib.error

    def falla(*a, **k):
        raise urllib.error.URLError("sin red")
    monkeypatch.setattr(sr, "subir_resultado", falla)
    api.resultado_subir(str(tmp_path), 7, "urgencia", True)
    err = [e for e in api.eventos if e["kind"] == "error"]
    assert err and err[0]["text"] == aw.MSG_SUBIDA_EN_COLA
    jobs = cola_subidas.pendientes()
    assert len(jobs) == 1 and jobs[0]["tipo"] == "resultado" and jobs[0]["inspeccion_id"] == 7
    assert api._subiendo_resultado is False
    assert api._sin_conexion() is True and len(sin_ciclo) == 1  # banner + reconexión


@pytest.mark.parametrize("exc_factory", [
    lambda: TimeoutError("t"),
    lambda: AuthError("Sin conexión con la Suite"),  # se construye con causa abajo
    lambda: _http(503),
])
def test_timeout_5xx_y_authError_por_red_se_encolan(api, monkeypatch, tmp_path, sin_ciclo, exc_factory):
    import urllib.error

    def falla(*a, **k):
        exc = exc_factory()
        if isinstance(exc, AuthError):
            raise exc from urllib.error.URLError("dns")
        raise exc
    monkeypatch.setattr(sr, "subir_resultado", falla)
    api.resultado_subir(str(tmp_path), 7, "urgencia", True)
    assert len(cola_subidas.pendientes()) == 1


@pytest.mark.parametrize("code", [401, 403])
def test_401_403_no_se_encolan_y_piden_sesion(api, monkeypatch, tmp_path, sin_ciclo, code):
    def falla(*a, **k):
        raise AuthError("Sesión caducada, vuelve a entrar con tu usuario") from _http(code)
    monkeypatch.setattr(sr, "subir_resultado", falla)
    api.resultado_subir(str(tmp_path), 7, "urgencia", True)
    err = [e for e in api.eventos if e["kind"] == "error"]
    assert err and "Sesión caducada" in err[0]["text"] and "Inicia sesión" in err[0]["text"]
    assert cola_subidas.pendientes() == []
    assert api._sin_conexion() is False and sin_ciclo == []
    assert api._credencial.actual()["estado"] == "sin-credencial"


def test_estado_sin_conexion_encola_sin_intentar_la_red(api, monkeypatch, tmp_path):
    from atom_core.credencial import ESTADO_SIN_CONEXION
    api._credencial.registrar(ESTADO_SIN_CONEXION, "sin red")
    monkeypatch.setattr(sr, "subir_resultado", lambda *a, **k: pytest.fail("no debe tocar la red"))
    r = api.resultado_subir(str(tmp_path), 7, "urgencia", True)
    assert r["started"] is False and r["encolado"] is True and r["reason"] == aw.MSG_SUBIDA_EN_COLA
    assert len(cola_subidas.pendientes()) == 1


def test_auto_subir_offline_avisa_en_cola(api, tmp_path):
    from atom_core.credencial import ESTADO_SIN_CONEXION
    api._credencial.registrar(ESTADO_SIN_CONEXION, "sin red")
    api._auto_subir_resultado({"destino": str(tmp_path), "inspeccion_id": 7}, {"status": "ok"})
    assert {"kind": "aviso", "text": aw.MSG_SUBIDA_EN_COLA} in api.eventos


def test_fallidas_por_red_no_consumen_intentos_ni_se_descartan(api, monkeypatch, tmp_path, sin_ciclo):
    def sube(d, i, modo, a, **kw):
        r = sr.ResumenResultado(modo=modo, prefijo="P/")
        r.fallidas = [("P/x", "error sending request: connection timed out")]
        return r
    monkeypatch.setattr(sr, "subir_resultado", sube)
    for _ in range(aw.MAX_INTENTOS_RESULTADO + 1):
        api._credencial.registrar("ok")
        api.resultado_subir(str(tmp_path), 7, "urgencia", False)
    jobs = cola_subidas.pendientes()
    assert len(jobs) == 1 and jobs[0].get("intentos", 0) == 0


def test_error_de_auth_sin_red_ni_codigo_tampoco_se_encola(api, monkeypatch, tmp_path, sin_ciclo):
    def falla(*a, **k):
        raise AuthError("Planta no encontrada")
    monkeypatch.setattr(sr, "subir_resultado", falla)
    api.resultado_subir(str(tmp_path), 7, "urgencia", True)
    assert cola_subidas.pendientes() == []


def test_subida_ok_descarta_el_job_encolado(api, monkeypatch, tmp_path):
    cola_subidas.encolar(str(tmp_path), "@resultado", 7, tipo="resultado")
    monkeypatch.setattr(sr, "subir_resultado", lambda d, i, modo, a, **kw: _resumen(modo))
    api.resultado_subir(str(tmp_path), 7, "urgencia", False)
    assert cola_subidas.pendientes() == []


def test_error_de_modo_google_es_visible_no_silencioso(api, monkeypatch, tmp_path):
    def no_pwd(*a, **k):
        raise sr.SubidaResultadoError("Subir el resultado al bucket exige entrar con usuario y contraseña de ATOM Suite.")
    monkeypatch.setattr(sr, "subir_resultado", no_pwd)
    api.resultado_subir(str(tmp_path), 7)
    assert any(e["kind"] == "error" and "usuario y contraseña" in e["text"] for e in api.eventos)
    assert cola_subidas.pendientes() == []  # un error de modo no se reintenta solo


def test_cancelar_activa_la_bandera(api):
    assert api.resultado_cancelar() == {"ok": True}
    assert api._cancel_resultado is True


def test_auto_dispara_urgencia_con_seguir_en_normal(api, monkeypatch, tmp_path):
    llamadas = []
    monkeypatch.setattr(api, "resultado_subir", lambda *a, **k: llamadas.append((a, k)) or {"started": True})
    api._auto_subir_resultado({"destino": str(tmp_path), "inspeccion_id": 7}, {"status": "ok"})
    assert llamadas == [((str(tmp_path), 7, "urgencia", True), {})]


def test_auto_sin_inspeccion_avisa_y_no_sube(api, monkeypatch, tmp_path):
    monkeypatch.setattr(api, "resultado_subir", lambda *a, **k: pytest.fail("no debe subir"))
    api._auto_subir_resultado({"destino": str(tmp_path)}, {"status": "ok"})
    assert api.eventos and api.eventos[0]["kind"] == "aviso" and "inspección" in api.eventos[0]["text"]


def test_auto_run_con_errores_no_sube_ni_avisa(api, monkeypatch, tmp_path):
    monkeypatch.setattr(api, "resultado_subir", lambda *a, **k: pytest.fail("no debe subir"))
    api._auto_subir_resultado({"destino": str(tmp_path), "inspeccion_id": 7}, {"status": "error"})
    assert api.eventos == []


def test_cloud_drenar_ignora_jobs_de_resultado_y_los_lanza_aparte(api, monkeypatch, tmp_path):
    from atom_core.credencial import ESTADO_OK
    monkeypatch.setattr(api._credencial, "actual", lambda: {"estado": ESTADO_OK})
    cola_subidas.encolar(str(tmp_path), "@resultado", 7, tipo="resultado")
    llamadas = {"crudo": 0, "resultado": []}
    monkeypatch.setattr(api, "cloud_upload", lambda *a, **k: llamadas.__setitem__("crudo", llamadas["crudo"] + 1) or {"started": True})
    monkeypatch.setattr(api, "resultado_subir", lambda *a, **k: llamadas["resultado"].append(a) or {"started": True})
    assert api.cloud_drenar() == {"lanzados": 1}
    assert llamadas["crudo"] == 0 and llamadas["resultado"] == [(str(tmp_path), 7, "urgencia", True)]


def test_get_auth_que_lanza_no_arranca_ni_deja_la_bandera(api, monkeypatch, tmp_path):
    def boom(**k):
        raise RuntimeError("sin credencial")
    monkeypatch.setattr(api, "_get_auth", boom)
    r = api.resultado_subir(str(tmp_path), 7)
    assert r["started"] is False and "sin credencial" in r["reason"]
    assert api._subiendo_resultado is False


def test_oserror_local_no_se_encola_y_es_visible(api, monkeypatch, tmp_path):
    def falla(*a, **k):
        raise FileNotFoundError("falta.tif")
    monkeypatch.setattr(sr, "subir_resultado", falla)
    api.resultado_subir(str(tmp_path), 7)
    assert any(e["kind"] == "error" and "FileNotFoundError" in e["text"] for e in api.eventos)
    assert cola_subidas.pendientes() == []
    assert api._subiendo_resultado is False


def test_error_de_red_se_encola_para_reintento(api, monkeypatch, tmp_path):
    def falla(*a, **k):
        raise ConnectionError("sin red")
    monkeypatch.setattr(sr, "subir_resultado", falla)
    api.resultado_subir(str(tmp_path), 7)
    assert any(e["kind"] == "error" and e["text"] == aw.MSG_SUBIDA_EN_COLA for e in api.eventos)
    assert len(cola_subidas.pendientes()) == 1


class _ReporterFalso:
    activo = True

    def __init__(self, falla=False):
        self.llamadas, self.falla = [], falla

    def progreso(self, s):
        if self.falla:
            raise RuntimeError("suite caida")
        self.llamadas.append(s)

    def fin(self, **kw):
        pass


def _estado(**extra):
    return {"fase": "urgentes", "urgentes": {"hechos": 2, "total": 5}, "resto": {"hechos": 1, "total": 3},
            "mbps": 9.0, "prefix": "P/", "bytes_done": 100, "bytes_total": 900, "eta": 42.0, **extra}


def test_progreso_del_resultado_va_a_la_telemetria_con_totales_y_eta(api, monkeypatch, tmp_path):
    rep = _ReporterFalso()
    monkeypatch.setattr(api, "_telemetria_resultado_iniciar", lambda i, f, *a: rep)

    def falso(destino, iid, modo, auth, on_estado=None, **kw):
        on_estado(_estado())
        return _resumen(modo)

    monkeypatch.setattr(sr, "subir_resultado", falso)
    api.resultado_subir(str(tmp_path), 7, "urgencia", False)
    assert rep.llamadas == [{"files_done": 3, "files_total": 8, "bytes_done": 100,
                             "bytes_total": 900, "eta": 42.0}]
    assert any(e["kind"] == "estado" and e["prefix"] == "P/" for e in api.eventos)


def test_fallo_de_telemetria_no_rompe_la_subida(api, monkeypatch, tmp_path):
    monkeypatch.setattr(api, "_telemetria_resultado_iniciar", lambda i, f, *a: _ReporterFalso(falla=True))

    def falso(destino, iid, modo, auth, on_estado=None, **kw):
        on_estado(_estado())
        return _resumen(modo)

    monkeypatch.setattr(sr, "subir_resultado", falso)
    api.resultado_subir(str(tmp_path), 7, "urgencia", False)
    assert [e["kind"] for e in api.eventos].count("done") == 1
    assert not [e for e in api.eventos if e["kind"] == "error"]


# ---- credencial (Google / password / Pi / sin login) -------------------------------
class _AuthGoogle:
    es_password = False
    es_google = True

    class identity:  # noqa: N801
        email = "u@aerotools.es"


class _AuthPi:
    es_password = False
    es_google = False
    es_broker = True


def test_credencial_password_y_google_ok(api, monkeypatch):
    assert api.resultado_credencial() == {"ok": True, "tipo": "password", "usuario": None, "reason": ""}
    monkeypatch.setattr(api, "_get_auth", lambda **k: _AuthGoogle())
    r = api.resultado_credencial()
    assert r["ok"] and r["tipo"] == "google" and r["usuario"] == "u@aerotools.es"


def test_credencial_pi_rechazada_y_sin_login(api, monkeypatch):
    monkeypatch.setattr(api, "_get_auth", lambda **k: _AuthPi())
    r = api.resultado_credencial()
    assert not r["ok"] and r["tipo"] is None and "Pi" in r["reason"]
    monkeypatch.setattr(api, "_get_auth", lambda **k: None)
    r = api.resultado_credencial()
    assert not r["ok"] and "sesión" in r["reason"]


def test_subir_con_google_arranca(api, monkeypatch, tmp_path):
    monkeypatch.setattr(api, "_get_auth", lambda **k: _AuthGoogle())
    monkeypatch.setattr(sr, "subir_resultado", lambda d, i, modo, a, **kw: _resumen(modo))
    assert api.resultado_subir(str(tmp_path), 7, "urgencia", False) == {"started": True}


def test_subir_sin_login_o_pi_no_crea_run_ni_cola(api, monkeypatch, tmp_path):
    iniciados = []
    monkeypatch.setattr(api, "_telemetria_resultado_iniciar", lambda *a: iniciados.append(a))
    for auth in (None, _AuthPi()):
        monkeypatch.setattr(api, "_get_auth", lambda auth=auth, **k: auth)
        r = api.resultado_subir(str(tmp_path), 7)
        assert r["started"] is False and r["reason"]
    assert iniciados == [] and api.eventos == [] and cola_subidas.pendientes() == []
    assert api._subiendo_resultado is False


def test_inspeccionar_destino_bridge_exige_credencial(api, monkeypatch, tmp_path):
    monkeypatch.setattr(api, "_get_auth", lambda **k: None)
    r = api.resultado_inspeccionar_destino(str(tmp_path), 7)
    assert r["ok"] is False and r["error"]


def test_prechequeo_bridge_delega_y_captura_errores(api, monkeypatch, tmp_path):
    from atom_core import prechequeo_resultado as pr
    monkeypatch.setattr(pr, "prechequear", lambda d: {"ok": True, "checks": []})
    assert api.resultado_prechequeo(str(tmp_path)) == {"ok": True, "checks": []}

    def boom(d):
        raise ValueError("roto")
    monkeypatch.setattr(pr, "prechequear", boom)
    r = api.resultado_prechequeo(str(tmp_path))
    assert r["ok"] is False and r["checks"][0]["estado"] == "error" and r["checks"][0]["detalle"] == "roto"


def test_drenar_sin_credencial_no_suma_intento_ni_descarta(api, monkeypatch, tmp_path):
    from atom_core.credencial import ESTADO_OK
    monkeypatch.setattr(api._credencial, "actual", lambda: {"estado": ESTADO_OK})
    monkeypatch.setattr(api, "_get_auth", lambda **k: None)
    cola_subidas.encolar(str(tmp_path), "@resultado", 7, tipo="resultado")
    for _ in range(sr_max()):
        assert api.cloud_drenar() == {"lanzados": 0}
    pend = cola_subidas.pendientes()
    assert len(pend) == 1 and not pend[0].get("intentos")


def sr_max():
    return aw.MAX_INTENTOS_RESULTADO + 1


def test_inspeccionar_destino_start_corre_en_hilo_y_empuja_con_token(api, monkeypatch, tmp_path):
    import threading
    llamadas = []

    def lento(destino, inspeccion_id, **_kw):
        llamadas.append((destino, inspeccion_id))
        return {"ok": True, "existe": False, "n_objetos": 0, "bytes": 0, "sobrescribe": []}

    monkeypatch.setattr(api, "resultado_inspeccionar_destino", lento)
    r = api.resultado_inspeccionar_destino_start(str(tmp_path), 7, "t1")
    assert r == {"started": True}
    for _ in range(200):
        if api.eventos:
            break
        threading.Event().wait(0.01)
    ev = api.eventos[0]
    assert ev["kind"] == "destino" and ev["token"] == "t1" and ev["ok"] is True
    assert llamadas == [(str(tmp_path), 7)]


def test_inspeccionar_destino_start_error_llega_visible_y_sin_token_se_rechaza(api, monkeypatch, tmp_path):
    import threading

    def roto(destino, inspeccion_id, **_kw):
        raise RuntimeError("bucket caído")

    monkeypatch.setattr(api, "resultado_inspeccionar_destino", roto)
    assert api.resultado_inspeccionar_destino_start(str(tmp_path), 7, "")["started"] is False
    api.resultado_inspeccionar_destino_start(str(tmp_path), 7, "t2")
    for _ in range(200):
        if api.eventos:
            break
        threading.Event().wait(0.01)
    assert api.eventos[0]["ok"] is False and "bucket caído" in api.eventos[0]["error"]


def test_inspeccionar_destino_carpeta_inexistente_error_visible_y_log(api, monkeypatch, tmp_path, caplog):
    import logging
    monkeypatch.setattr(api, "_get_auth", lambda **k: None)
    monkeypatch.setattr(sr, "credencial_resultado", lambda auth: {"ok": True})
    falsa = str(tmp_path / "CASTRUM_ORG")
    with caplog.at_level(logging.INFO):
        r = api.resultado_inspeccionar_destino(falsa, 7)
    assert r["ok"] is False
    assert r["error"] == f"La carpeta {falsa} no existe o no es accesible"
    assert any("inspeccionar_destino" in m and "FALLO" in m for m in caplog.messages)


def test_inspeccionar_destino_start_esta_en_la_allowlist_del_modo_server():
    from atom_core.webserver import METODOS_EXPUESTOS
    assert "resultado_inspeccionar_destino_start" in METODOS_EXPUESTOS
    assert callable(getattr(aw.Api, "resultado_inspeccionar_destino_start"))


def test_inspeccionar_destino_start_hilo_con_token_viejo_no_consulta_ni_empuja(api, monkeypatch, tmp_path):
    llamadas = []
    monkeypatch.setattr(api, "resultado_inspeccionar_destino",
                        lambda d, i, **_kw: llamadas.append(d) or {"ok": True})
    captura = []

    class _HiloDiferido:
        def __init__(self, target=None, **_):
            self._t = target

        def start(self):
            captura.append(self._t)

    monkeypatch.setattr(aw.threading, "Thread", _HiloDiferido)
    api.resultado_inspeccionar_destino_start(str(tmp_path), 7, "viejo")
    api.resultado_inspeccionar_destino_start(str(tmp_path), 7, "nuevo")
    for w in captura:
        w()
    assert llamadas == [str(tmp_path)]
    assert [e["token"] for e in api.eventos] == ["nuevo"]


def test_inspeccionar_destino_start_push_con_excepcion_no_rompe_el_hilo(api, monkeypatch, tmp_path, caplog):
    import logging
    monkeypatch.setattr(api, "resultado_inspeccionar_destino", lambda d, i, **_kw: {"ok": True})

    def roto(detail):
        raise RuntimeError("sink caído")

    monkeypatch.setattr(api, "_push_resultado", roto)
    with caplog.at_level(logging.ERROR):
        assert api.resultado_inspeccionar_destino_start(str(tmp_path), 7, "t9") == {"started": True}
    assert any("no se pudo empujar" in m for m in caplog.messages)


def _esperar(cond, seg=3):
    for _ in range(int(seg / 0.01)):
        if cond():
            return True
        threading.Event().wait(0.01)
    return False


def test_inspeccionar_destino_start_peticion_igual_se_adjunta_a_la_en_curso(api, monkeypatch, tmp_path):
    monkeypatch.setattr(aw.threading, "Thread", _HiloReal)
    llamadas, suelta, arrancada = [], threading.Event(), threading.Event()

    def lenta(destino, inspeccion_id, **_kw):
        llamadas.append(destino)
        arrancada.set()
        assert suelta.wait(5)
        return {"ok": True, "n_objetos": 3}

    monkeypatch.setattr(api, "resultado_inspeccionar_destino", lenta)
    assert api.resultado_inspeccionar_destino_start(str(tmp_path), 7, "a") == {"started": True}
    assert arrancada.wait(5)
    r2 = api.resultado_inspeccionar_destino_start(str(tmp_path), 7, "b")
    assert r2 == {"started": True, "adjuntada": True}
    suelta.set()
    assert _esperar(lambda: api.eventos)
    assert llamadas == [str(tmp_path)]                       # un solo recorrido
    assert [(e["kind"], e["token"]) for e in api.eventos] == [("destino", "b")]  # el último token recibe
    assert _esperar(lambda: not api._destino_en_curso)       # limpiado en finally
    # Nada se guarda: otra petición igual después lanza una inspección nueva.
    api.eventos.clear()
    api.resultado_inspeccionar_destino_start(str(tmp_path), 7, "c")
    assert _esperar(lambda: api.eventos) and len(llamadas) == 2


def test_inspeccionar_destino_start_otra_seleccion_corta_la_anterior_sin_empujar(api, monkeypatch, tmp_path):
    monkeypatch.setattr(aw.threading, "Thread", _HiloReal)
    otra = tmp_path / "otra"
    otra.mkdir()
    suelta, arrancada, paradas = threading.Event(), threading.Event(), []

    def lenta(destino, inspeccion_id, *, should_stop=None, **_kw):
        if destino == str(tmp_path):
            arrancada.set()
            assert suelta.wait(5)
            paradas.append(should_stop())
            return {"ok": False, "cancelada": True, "error": "cancelada"}
        return {"ok": True, "n_objetos": 1}

    monkeypatch.setattr(api, "resultado_inspeccionar_destino", lenta)
    api.resultado_inspeccionar_destino_start(str(tmp_path), 7, "a")
    assert arrancada.wait(5)
    api.resultado_inspeccionar_destino_start(str(otra), 7, "b")
    suelta.set()
    assert _esperar(lambda: any(e.get("kind") == "destino" for e in api.eventos) and paradas)
    assert paradas == [True]
    assert [(e["kind"], e["token"]) for e in api.eventos if e["kind"] == "destino"] == [("destino", "b")]
    assert _esperar(lambda: not api._destino_en_curso)


def test_inspeccionar_destino_start_empuja_destino_progreso_con_throttle(api, monkeypatch, tmp_path):
    def con_progreso(destino, inspeccion_id, *, on_progreso=None, **_kw):
        for n in range(1, 1001):                     # ráfaga: el throttle de 500 ms deja pasar solo el primero
            on_progreso("drive", n, None)
        on_progreso("bucket", 1000, None)
        on_progreso("comparando", 0, 1000)
        return {"ok": True}

    monkeypatch.setattr(api, "resultado_inspeccionar_destino", con_progreso)
    api.resultado_inspeccionar_destino_start(str(tmp_path), 7, "t1")
    assert _esperar(lambda: any(e["kind"] == "destino" for e in api.eventos))
    prog = [e for e in api.eventos if e["kind"] == "destino_progreso"]
    assert [(e["fase"], e["n"]) for e in prog] == [("drive", 1), ("bucket", 1000), ("comparando", 0)]
    assert all(e["token"] == "t1" and isinstance(e["t_s"], float) for e in prog)
    assert "total" not in prog[0] and prog[2]["total"] == 1000


def test_iniciar_del_run_resultado_lleva_items_y_bytes_total(api, monkeypatch, tmp_path):
    (tmp_path / "FOTOS_GENERALES").mkdir()
    (tmp_path / "FOTOS_GENERALES" / "a.jpg").write_bytes(b"x" * 10)

    class _Rep:
        activo = True

        def __init__(self):
            self.kw = None

        def iniciar(self, **kw):
            self.kw = kw

    rep = _Rep()
    monkeypatch.setattr(api, "_reporter_actual", lambda: rep)
    r = api._telemetria_resultado_iniciar(7, str(tmp_path), sr.MODO_NORMAL)
    assert r is rep
    assert rep.kw["etapa"] == "subida" and rep.kw["inspeccion_id"] == 7
    assert rep.kw["items_total"] == 1 and rep.kw["bytes_total"] == 10


def test_sin_manifiesto_no_arranca_ni_toma_lock(api, monkeypatch, tmp_path):
    sub = tmp_path / "otra" / "x"
    sub.mkdir(parents=True)
    # tmp_path tiene manifiesto: se borra para que ni la carpeta ni sus padres lo tengan
    (tmp_path / ".organizado" / "manifiesto.db").unlink()
    monkeypatch.setattr(sr, "subir_resultado", lambda *a, **k: pytest.fail("no debe subir"))
    r = api.resultado_subir(str(sub), 7)
    assert r["started"] is False and "manifiesto" in r["reason"]
    assert api._subiendo_resultado is False


def test_raiz_resuelta_se_propaga_a_subir_y_cola(api, monkeypatch, tmp_path):
    sub = tmp_path / "ESTADILLOS"
    sub.mkdir()
    vistos = []
    monkeypatch.setattr(sr, "subir_resultado", lambda destino, *a, **k: vistos.append(str(destino)) or _resumen("urgencia"))
    api.resultado_subir(str(sub), 7, "urgencia", False)
    assert vistos == [str(tmp_path.resolve())]


# --- cola: drenado completo, motivos de red/auth acotados, backoff -------------

def _fallo(motivo):
    def sube(d, i, modo, a, **kw):
        r = sr.ResumenResultado(modo=modo, prefijo="P/")
        r.fallidas = [("P/x", motivo)]
        return r
    return sube


def test_drenar_vacia_toda_la_cola_en_secuencia(api, monkeypatch, tmp_path):
    from atom_core.credencial import ESTADO_OK
    monkeypatch.setattr(api._credencial, "actual", lambda: {"estado": ESTADO_OK})
    carpetas = []
    for n in range(3):
        c = tmp_path / f"c{n}"
        c.mkdir()
        carpetas.append(str(c))
        cola_subidas.encolar(str(c), f"p{n}", 7)
    lanzadas = []

    def sube(folder, prefix=None, inspeccion_id=None, **k):
        assert not api._uploading            # nunca dos a la vez
        lanzadas.append(folder)
        api._uploading = True                # la subida «corre» y termina en el dormir
        api._cola_subidas_cerrar(k["job_cola"], None)   # el worker acabó bien
        return {"started": True}
    monkeypatch.setattr(api, "cloud_upload", sube)
    dormidas = []
    monkeypatch.setattr(aw.time, "sleep", lambda s: (dormidas.append(s), setattr(api, "_uploading", False)))
    assert api.cloud_drenar(dormir=aw.time.sleep) == {"lanzados": 3}
    assert lanzadas == carpetas and cola_subidas.pendientes() == []
    assert len(dormidas) == 3


def test_drenar_para_si_un_job_vuelve_a_fallar_por_red(api, monkeypatch, tmp_path):
    from atom_core.credencial import ESTADO_OK, ESTADO_SIN_CONEXION
    estado = {"e": ESTADO_OK}
    monkeypatch.setattr(api._credencial, "actual", lambda: {"estado": estado["e"]})
    for n in range(3):
        c = tmp_path / f"c{n}"
        c.mkdir()
        cola_subidas.encolar(str(c), f"p{n}", 7)
    lanzadas = []

    def sube(folder, **k):
        lanzadas.append(folder)
        estado["e"] = ESTADO_SIN_CONEXION    # el worker marca sin conexión al fallar
        api._cola_subidas_cerrar(k["job_cola"], "sin red")   # falla a mitad
        return {"started": True}
    monkeypatch.setattr(api, "cloud_upload", sube)
    assert api.cloud_drenar(dormir=lambda s: None) == {"lanzados": 1}
    # El job que falló a mitad NO se pierde: sigue en cola con su intento.
    pend = cola_subidas.pendientes()
    assert len(lanzadas) == 1 and len(pend) == 3
    assert [j for j in pend if j["folder"] == lanzadas[0]][0]["intentos"] == 1


@pytest.mark.parametrize("motivo", ["boom", "connection pool exhausted in parser", "disk full"])
def test_motivo_no_red_marca_intento_y_no_sin_conexion(api, monkeypatch, tmp_path, sin_ciclo, motivo):
    monkeypatch.setattr(sr, "subir_resultado", _fallo(motivo))
    api.resultado_subir(str(tmp_path), 7, "urgencia", False)
    jobs = cola_subidas.pendientes()
    assert jobs[0]["intentos"] == 1 and not jobs[0].get("no_antes")
    assert api._sin_conexion() is False and sin_ciclo == []


@pytest.mark.parametrize("motivo", [
    "operation timed out", "Connection refused", "connection reset by peer",
    "failed to lookup address information", "No such host is known. (os error 11001)",
    "os error 10060", "HTTP 503 Service Unavailable", "HTTP 429"])
def test_motivos_de_red_concretos_se_reconocen(motivo):
    assert aw._RE_MOTIVO_RED.search(motivo)


def test_motivo_de_red_repetido_aplica_backoff_exponencial_con_tope(api, monkeypatch, tmp_path, sin_ciclo):
    monkeypatch.setattr(sr, "subir_resultado", _fallo("error sending request: connection refused"))
    esperas = []
    for _ in range(12):
        api._credencial.registrar("ok")
        api.resultado_subir(str(tmp_path), 7, "urgencia", False)
        j = cola_subidas.pendientes()[0]
        esperas.append(j["no_antes"])
        assert j["intentos"] == 0
    assert j["intentos_red"] == 12
    ahora = aw.time.time()
    assert not cola_subidas.listo(j)
    assert j["no_antes"] - ahora <= cola_subidas.BACKOFF_RED_TOPE_S + 5
    # Aplazado: el drenado no lo relanza.
    monkeypatch.setattr(api._credencial, "actual", lambda: {"estado": "ok"})
    monkeypatch.setattr(api, "resultado_subir", lambda *a, **k: pytest.fail("en backoff"))
    assert api.cloud_drenar(dormir=lambda s: None) == {"lanzados": 0}


def test_backoff_crece(tmp_path):
    ruta = tmp_path / "c.json"
    j = cola_subidas.encolar(str(tmp_path), "@resultado", 7, tipo="resultado", ruta=ruta)
    s = [cola_subidas.aplazar_red(j["id"], "x", ahora=0, ruta=ruta) for _ in range(4)]
    assert s == [30, 60, 120, 240]


@pytest.mark.parametrize("motivo", ["HTTP 401 Unauthorized", "403 Forbidden", "invalid_grant", "token expired"])
def test_401_403_como_motivo_no_se_encola_y_pide_sesion(api, monkeypatch, tmp_path, sin_ciclo, motivo):
    monkeypatch.setattr(sr, "subir_resultado", _fallo(motivo))
    api.resultado_subir(str(tmp_path), 7, "urgencia", False)
    err = [e for e in api.eventos if e["kind"] == "error"]
    assert err and "Inicia sesión" in err[0]["text"]
    assert cola_subidas.pendientes() == []
    assert api._sin_conexion() is False and sin_ciclo == []
    assert api._credencial.actual()["estado"] == "sin-credencial"
