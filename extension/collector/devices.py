"""Поиск GPU и NPU компьютера и выбор источника их загрузки по драйверу.

Каждый источник умеет одно: load(now) -> проценты или None. Поле problem объясняет
пользователю, почему загрузку прочитать нельзя.
"""

from __future__ import annotations

import os
import re
import shutil
import struct
from pathlib import Path

from util import Background, clamp_percent, read_int, read_text, run

DETECT_SECONDS = 30.0
CARD = re.compile(r"card\d+")
# Виртуальные видеокарты: своей загрузки у них нет.
VIRTUAL_DRIVERS = {"", "virtio-pci", "virtio_gpu", "vkms", "vgem", "bochs-drm", "simple-framebuffer"}


def driver_name(device: Path) -> str:
    try:
        return os.path.basename(os.readlink(device / "driver"))
    except OSError:
        return ""


def is_suspended(device: Path) -> bool:
    """Спящую видеокарту опрашивать нельзя: запрос её разбудит."""
    return (read_text(device / "power/runtime_status") or "").strip() == "suspended"


class PercentFile:
    """Драйвер сам считает проценты (amdgpu)."""

    def __init__(self, name: str, device: Path, path: Path) -> None:
        self.name = name
        self.device = device
        self.path = path
        self.problem = None

    def load(self, now: float) -> float | None:
        if is_suspended(self.device):
            return 0.0
        value = read_int(self.path)
        return None if value is None else clamp_percent(value)


class TimeCounter:
    """Загрузка по приросту счётчиков времени: занятости или, при idle=True, простоя."""

    def __init__(self, name: str, device: Path, paths: list[Path], unit: float, idle: bool) -> None:
        self.name = name
        self.device = device
        self.paths = paths
        self.unit = unit
        self.idle = idle
        self.problem = None
        self.previous: tuple[float, list[int | None]] | None = None

    def load(self, now: float) -> float | None:
        if is_suspended(self.device):
            self.previous = None
            return 0.0
        values = [read_int(path) for path in self.paths]
        previous, self.previous = self.previous, (now, values)
        if previous is None or now <= previous[0]:
            return None
        elapsed = now - previous[0]
        shares = [
            (after - before) * self.unit / elapsed
            for before, after in zip(previous[1], values)
            if before is not None and after is not None and after >= before
        ]
        if not shares:
            return None
        # Загрузка устройства — загрузка самого занятого блока.
        return clamp_percent((1 - min(shares) if self.idle else max(shares)) * 100)


class Unsupported:
    """Устройство есть, но общую загрузку его драйвер не сообщает."""

    def __init__(self, name: str, problem: str) -> None:
        self.name = name
        self.problem = problem

    def load(self, now: float) -> float | None:
        return None


# --- NVIDIA ---------------------------------------------------------------


def parse_nvidia_load(text: str) -> float | None:
    values = [int(line) for line in map(str.strip, text.splitlines()) if line.isdecimal()]
    return clamp_percent(max(values)) if values else None


def parse_pmon(text: str) -> list[tuple[str, int, int, int]] | None:
    """[(GPU, pid, загрузка %, байты памяти)] из `nvidia-smi pmon`.

    Набор столбцов зависит от версии драйвера, поэтому они ищутся по заголовку.
    """
    columns: list[str] = []
    rows = []
    for line in text.splitlines():
        if line.startswith("#"):
            columns = columns or line.lstrip("# ").split()
            continue
        row = dict(zip(columns, line.split()))
        if not row.get("pid", "").isdecimal():
            continue
        load, memory = (row.get(k, "") for k in ("sm", "fb"))
        rows.append((
            row.get("gpu", ""),
            int(row["pid"]),
            int(load) if load.isdecimal() else 0,
            int(memory) * 1024**2 if memory.isdecimal() else 0,
        ))
    return rows if {"pid", "sm"} <= set(columns) else None


class Nvidia:
    def __init__(self, devices: list[Path]) -> None:
        self.name = "nvidia"
        self.devices = devices
        found = shutil.which("nvidia-smi") is not None
        self.problem = None if found else "не найдена утилита nvidia-smi"
        self._load = Background(self._query_load)
        self._processes = Background(self._query_processes)

    @staticmethod
    def _query_load() -> float | None:
        command = ["nvidia-smi", "--query-gpu=utilization.gpu", "--format=csv,noheader,nounits"]
        return parse_nvidia_load(run(command, timeout=10.0) or "")

    @staticmethod
    def _query_processes() -> list | None:
        return parse_pmon(run(["nvidia-smi", "pmon", "-c", "1", "-s", "um"], timeout=10.0) or "")

    def _asleep(self) -> bool:
        return all(map(is_suspended, self.devices))

    def load(self, now: float) -> float | None:
        if self.problem:
            return None
        return 0.0 if self._asleep() else self._load.latest()

    def processes(self) -> list[tuple[str, int, int, int]] | None:
        if self.problem:
            return None
        return [] if self._asleep() else self._processes.latest()


