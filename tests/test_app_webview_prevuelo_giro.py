"""Prevuelo de «Girar TIFF» (`Api.tiff_prevuelo_giro`): cuenta horizontales/verticales."""
import os

import numpy as np
from PIL import Image

import app_webview


def _tiff(ruta, ancho, alto):
    os.makedirs(os.path.dirname(ruta), exist_ok=True)
    Image.fromarray(np.zeros((alto, ancho), dtype=np.uint8)).save(ruta)


def _api():
    return app_webview.Api.__new__(app_webview.Api)


def test_conteo_mixto_recursivo(tmp_path):
    _tiff(str(tmp_path / "a.tiff"), 8, 4)          # horizontal
    _tiff(str(tmp_path / "b.TIF"), 4, 8)           # vertical
    _tiff(str(tmp_path / "sub" / "c.tiff"), 4, 8)  # vertical en subcarpeta
    _tiff(str(tmp_path / "sub" / "hondo" / "d.tif"), 8, 4)
    (tmp_path / "rota.tiff").write_bytes(b"no es tiff")
    (tmp_path / "x.jpg").write_bytes(b"ignorada")
    for giro in (90, -90, 270):
        r = _api().tiff_prevuelo_giro(str(tmp_path), giro)
        assert r == {"ok": True, "aplica": True, "total": 5, "horizontales": 2,
                     "verticales": 2, "ilegibles": 1}


def test_carpeta_vacia(tmp_path):
    r = _api().tiff_prevuelo_giro(str(tmp_path), 90)
    assert r["ok"] and r["aplica"] and r["total"] == 0 and r["verticales"] == 0


def test_180_sin_prevuelo(tmp_path):
    _tiff(str(tmp_path / "v.tiff"), 4, 8)
    r = _api().tiff_prevuelo_giro(str(tmp_path), 180)
    assert r["ok"] and r["aplica"] is False and r["total"] == 0


def test_carpeta_inexistente_da_error(tmp_path):
    r = _api().tiff_prevuelo_giro(str(tmp_path / "nada"), 90)
    assert r["ok"] is False and "no existe" in r["error"]
