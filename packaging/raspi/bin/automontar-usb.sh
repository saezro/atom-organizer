#!/bin/bash
# Automontaje de discos USB para el kiosco: la Pi no tiene gestor de archivos
# que lo haga, y `default_dir()` (app_webview.py) busca el disco en /media/*/*.
dev="$1"
[ -b "$dev" ] || exit 0
eval "$(/sbin/blkid -o export "$dev" 2>/dev/null)" || exit 0
[ -n "$TYPE" ] || exit 0
case "$TYPE" in swap|linux_raid_member|crypto_LUKS) exit 0 ;; esac
nombre="${LABEL:-$(basename "$dev")}"
nombre="${nombre// /_}"; nombre="${nombre//\//_}"
opts="noatime"
case "$TYPE" in exfat|vfat|ntfs|ntfs3) opts="$opts,uid=1000,gid=1000,umask=000" ;; esac
/usr/bin/systemd-mount --no-block --collect --type="$TYPE" --options="$opts" "$dev" "/media/pi/$nombre"
