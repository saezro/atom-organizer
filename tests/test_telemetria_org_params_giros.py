"""Telemetria de escritorio: params al alta, log/giros reenviados, best-effort."""
import types

import app_webview as aw


class _Rep:
    activo = True
    ultimo_error = None

    def __init__(self):
        self.llamadas = []

    def iniciar(self, **kw):
        self.llamadas.append(("iniciar", kw))

    def log(self, msg, nivel="info"):
        self.llamadas.append(("log", msg, nivel))

    def giros(self, lista):
        self.llamadas.append(("giros", lista))

    def fin(self, **kw):
        self.llamadas.append(("fin", kw))


def _api(monkeypatch, rep):
    api = aw.Api(broker=True)
    monkeypatch.setattr(api, "_get_auth", lambda: types.SimpleNamespace(is_logged_in=lambda: True))
    monkeypatch.setattr(api, "_reporter_actual", lambda tipo="subida": rep)
    return api


def test_iniciar_manda_params_y_advanced(monkeypatch):
    rep = _Rep()
    api = _api(monkeypatch, rep)
    api._telemetria_org_iniciar("split_images", {"origen": "/x/P", "token_x": "s3"},
                                {"convert_to_tiff_rotate_auto": True})
    kw = rep.llamadas[0][1]
    assert kw["params"]["advanced"] == {"convert_to_tiff_rotate_auto": True}
    assert kw["params"]["params"]["origen"] == "/x/P"
    assert kw["params"]["params"]["token_x"] == "***"


def test_eventos_log_y_giros_van_a_la_suite_y_giros_al_cerrar(monkeypatch):
    rep = _Rep()
    api = _api(monkeypatch, rep)
    tele = api._telemetria_org_iniciar("split_images", {"origen": "/x/P"}, {})
    api._telemetria_org_evento(tele, "log", "hola")
    api._telemetria_org_evento(tele, "error", "mal")
    api._telemetria_org_evento(tele, "giros", {"giros": [{"vuelo": "PB1_V1", "grados": 90}]})
    assert ("log", "[log] hola", "info") in rep.llamadas
    assert ("log", "[error] mal", "error") in rep.llamadas
    assert not [c for c in rep.llamadas if c[0] == "giros"]
    api._telemetria_org_fin(tele)
    tipos = [c[0] for c in rep.llamadas]
    assert tipos.index("giros") < tipos.index("fin")


def test_fallo_de_la_suite_no_rompe_y_avisa(monkeypatch, caplog):
    rep = _Rep()
    api = _api(monkeypatch, rep)
    tele = api._telemetria_org_iniciar("split_images", {"origen": "/x/P"}, {})

    def boom(*a, **k):
        raise RuntimeError("suite caida")
    rep.log = boom
    with caplog.at_level("WARNING"):
        api._telemetria_org_evento(tele, "log", "x")  # no lanza
    assert any("suite caida" in r.getMessage() for r in caplog.records)
