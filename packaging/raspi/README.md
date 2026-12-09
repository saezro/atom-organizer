# Kiosco ATOM Organizer en Raspberry Pi 5 (pi5-01)

Config de sistema copiada de la Pi (`.deployed_commit` = de755ec+dirty). Sin secretos.

## Piezas y destino en la Pi
- `systemd/user/*` -> `~/.config/systemd/user/` (organizer-server + `.d/logging.conf`, organizer-kiosk, kiosk-guard, netbird-watchdog + timer, tunel-atom-dev). `rotar-log-organizer.*` (esta carpeta) va igual.
- `systemd/system/*` -> `/etc/systemd/system/` (atom-kiosk + `.d/wait-network.conf`, telegram-bot + `telegram-bot.env.example`).
- `bin/kiosk_guard.sh` -> `~/kiosk_guard.sh`; `bin/netbird-watchdog` -> `~/bin/`; `bin/automontar-usb.sh` -> `/usr/local/bin/`.
- `udev/99-automontar-usb.rules` -> `/etc/udev/rules.d/`. `udev/50-nm-pi.rules` es una regla polkit (en la Pi solo esta en `~/`; destino `/etc/polkit-1/rules.d/`).
- `xorg/10-nocursor.conf` (en la Pi en `~/`; el cursor oculto lo da `-nocursor` en xserverrc); `labwc/environment` -> `~/.config/labwc/environment`.
- `bot/bot.py` -> `~/bot.py`; `requirements-raspi.txt` = pip freeze de `~/venv-test`; `apt-manual.txt` = `apt-mark showmanual`.
- NO incluido: `atom-portal-redirect.service` (root 600; hace falta sudo con contraseña para leerlo). Copiarlo a mano.

## Restauracion tras reflashear
1. `xargs -a apt-manual.txt sudo apt install -y` (algun paquete puede ya no existir).
2. box64 / runtime x86: `scripts/instalar_runtime_x86.sh`.
3. venv: `python3 -m venv ~/venv-test && ~/venv-test/bin/pip install -r requirements-raspi.txt`.
4. Codigo: rsync de esta rama a `~/organizer`; `webui/dist` se compila aparte (no versionado).
5. Copiar units, scripts, udev y polkit a su destino; `sudo systemctl daemon-reload; sudo udevadm control --reload`.
6. `loginctl enable-linger pi`; `systemctl --user enable --now organizer-server organizer-kiosk kiosk-guard netbird-watchdog.timer tunel-atom-dev rotar-log-organizer.timer`; `sudo systemctl enable --now atom-kiosk telegram-bot`.

## Secretos a reponer a mano
- Token Telegram -> `/etc/telegram-bot.env` (`TELEGRAM_TOKEN=`, root 600), de @BotFather. El anterior estaba en claro en bot.py: rotarlo.
- Clave ssh `~/.ssh/id_ed25519` (tunel-atom-dev); su pubkey debe estar autorizada en `rodrigo_saez@atom-dev-nl`.
- Netbird (malla aero): `netbird up` con setup key nueva del panel.
- Perfil Chromium `~/.config/organizer-kiosk` y OAuth/Google: se regeneran, no se copian.
