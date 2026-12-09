#!/bin/bash
# Mantiene el kiosko de ATOM Organizer SIEMPRE por encima de cualquier ventana.
# Pausa temporal para mantenimiento:  touch /home/pi/.kiosk-guard-pause
export DISPLAY=:0
export XAUTHORITY=/home/pi/.Xauthority
while true; do
  if [ ! -e /home/pi/.kiosk-guard-pause ]; then
    win=$(wmctrl -lx 2>/dev/null | awk "\$3 ~ /Chromium/ {print \$1; exit}")
    if [ -n "$win" ]; then
      wmctrl -i -r "$win" -b add,above 2>/dev/null
      act=$(xdotool getactivewindow 2>/dev/null || true)
      if [ -n "$act" ]; then
        act_hex=$(printf "0x%08x" "$act")
        [ "$act_hex" != "$win" ] && wmctrl -i -a "$win" 2>/dev/null
      fi
    fi
  fi
  sleep 5
done