# --- NPU ------------------------------------------------------------------


def parse_npu_metrics(data: bytes) -> float | None:
    """Средняя загрузка колонок NPU из gpu_metrics v3.0 драйвера amdgpu."""
    if len(data) < 62 or data[2:4] != b"\x03\x00":
        return None
    columns = [v for v in struct.unpack_from("<8H", data, 46) if v <= 100]
    return round(sum(columns) / len(columns), 2) if columns else None


class AmdNpu:
    """Загрузку NPU в процессорах Ryzen AI сообщает драйвер встроенной графики."""

    def __init__(self, metrics_files: list[Path]) -> None:
        self.name = "amdxdna"
        self.metrics_files = metrics_files
        self.problem = None

    def load(self, now: float) -> float | None:
        for path in self.metrics_files:
            try:
                value = parse_npu_metrics(path.read_bytes())
            except OSError:
                continue
            if value is not None:
                self.problem = None
                return value
        self.problem = "amdgpu не сообщает загрузку NPU (нужен gpu_metrics v3.0)"
        return None


def counts_clients(node: Path) -> bool:
    """Сообщает ли драйвер NPU время занятости каждого клиента (новые ядра).

    Проверяется на самом себе: устройство открывается и читается свой fdinfo.
    """
    try:
        descriptor = os.open(node, os.O_RDWR | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        return "drm-engine-" in (read_text(Path(f"/proc/self/fdinfo/{descriptor}")) or "")
    finally:
        os.close(descriptor)


# --- поиск ----------------------------------------------------------------


def find_gpus(sys_root: Path) -> list:
    sources = []
    for card in sorted(sys_root.glob("class/drm/card*")):
        if not CARD.fullmatch(card.name):
            continue  # это разъём монитора, например card1-DP-1
        device = card / "device"
        driver = driver_name(device)
        idle = sorted(card.glob("gt/gt*/rc6_residency_ms"))
        idle = idle or sorted(card.glob("power/rc6_residency_ms"))
        idle = idle or sorted(device.glob("tile*/gt*/gtidle/idle_residency_ms"))
        if (device / "gpu_busy_percent").exists():
            sources.append(PercentFile(driver, device, device / "gpu_busy_percent"))
        elif idle:
            sources.append(TimeCounter(driver, device, idle, 1e-3, idle=True))
        elif driver not in VIRTUAL_DRIVERS | {"nvidia"} and any(device.glob("drm/renderD*")):
            sources.append(Unsupported(driver, f"драйвер {driver} не сообщает общую загрузку"))
    # Закрытый драйвер NVIDIA виден и без узла card*.
    nvidia = sorted(sys_root.glob("bus/pci/drivers/nvidia/*:*:*.*"))
    if nvidia:
        sources.append(Nvidia(nvidia))
    return sources


def find_npus(sys_root: Path) -> list:
    sources = []
    for accel in sorted(sys_root.glob("class/accel/accel*")):
        device = accel / "device"
        driver = driver_name(device)
        busy = device / "npu_busy_time_us"
        if busy.exists():
            sources.append(TimeCounter(driver, device, [busy], 1e-6, idle=False))
        elif driver == "amdxdna":
            sources.append(AmdNpu(sorted(sys_root.glob("class/drm/card*/device/gpu_metrics"))))
        else:
            name = driver or accel.name
            sources.append(Unsupported(name, f"драйвер {name} не сообщает общую загрузку"))
    return sources


class Devices:
    """Устройства одного вида; список сверяется с системой раз в 30 секунд.

    Драйвер может загрузиться после входа в сеанс, а внешняя видеокарта — появиться.
    """

    def __init__(self, sys_root: Path, find) -> None:
        self.sys_root = sys_root
        self.find = find
        self.sources: list = []
        self.checked: float | None = None

    def update(self, now: float) -> None:
        if self.checked is not None and now - self.checked < DETECT_SECONDS:
            return
        self.checked = now
        found = self.find(self.sys_root)
        # Прежние источники хранят счётчики, поэтому без изменений остаются они.
        if [self._key(s) for s in found] != [self._key(s) for s in self.sources]:
            self.sources = found

    @staticmethod
    def _key(source) -> tuple:
        places = [getattr(source, k, None) for k in ("device", "devices", "paths", "metrics_files")]
        # nvidia-smi могли установить уже после запуска.
        missing = source.problem if isinstance(source, Nvidia) else None
        return type(source), source.name, *map(str, places), missing

    def named(self, name: str):
        return next((s for s in self.sources if s.name == name), None)

    def sample(self, now: float) -> dict:
        """Загрузка самого занятого устройства, названия источников и причина отказа."""
        loads = [source.load(now) for source in self.sources]
        known = [value for value in loads if value is not None]
        problems = [s.problem for s in self.sources if s.problem]
        return {
            "load": max(known) if known else None,
            "source": ", ".join(dict.fromkeys(s.name for s in self.sources)) or None,
            "problem": "; ".join(problems) or None,
        }
