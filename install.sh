#!/bin/bash
# Установка расширения для текущего пользователя.
#   ./install.sh              проверить зависимости, поставить недостающие, установить
#   ./install.sh --yes        то же без вопросов
#   ./install.sh --check      только проверить зависимости
#   ./install.sh --uninstall  удалить расширение
set -euo pipefail

uuid=docker-gnome-top@rjatvfy809
root=$(cd "$(dirname "$0")" && pwd)
target=${XDG_DATA_HOME:-$HOME/.local/share}/gnome-shell/extensions/$uuid
missing=()
problems=0

warn() { echo "  ! $*"; }
ok() { echo "  ✓ $*"; }

# `gnome-extensions enable` не знает о новом расширении до перезахода,
# поэтому список включённых меняется напрямую. -I: не брать модули из текущего каталога.
set_enabled() {
    /usr/bin/python3 -I - "$1" "$uuid" <<'PYTHON'
import sys

from gi.repository import Gio

state, uuid = sys.argv[1:]
shell = Gio.Settings.new("org.gnome.shell")
for key, wanted in (("enabled-extensions", state == "on"), ("disabled-extensions", False)):
    items = [item for item in shell.get_strv(key) if item != uuid]
    shell.set_strv(key, items + [uuid] if wanted else items)
Gio.Settings.sync()
if state == "on" and shell.get_boolean("disable-user-extensions"):
    print("  ! Расширения отключены целиком: включите их в приложении «Расширения».")
PYTHON
}

# need <что> <apt> <dnf> <pacman> <zypper> <команда проверки...>
need() {
    local what=$1 packages=("${@:2:4}")
    if "${@:6}" >/dev/null 2>&1; then
        ok "$what"
    else
        warn "$what — не найдено"
        missing+=("${packages[$manager_index]}")
    fi
}

check_required() {
    local managers=(apt-get dnf pacman zypper) i
    manager=
    manager_index=0
    for i in "${!managers[@]}"; do
        if command -v "${managers[$i]}" >/dev/null; then
            manager=${managers[$i]}
            manager_index=$i
            break
        fi
    done
    echo "Обязательные зависимости:"
    need "Python 3" python3 python3 python python3 test -x /usr/bin/python3
    need "PyGObject" python3-gi python3-gobject python-gobject python3-gobject \
        /usr/bin/python3 -I -c 'from gi.repository import Gio'
    need "glib-compile-schemas" libglib2.0-bin /usr/bin/glib-compile-schemas glib2 glib2-tools \
        command -v glib-compile-schemas
}

install_missing() {
    ((${#missing[@]})) || return 0
    local command
    case $manager in
        apt-get) command=(sudo apt-get install "${missing[@]}") ;;
        dnf) command=(sudo dnf install "${missing[@]}") ;;
        pacman) command=(sudo pacman -S --needed "${missing[@]}") ;;
        zypper) command=(sudo zypper install "${missing[@]}") ;;
        *) echo "Установите вручную: ${missing[*]}"; return 1 ;;
    esac
    echo "Нужно выполнить: ${command[*]}"
    if ! $assume_yes; then
        local answer=
        [[ -t 0 ]] && read -r -p "Установить сейчас? [y/N] " answer
        [[ $answer == [yYдД]* ]] || return 1
    fi
    "${command[@]}"
}

# Без этого расширение установится, но покажет не всё. Ставить это молча нельзя:
# Docker и драйверы — выбор пользователя, а группа docker равна правам root.
check_optional() {
    echo "Docker и устройства:"
    local supported version
    supported=$(sed -n 's/.*"shell-version": \["\([0-9]*\)"\].*/\1/p' "$root/extension/metadata.json")
    version=$(gnome-shell --version 2>/dev/null | grep -oE '[0-9]+' | head -n 1 || true)
    if [[ $version == "$supported" ]]; then
        ok "GNOME Shell $version"
    else
        warn "нужен GNOME Shell $supported, найден: ${version:-нет}"
        problems=1
    fi
    if [[ -f /sys/fs/cgroup/cgroup.controllers ]]; then
        ok "cgroup v2"
    else
        warn "нужен cgroup v2"
        problems=1
    fi
    if ! command -v docker >/dev/null; then
        warn "Docker не установлен: https://docs.docker.com/engine/install/"
        problems=1
    elif docker ps >/dev/null 2>&1; then
        ok "Docker доступен без sudo"
    else
        warn "Docker недоступен без sudo. Проверьте службу и группу: sudo usermod -aG docker \$USER"
        warn "Внимание: группа docker даёт права, равные root."
        problems=1
    fi

    local card
    for card in /sys/class/drm/card*/device/driver; do
        [[ $card == */card*-*/* || ! -e $card ]] || ok "GPU: $(basename "$(readlink "$card")")"
    done
    if compgen -G '/sys/bus/pci/drivers/nvidia/*:*' >/dev/null && ! command -v nvidia-smi >/dev/null; then
        warn "для NVIDIA нужна nvidia-smi (в Ubuntu — пакет nvidia-utils вашей версии драйвера)"
        problems=1
    fi
    for card in /sys/class/accel/accel*/device/driver; do
        [[ -e $card ]] || continue
        ok "NPU: $(basename "$(readlink "$card")")"
        if [[ $(readlink "$card") == */amdxdna ]] && ! command -v xrt-smi >/dev/null; then
            warn "для разбивки NPU по контейнерам нужна xrt-smi (в Ubuntu — libxrt-utils и libxrt-utils-npu)"
            problems=1
        fi
    done
}

install_extension() {
    local parent
    parent=$(dirname "$target")
    mkdir -p "$parent"
    # Сборка рядом и замена в конце: сбой не оставит расширение наполовину установленным.
    staging=$(mktemp -d "$parent/.docker-gnome-top.XXXXXX")
    trap 'rm -rf "$staging"' EXIT
    cp -r "$root/extension" "$staging/new"
    find "$staging/new" \( -name __pycache__ -o -name .ruff_cache \) -prune -exec rm -rf {} +
    glib-compile-schemas --strict "$staging/new/schemas"
    rm -rf "$target"
    mv "$staging/new" "$target"
    set_enabled on
}

if ((EUID == 0)); then
    echo "Запустите без sudo: расширение ставится для текущего пользователя." >&2
    exit 1
fi

assume_yes=false
case ${1:-} in
    '') ;;
    --yes) assume_yes=true ;;
    --check)
        check_required
        check_optional
        exit $((${#missing[@]} > 0 || problems))
        ;;
    --uninstall)
        set_enabled off
        rm -rf "$target"
        echo "Удалено: $target"
        exit 0
        ;;
    *)
        sed -n '2,6s/^# \{0,1\}//p' "$0"
        exit 2
        ;;
esac

check_required
if ! install_missing; then
    echo "Расширение не установлено: не хватает обязательных зависимостей." >&2
    exit 1
fi
check_optional
install_extension

echo "Установлено: $target"
echo "Выйдите из сеанса и войдите снова — индикатор появится в верхней панели."
