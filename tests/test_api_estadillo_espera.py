import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

import app_webview
import exif as exif_mod
from atom_core import google_auth as google_auth_mod

_TZ = ZoneInfo("Europe/Madrid")


@pytest.fixture
def api():
    return app_webview.Api()


def _esperar_calculo(api, timeout=2.0):
    fin = time.monotonic() + timeout
    while time.monotonic() < fin:
        estado = api.estadillo_espera_estado()
        if not estado.get("fotos", {}).get("calculando", False):
            return estado
        time.sleep(0.01)
    raise AssertionError("el calculo EXIF no termino a tiempo")


def test_estado_sin_iniciar(api):
    assert api.estadillo_espera_estado() == {"esperando": False, "caducado": False}


def test_iniciar_calcula_fotos_en_hilo_aparte(api, monkeypatch, tmp_path):
    monkeypatch.setattr(
        exif_mod, "rango_horas_exif",
        lambda carpeta: (3, "2026-09-20T08:00:00", "2026-09-20T09:10:00"),
    )

    res = api.estadillo_espera_iniciar(str(tmp_path), {"planta": "KL05"})
    assert res == {"ok": True}

    estado = _esperar_calculo(api)
    assert estado["esperando"] is True
    assert estado["caducado"] is False
    assert estado["fotos"] == {
        "total": 3, "primera": "2026-09-20T08:00:00",
        "ultima": "2026-09-20T09:10:00", "calculando": False,
    }
    assert estado["inspeccion"] == {"planta": "KL05"}
    assert estado["recibido"] is False
    assert "red" in estado
    assert "ips" in estado["red"]


def test_cancelar_deja_de_esperar(api, monkeypatch, tmp_path):
    monkeypatch.setattr(exif_mod, "rango_horas_exif", lambda carpeta: (0, None, None))
    api.estadillo_espera_iniciar(str(tmp_path), {})
    _esperar_calculo(api)

    api.estadillo_espera_cancelar()

    assert api.estadillo_espera_estado() == {"esperando": False, "caducado": False}


def test_caduca_tras_los_segundos_indicados(api, monkeypatch, tmp_path):
    monkeypatch.setattr(exif_mod, "rango_horas_exif", lambda carpeta: (0, None, None))
    reloj = {"t": datetime(2026, 9, 21, 10, 0, 0, tzinfo=_TZ)}
    api._estadillo_reloj = lambda: reloj["t"]

    api.estadillo_espera_iniciar(str(tmp_path), {}, segundos=60)
    estado = _esperar_calculo(api)
    assert estado["esperando"] is True
    assert estado["segundos_restantes"] == 60

    reloj["t"] = reloj["t"] + timedelta(seconds=61)

    assert api.estadillo_espera_estado() == {"esperando": False, "caducado": True}


def test_reiniciar_resetea_el_contador_de_caducidad(api, monkeypatch, tmp_path):
    monkeypatch.setattr(exif_mod, "rango_horas_exif", lambda carpeta: (0, None, None))
    reloj = {"t": datetime(2026, 9, 21, 10, 0, 0, tzinfo=_TZ)}
    api._estadillo_reloj = lambda: reloj["t"]

    api.estadillo_espera_iniciar(str(tmp_path), {}, segundos=10)
    reloj["t"] = reloj["t"] + timedelta(seconds=8)

    api.estadillo_espera_iniciar(str(tmp_path), {}, segundos=10)
    estado = _esperar_calculo(api)

    assert estado["esperando"] is True
    assert estado["segundos_restantes"] == 10


def test_recibir_sin_espera_activa_no_escribe_nada(api):
    res = api._estadillo_recibir([{"PB": "1"}])
    assert res == {"ok": False, "errores": ["No hay modo espera activo."]}


def _vuelo(vuelo, inicio, final):
    return {
        "Trabajo": "KL05", "Fecha": "2026:09:20", "Piloto": "Rebeca",
        "PB": "1", "Vuelo": vuelo, "Hora_de_inicio": inicio, "Hora_final": final,
        "Termica": "1", "RGB": "1", "Vuelo_abortado": "No",
        "dron": "M300", "GB1": f"GB1_{vuelo}", "GB2": f"GB2_{vuelo}",
    }


def test_recibir_convierte_json_valida_y_marca_recibido(api, monkeypatch, tmp_path):
    monkeypatch.setattr(exif_mod, "rango_horas_exif", lambda carpeta: (0, None, None))
    monkeypatch.setattr(google_auth_mod, "user_data_dir", lambda: tmp_path)

    api.estadillo_espera_iniciar(str(tmp_path / "fotos"), {"planta": "KL05"})
    _esperar_calculo(api)

    vuelos = [_vuelo("1", "09:00:00", "09:20:00"), _vuelo("2", "09:25:00", "09:40:00")]

    res = api._estadillo_recibir(vuelos)

    assert res["ok"] is True
    assert res["resumen"] == {
        "planta": "KL05", "fecha": "2026:09:20", "pilotos": ["Rebeca"],
        "drones": ["M300"], "n_vuelos": 2,
    }

    estado = api.estadillo_espera_estado()
    assert estado["recibido"] is True
    assert len(estado["rutas"]) == 1
    assert estado["rutas"][0].endswith(".csv")

    df = pd.read_csv(estado["rutas"][0], sep=";")
    assert "Equipo_de_vuelo" in df.columns
    assert list(df["Equipo_de_vuelo"]) == ["M300", "M300"]


def test_recibir_con_json_invalido_reporta_error_sin_marcar_recibido(api, monkeypatch, tmp_path):
    monkeypatch.setattr(exif_mod, "rango_horas_exif", lambda carpeta: (0, None, None))
    monkeypatch.setattr(google_auth_mod, "user_data_dir", lambda: tmp_path)

    api.estadillo_espera_iniciar(str(tmp_path / "fotos"), {})
    _esperar_calculo(api)

    res = api._estadillo_recibir([{"nada_reconocido": "x"}])

    assert res["ok"] is False
    assert res["errores"]

    estado = api.estadillo_espera_estado()
    assert estado["recibido"] is False
