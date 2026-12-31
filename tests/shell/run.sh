#!/bin/bash
# Проверка расширения в отдельном GNOME Shell без экрана. Рабочий сеанс не затрагивается.
# Использование: tests/shell/run.sh [--demo] [каталог_для_снимков]
set -euo pipefail

root=$(cd "$(dirname "$0")/../.." && pwd)
uuid=docker-gnome-top@rjatvfy809
demo=false
if [[ ${1:-} == --demo ]]; then
    demo=true
    shift
fi
work=$(mktemp -d)
# gvfs может ещё закрываться и держать свой каталог: на результат это не влияет.
trap 'rm -rf "$work" 2>/dev/null || true' EXIT
export DGT_SHOTS=${1:-$work/shots}
mkdir -p "$DGT_SHOTS" "$work/data/gnome-shell/extensions" "$work/config" "$work/cache"
mkdir -m 700 "$work/runtime"

extension=$work/data/gnome-shell/extensions/$uuid
cp -r "$root/extension" "$extension"
glib-compile-schemas "$extension/schemas"
if $demo; then
    cp "$root/tests/shell/demo_collector.py" "$extension/collector/collector.py"
fi

status=0
env -u WAYLAND_DISPLAY -u DISPLAY \
    XDG_DATA_HOME="$work/data" XDG_CONFIG_HOME="$work/config" XDG_CACHE_HOME="$work/cache" \
    XDG_RUNTIME_DIR="$work/runtime" XDG_CURRENT_DESKTOP=GNOME GSETTINGS_BACKEND=keyfile \
    dbus-run-session -- bash -c '
        gsettings set org.gnome.shell enabled-extensions "[\"$1\"]"
        gsettings set org.gnome.shell welcome-dialog-last-shown-version 999
        gsettings set org.gnome.desktop.interface color-scheme prefer-dark
        gsettings set org.gnome.desktop.interface enable-hot-corners false
        timeout 150 gnome-shell --headless --virtual-monitor 1600x1000 \
            --automation-script="$2"
    ' _ "$uuid" "$root/tests/shell/automation.js" >"$work/shell.log" 2>&1 || status=$?

grep -E 'DGT|JS ERROR|Docker GNOME Top|docker-gnome-top' "$work/shell.log" || true
if ! grep -q 'DGT: passed' "$work/shell.log"; then
    tail -n 30 "$work/shell.log"
    echo "FAIL (код $status)"
    exit 1
fi
if grep -qE "JS ERROR.*|Docker GNOME Top:" "$work/shell.log"; then
    grep -B2 -A8 -E 'JS ERROR|Docker GNOME Top:' "$work/shell.log" | head -40
    echo 'FAIL: ошибки в журнале GNOME Shell'
    exit 1
fi
echo OK
