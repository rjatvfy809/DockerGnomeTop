#!/bin/bash
# Установка расширения для текущего пользователя. Удаление: ./install.sh --uninstall
set -euo pipefail

uuid=docker-gnome-top@rjatvfy809
root=$(cd "$(dirname "$0")" && pwd)
target=${XDG_DATA_HOME:-$HOME/.local/share}/gnome-shell/extensions/$uuid

# `gnome-extensions enable` не знает о новом расширении до перезахода,
# поэтому список включённых меняется напрямую.
set_enabled() {
    /usr/bin/python3 - "$1" "$uuid" <<'PYTHON'
import sys

from gi.repository import Gio

state, uuid = sys.argv[1:]
shell = Gio.Settings.new("org.gnome.shell")
for key, wanted in (("enabled-extensions", state == "on"), ("disabled-extensions", False)):
    items = [item for item in shell.get_strv(key) if item != uuid]
    shell.set_strv(key, items + [uuid] if wanted else items)
Gio.Settings.sync()
PYTHON
}

if [[ ${1:-} == --uninstall ]]; then
    set_enabled off
    rm -rf "$target"
    echo "Удалено: $target"
    exit 0
fi

rm -rf "$target"
mkdir -p "$(dirname "$target")"
cp -r "$root/extension" "$target"
find "$target" -name __pycache__ -type d -exec rm -rf {} +
glib-compile-schemas --strict "$target/schemas"
set_enabled on

echo "Установлено: $target"
echo "Выйдите из сеанса и войдите снова — индикатор появится в верхней панели."
docker ps >/dev/null 2>&1 || echo "Внимание: docker недоступен без sudo (нужна группа docker)."
