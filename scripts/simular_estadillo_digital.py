"""Simula la app "Estadillo Digital" de Christian hablando con el Organizer
por la LAN, para probar el flujo (`GET /api/estadillo/ping`, `GET
/api/estadillo/espera`, `POST /api/estadillo`) sin tener esa app instalada.
También sirve para controlar el kiosco por HTTP (subcomandos `discos`,
`carpetas`, `carpeta`, `organizar`, `estado`, `cancelar`) usando el mismo
contrato `X-Atom-Pin` que la UI del kiosco.

Contrato exacto en `atom_core/api_docs.py` (`especificacion()`) y
`atom_core/webserver.py` (`_RUTAS_LAN_ABIERTAS`). Columnas de cada vuelo y sus
alias, en `atom_core/estadillo._CSV_COLUMNAS_CONOCIDAS` /
`_CSV_ALIAS_CAMPO_JSON` (coinciden con `FlightRecord` del repo real de
Christian, `Aerotools-UAV/Atom-Estadillo_Digital`, confirmado por lectura).

Solo stdlib (urllib): mismo criterio que `webserver.py`, sin dependencias
nuevas.

Requiere que el kiosco tenga el modo espera de estadillo ACTIVO (con carpeta
elegida) antes del POST: sin eso, el Organizer devuelve 409
`sin_espera_activa`/`sin_carpeta_seleccionada`, que este script trata como
resultado válido, no como fallo del propio script.

Ejemplos de control del kiosco (requiere `--pin` o `ATOM_PIN`):
    python3 scripts/simular_estadillo_digital.py --url http://organizer.atom --pin 1234 discos
    python3 scripts/simular_estadillo_digital.py --pin 1234 carpetas /media/usb
    python3 scripts/simular_estadillo_digital.py --pin 1234 carpeta /media/usb/PLANTA_X
    python3 scripts/simular_estadillo_digital.py --pin 1234 organizar
    python3 scripts/simular_estadillo_digital.py --pin 1234 estado --seguir 5
    python3 scripts/simular_estadillo_digital.py --pin 1234 cancelar
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date

_RUTA_PING = "/api/estadillo/ping"
_RUTA_ESPERA = "/api/estadillo/espera"
_RUTA_RECIBIR = "/api/estadillo"

_RUTA_CTRL_DISCOS = "/api/control/discos"
_RUTA_CTRL_CARPETAS = "/api/control/carpetas"
_RUTA_CTRL_CARPETA = "/api/control/carpeta"
_RUTA_CTRL_ORGANIZAR = "/api/control/organizar"
_RUTA_CTRL_ESTADO = "/api/control/estado"
_RUTA_CTRL_CANCELAR = "/api/control/cancelar"


def _get(url: str, timeout: float, headers: dict | None = None) -> tuple[int, dict]:
    req = urllib.request.Request(url, method="GET", headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def _post_json(url: str, payload: dict, timeout: float, headers: dict | None = None) -> tuple[int, dict]:
    cuerpo = json.dumps(payload).encode("utf-8")
    cabeceras = {"Content-Type": "application/json"}
    cabeceras.update(headers or {})
    req = urllib.request.Request(
        url, data=cuerpo, method="POST",
        headers=cabeceras,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def _cabeceras_pin(pin: str | None) -> dict:
    return {"X-Atom-Pin": pin} if pin else {}


def _mostrar_error(codigo: int, cuerpo: dict) -> int:
    codigo_error = cuerpo.get("codigo") if isinstance(cuerpo, dict) else None
    print(f"  ERROR {codigo}: {json.dumps(cuerpo, ensure_ascii=False)}"
          if codigo_error is None else f"  ERROR {codigo}: {codigo_error}",
          file=sys.stderr)
    return 1


def _control_get(base: str, ruta: str, pin: str | None, timeout: float) -> int:
    codigo, cuerpo = _get(base + ruta, timeout, _cabeceras_pin(pin))
    if codigo >= 400:
        return _mostrar_error(codigo, cuerpo)
    print(json.dumps(cuerpo, ensure_ascii=False, indent=2))
    return 0


def _control_post(base: str, ruta: str, payload: dict, pin: str | None, timeout: float) -> int:
    codigo, cuerpo = _post_json(base + ruta, payload, timeout, _cabeceras_pin(pin))
    if codigo >= 400:
        return _mostrar_error(codigo, cuerpo)
    print(json.dumps(cuerpo, ensure_ascii=False, indent=2))
    return 0


def _vuelos_de_prueba(planta: str, fecha: str, piloto: str, dron: str, n_vuelos: int) -> list[dict]:
    """`n_vuelos` filas consecutivas de 25 min desde las 08:00, con las
    columnas reales del CSV (no los alias: así se ejercita también la
    traducción de `Fecha`, `PB`, `Vuelo`... tal cual, y el alias `dron` se
    prueba aparte en `--con-alias`)."""
    vuelos = []
    minutos = 0
    for i in range(1, n_vuelos + 1):
        inicio_h, inicio_m = divmod(8 * 60 + minutos, 60)
        fin_h, fin_m = divmod(8 * 60 + minutos + 25, 60)
        vuelos.append({
            "Empresa": "Aerotools",
            "Trabajo": planta,
            "Fecha": fecha,
            "Piloto": piloto,
            "Equipo_de_vuelo": dron,
            "PB": "1",
            "Vuelo": str(i),
            "Hora_de_inicio": f"{inicio_h:02d}:{inicio_m:02d}",
            "Hora_final": f"{fin_h:02d}:{fin_m:02d}",
            "Termica": 1,
            "RGB": 1,
        })
        minutos += 30
    return vuelos


def _cmd_enviar(args) -> int:
    base = args.url.rstrip("/")

    print(f"[1/3] GET {base}{_RUTA_PING}")
    try:
        codigo, cuerpo = _get(base + _RUTA_PING, args.timeout)
    except Exception as exc:  # noqa: BLE001 — informativo, es una herramienta de prueba manual
        print(f"  ERROR de red: {exc}", file=sys.stderr)
        return 2
    print(f"  {codigo} {json.dumps(cuerpo, ensure_ascii=False)}")
    if args.solo_ping:
        return 0

    print(f"[2/3] GET {base}{_RUTA_ESPERA}")
    codigo, cuerpo = _get(base + _RUTA_ESPERA, args.timeout)
    print(f"  {codigo} {json.dumps(cuerpo, ensure_ascii=False)}")
    if codigo != 200:
        print("  El kiosco no tiene espera activa (o caducó): no se manda el POST."
              " Inicia la espera desde el kiosco y reintenta.")
        return 0

    vuelos = _vuelos_de_prueba(args.planta, args.fecha, args.piloto, args.dron, args.vuelos)
    if args.con_alias:
        for v in vuelos:
            v["dron"] = v.pop("Equipo_de_vuelo")

    print(f"[3/3] POST {base}{_RUTA_RECIBIR}  ({len(vuelos)} vuelos)")
    codigo, cuerpo = _post_json(base + _RUTA_RECIBIR, {"vuelos": vuelos}, args.timeout)
    print(f"  {codigo} {json.dumps(cuerpo, ensure_ascii=False, indent=2)}")
    return 0 if codigo == 200 else 1


def _cmd_discos(args) -> int:
    return _control_get(args.url.rstrip("/"), _RUTA_CTRL_DISCOS, args.pin, args.timeout)


def _cmd_carpetas(args) -> int:
    qs = urllib.parse.urlencode({"path": args.path})
    return _control_get(args.url.rstrip("/"), f"{_RUTA_CTRL_CARPETAS}?{qs}", args.pin, args.timeout)


def _cmd_carpeta(args) -> int:
    return _control_post(args.url.rstrip("/"), _RUTA_CTRL_CARPETA, {"path": args.path}, args.pin, args.timeout)


def _cmd_organizar(args) -> int:
    return _control_post(args.url.rstrip("/"), _RUTA_CTRL_ORGANIZAR, {}, args.pin, args.timeout)


def _cmd_estado(args) -> int:
    base = args.url.rstrip("/")
    while True:
        codigo, cuerpo = _get(base + _RUTA_CTRL_ESTADO, args.timeout, _cabeceras_pin(args.pin))
        if codigo >= 400:
            return _mostrar_error(codigo, cuerpo)
        print(json.dumps(cuerpo, ensure_ascii=False, indent=2))
        if not args.seguir or not cuerpo.get("en_curso", False):
            return 0
        time.sleep(args.seguir)


def _cmd_cancelar(args) -> int:
    return _control_post(args.url.rstrip("/"), _RUTA_CTRL_CANCELAR, {}, args.pin, args.timeout)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--url", default="http://127.0.0.1:8765",
                     help="Base del Organizer, p.ej. http://organizer.atom o http://<ip>:8765 (default: %(default)s)")
    ap.add_argument("--pin", default=os.environ.get("ATOM_PIN"),
                     help="PIN del kiosco (X-Atom-Pin), o variable de entorno ATOM_PIN (default: %(default)s)")
    ap.add_argument("--timeout", type=float, default=10.0)

    sub = ap.add_subparsers(dest="comando")

    ap_enviar = sub.add_parser("enviar", help="simula el envio del estadillo (comportamiento por defecto)")
    ap_enviar.add_argument("--planta", default="PRUEBA_SIM")
    ap_enviar.add_argument("--fecha", default=date.today().isoformat())
    ap_enviar.add_argument("--piloto", default="Rebeca")
    ap_enviar.add_argument("--dron", default="M300")
    ap_enviar.add_argument("--vuelos", type=int, default=2, help="numero de vuelos de prueba a generar (default: %(default)s)")
    ap_enviar.add_argument("--con-alias", action="store_true",
                            help="usa 'dron'/'GB1'/'GB2' (alias de Christian) en vez de las cabeceras CSV reales, para probar _CSV_ALIAS_CAMPO_JSON")
    ap_enviar.add_argument("--solo-ping", action="store_true", help="hace solo el GET /api/estadillo/ping y termina")
    ap_enviar.set_defaults(func=_cmd_enviar)

    ap_discos = sub.add_parser("discos", help="GET /api/control/discos: lista discos/USB montados")
    ap_discos.set_defaults(func=_cmd_discos)

    ap_carpetas = sub.add_parser("carpetas", help="GET /api/control/carpetas?path=...: lista carpetas de path")
    ap_carpetas.add_argument("path")
    ap_carpetas.set_defaults(func=_cmd_carpetas)

    ap_carpeta = sub.add_parser("carpeta", help="POST /api/control/carpeta: fija la carpeta a organizar")
    ap_carpeta.add_argument("path")
    ap_carpeta.set_defaults(func=_cmd_carpeta)

    ap_organizar = sub.add_parser("organizar", help="POST /api/control/organizar: lanza la organizacion")
    ap_organizar.set_defaults(func=_cmd_organizar)

    ap_estado = sub.add_parser("estado", help="GET /api/control/estado")
    ap_estado.add_argument("--seguir", type=int, default=0, metavar="N",
                            help="sondea cada N segundos hasta que en_curso sea false")
    ap_estado.set_defaults(func=_cmd_estado)

    ap_cancelar = sub.add_parser("cancelar", help="POST /api/control/cancelar")
    ap_cancelar.set_defaults(func=_cmd_cancelar)

    args = ap.parse_args()

    if args.comando is None:
        args.planta, args.fecha = "PRUEBA_SIM", date.today().isoformat()
        args.piloto, args.dron = "Rebeca", "M300"
        args.vuelos, args.con_alias, args.solo_ping = 2, False, False
        return _cmd_enviar(args)

    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())


# Lanzarlo desde el portátil de Rodrigo (fuera de la LAN del kiosco, vía el
# hotspot/red de la Pi):
#   python3 scripts/simular_estadillo_digital.py --url http://organizer.atom --vuelos 3
# Contra la Pi por SSH con forward de puerto (sin estar en su wifi):
#   ssh -i ~/claves-pi/pi_kiosk_key -p 2223 -L 8765:localhost:8765 pi@localhost
#   python3 scripts/simular_estadillo_digital.py --url http://127.0.0.1:8765
# Solo detectar la Pi en la LAN (sin tocar el modo espera):
#   python3 scripts/simular_estadillo_digital.py --url http://organizer.atom --solo-ping
