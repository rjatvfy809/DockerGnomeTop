#!/usr/bin/python3
"""Сборщик нагрузки Docker-контейнеров: раз в интервал пишет строку JSON в stdout.

CPU и RAM берутся из cgroup v2, GPU из /proc/<pid>/fdinfo (или через docker exec,
если процесс чужой), NPU из xrt-smi. Прав root не требуется.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

CONTAINER_ID = re.compile(r"[0-9a-f]{64}")
PID_CGROUP = re.compile(r"docker[-/]([0-9a-f]{64})")
CGROUP_PATTERNS = ("system.slice/docker-*.scope", "docker/*")
METADATA_TTL = 30.0
IDLE_EXEC_TTL = 5.0
MAX_EXEC_USERS = 4
SIZE_UNITS = {"": 1, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3}


def read_text(path: Path) -> str | None:
    try:
        return path.read_text()
    except OSError:
        return None


def run(command: list[str], timeout: float = 5.0) -> str | None:
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None


def clamp_percent(value: float) -> float:
    return round(min(100.0, max(0.0, value)), 2)


# --- cgroup ---------------------------------------------------------------


def find_cgroups(root: Path) -> dict[str, Path]:
    found = {}
    for pattern in CGROUP_PATTERNS:
        for path in root.glob(pattern):
            match = CONTAINER_ID.search(path.name)
            if match and path.is_dir():
                found[match.group()] = path
    return found


def stat_value(text: str, key: str) -> int | None:
    match = re.search(rf"^{key} (\d+)$", text, re.MULTILINE)
    return int(match.group(1)) if match else None


def read_cpu_usec(cgroup: Path) -> int | None:
    return stat_value(read_text(cgroup / "cpu.stat") or "", "usage_usec")


def read_ram(cgroup: Path) -> int | None:
    """Память как в `docker stats`: без неактивного файлового кеша."""
    current = read_text(cgroup / "memory.current")
    if current is None:
        return None
    cache = stat_value(read_text(cgroup / "memory.stat") or "", "inactive_file") or 0
    return max(0, int(current) - cache)


def cgroup_pids(cgroup: Path) -> list[int]:
    pids = []
    for procs in cgroup.rglob("cgroup.procs"):
        pids.extend(int(line) for line in (read_text(procs) or "").split())
    return pids


# --- сведения о контейнерах -----------------------------------------------


def device_access(info: dict) -> tuple[bool, bool]:
    """Может ли контейнер вообще обратиться к GPU и NPU."""
    host = info.get("HostConfig") or {}
    if host.get("Privileged"):
        return True, True
    sources = [item.get("PathOnHost", "") for item in host.get("Devices") or []]
    sources += [item.get("Source", "") for item in info.get("Mounts") or []]
    whole_dev = "/dev" in sources
    gpu = whole_dev or any(s.startswith(("/dev/dri", "/dev/kfd")) for s in sources)
    npu = whole_dev or any(s.startswith("/dev/accel") for s in sources)
    return gpu, npu


class Containers:
    """Имена и доступ к устройствам; docker вызывается только для новых id."""

    def __init__(self) -> None:
        self.known: dict[str, dict] = {}
        self.refreshed = 0.0

    def update(self, ids: list[str], now: float) -> None:
        stale = now - self.refreshed > METADATA_TTL
        wanted = ids if stale else [i for i in ids if i not in self.known]
        if wanted:
            self._inspect(wanted)
        if stale:
            self.refreshed = now
        self.known = {i: self.known[i] for i in ids if i in self.known}

    def _inspect(self, ids: list[str]) -> None:
        # Если контейнер уже исчез, docker вернёт код 1, но остальные выведет.
        try:
            output = subprocess.run(
                ["docker", "inspect", "--type", "container", *ids],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            ).stdout
            items = json.loads(output or "[]")
        except (OSError, subprocess.TimeoutExpired, ValueError):
            return
        for item in items:
            gpu, npu = device_access(item)
            self.known[item["Id"]] = {
                "name": item["Name"].lstrip("/"),
                "gpu_access": gpu,
                "npu_access": npu,
            }

    def get(self, cid: str) -> dict:
        return self.known.get(cid) or {
            "name": cid[:12],
            "gpu_access": False,
            "npu_access": False,
        }


# --- GPU ------------------------------------------------------------------


def parse_size(value: str) -> int:
    number, _, unit = value.partition(" ")
    return int(number) * SIZE_UNITS.get(unit, 1)


def parse_fdinfo(text: str) -> tuple[tuple[str, str], dict[str, int], int] | None:
    """(клиент DRM, наносекунды по движкам, байты памяти) из одного fdinfo."""
    fields = {}
    for line in text.splitlines():
        key, separator, value = line.partition(":")
        if separator and key.startswith("drm-"):
            fields[key] = value.strip()
    client = fields.get("drm-client-id")
    if client is None:
        return None
    engines = {
        key.removeprefix("drm-engine-"): int(value.split()[0])
        for key, value in fields.items()
        if key.startswith("drm-engine-") and value.endswith(" ns")
    }
    memory = 0
    for region in ("vram", "gtt"):
        value = fields.get(f"drm-resident-{region}") or fields.get(f"drm-memory-{region}")
        memory += parse_size(value) if value else 0
    return (fields.get("drm-pdev", ""), client), engines, memory


def read_fdinfo(pid: int, proc: Path) -> list[str] | None:
    """fdinfo DRM-дескрипторов процесса; None, если нет прав на чтение."""
    directory = proc / str(pid) / "fd"
    try:
        descriptors = os.listdir(directory)
    except PermissionError:
        return None
    except OSError:
        return []
    texts = []
    for fd in descriptors:
        try:
            if not os.readlink(directory / fd).startswith("/dev/dri/"):
                continue
            texts.append((proc / str(pid) / "fdinfo" / fd).read_text())
        except PermissionError:
            return None
        except OSError:
            continue
    return texts


def process_owner(pid: int, proc: Path) -> str | None:
    status = read_text(proc / str(pid) / "status") or ""
    uid = re.search(r"^Uid:\s+(\d+)", status, re.MULTILINE)
    gid = re.search(r"^Gid:\s+(\d+)", status, re.MULTILINE)
    return f"{uid.group(1)}:{gid.group(1)}" if uid and gid else None


def split_grep(output: str) -> list[str]:
    """Разобрать вывод `grep -H` обратно в тексты отдельных файлов."""
    files: dict[str, list[str]] = {}
    for line in output.splitlines():
        name, separator, rest = line.partition(":")
        if separator:
            files.setdefault(name, []).append(rest)
    return ["\n".join(lines) for lines in files.values()]


def exec_fdinfo(cid: str, user: str) -> list[str] | None:
    """Прочитать fdinfo изнутри контейнера от имени владельца процессов."""
    script = 'grep -sH "^drm-" /proc/[0-9]*/fdinfo/*; true'
    output = run(["docker", "exec", "-u", user, cid, "sh", "-c", script], timeout=3.0)
    return None if output is None else split_grep(output)


class GpuSampler:
    def __init__(self, proc: Path) -> None:
        self.proc = proc
        self.previous: dict[str, tuple[float, dict]] = {}
        self.idle_until: dict[str, float] = {}

    def forget_missing(self, present: dict) -> None:
        self.previous = {c: v for c, v in self.previous.items() if c in present}
        self.idle_until = {c: v for c, v in self.idle_until.items() if c in present}

    def _collect(self, cid: str, cgroup: Path, now: float) -> list[str] | None:
        texts: list[str] = []
        foreign: set[str] = set()
        for pid in cgroup_pids(cgroup):
            found = read_fdinfo(pid, self.proc)
            if found is None:
                owner = process_owner(pid, self.proc)
                if owner:
                    foreign.add(owner)
            else:
                texts.extend(found)
        if not foreign or now < self.idle_until.get(cid, 0.0):
            return texts
        inside = []
        for user in sorted(foreign)[:MAX_EXEC_USERS]:
            found = exec_fdinfo(cid, user)
            if found is None:
                return None
            inside.extend(found)
        if not inside:
            self.idle_until[cid] = now + IDLE_EXEC_TTL
        return texts + inside

    def sample(self, cid: str, cgroup: Path, now: float) -> tuple[float | None, int | None]:
        """Загрузка самого занятого движка в процентах и память GPU."""
        texts = self._collect(cid, cgroup, now)
        if texts is None:
            self.previous.pop(cid, None)
            return None, None
        clients = {}
        for parsed in filter(None, map(parse_fdinfo, texts)):
            clients[parsed[0]] = parsed[1:]
        memory = sum(item[1] for item in clients.values())
        previous = self.previous.get(cid)
        self.previous[cid] = (now, clients)
        if previous is None:
            return None, memory
        return engine_load(previous[1], clients, now - previous[0]), memory


def engine_load(before: dict, after: dict, elapsed: float) -> float:
    busy: dict[str, int] = {}
    for client, (engines, _) in after.items():
        old = before.get(client)
        if old is None:
            continue
        for name, value in engines.items():
            busy[name] = busy.get(name, 0) + max(0, value - old[0].get(name, value))
    if not busy or elapsed <= 0:
        return 0.0
    return clamp_percent(max(busy.values()) / (elapsed * 1e9) * 100)


# --- NPU ------------------------------------------------------------------


def parse_xrt(document: dict) -> dict[tuple[int, str], int]:
    """{(pid, контекст): число завершённых заданий} из отчёта xrt-smi."""
    contexts = {}
    for device in document.get("devices", []):
        partitions = (device.get("aie_partitions") or {}).get("partitions") or []
        for partition in partitions:
            for context in partition.get("hw_contexts") or []:
                try:
                    key = (int(context["pid"]), str(context["context_id"]))
                    contexts[key] = int(context["command_completions"])
                except (KeyError, ValueError):
                    continue
    return contexts


def read_xrt(report: Path) -> dict | None:
    command = ["xrt-smi", "examine", "-r", "aie-partitions", "-f", "JSON"]
    if run([*command, "-o", str(report), "--force"]) is None:
        return None
    try:
        return json.loads(report.read_text())
    except (OSError, ValueError):
        return None


def pid_container(pid: int, proc: Path) -> str | None:
    match = PID_CGROUP.search(read_text(proc / str(pid) / "cgroup") or "")
    return match.group(1) if match else None


class NpuSampler:
    """Делит общую загрузку NPU по доле завершённых заданий контейнера."""

    def __init__(self, proc: Path, report: Path) -> None:
        self.proc = proc
        self.report = report
        self.previous: dict[tuple[int, str], int] | None = None

    def shares(self) -> dict[str, float] | None:
        document = read_xrt(self.report)
        if document is None:
            self.previous = None
            return None
        current = parse_xrt(document)
        previous, self.previous = self.previous, current
        if previous is None:
            return None
        done = {key: max(0, value - previous.get(key, 0)) for key, value in current.items()}
        total = sum(done.values())
        shares: dict[str, float] = {}
        for (pid, _), count in done.items():
            cid = pid_container(pid, self.proc)
            if cid and total:
                shares[cid] = shares.get(cid, 0.0) + count / total
        return shares


# --- весь компьютер -------------------------------------------------------


def parse_npu_metrics(data: bytes) -> float | None:
    """Средняя загрузка колонок NPU из gpu_metrics v3.0 драйвера amdgpu."""
    if len(data) < 62 or data[2:4] != b"\x03\x00":
        return None
    columns = [v for v in struct.unpack_from("<8H", data, 46) if v <= 100]
    return round(sum(columns) / len(columns), 2) if columns else None


class Host:
    def __init__(self, sys_root: Path, proc: Path) -> None:
        self.proc = proc
        self.gpu_files = list(sys_root.glob("class/drm/card*/device/gpu_busy_percent"))
        self.metrics_files = list(sys_root.glob("class/drm/card*/device/gpu_metrics"))
        self.has_npu = any(sys_root.glob("class/accel/accel*"))
        self.previous_cpu: tuple[int, int] | None = None

    def cpu(self) -> float | None:
        fields = [int(v) for v in (self.proc / "stat").read_text().split("\n")[0].split()[1:9]]
        current = (sum(fields), fields[3] + fields[4])
        previous, self.previous_cpu = self.previous_cpu, current
        if previous is None or current[0] <= previous[0]:
            return None
        total = current[0] - previous[0]
        return clamp_percent((total - (current[1] - previous[1])) / total * 100)

    def ram(self) -> tuple[int, int]:
        text = (self.proc / "meminfo").read_text()
        values = dict(re.findall(r"^(\w+):\s+(\d+) kB", text, re.MULTILINE))
        total = int(values["MemTotal"]) * 1024
        return total - int(values["MemAvailable"]) * 1024, total

    def gpu(self) -> float | None:
        values = [int(t) for t in map(read_text, self.gpu_files) if t]
        return float(max(values)) if values else None

    def npu(self) -> float | None:
        if not self.has_npu:
            return None
        for path in self.metrics_files:
            try:
                value = parse_npu_metrics(path.read_bytes())
            except OSError:
                continue
            if value is not None:
                return value
        return None


# --- цикл -----------------------------------------------------------------


class Collector:
    def __init__(self, sys_root: Path, proc: Path, report: Path) -> None:
        self.cgroup_root = sys_root / "fs/cgroup"
        self.containers = Containers()
        self.host = Host(sys_root, proc)
        self.gpu = GpuSampler(proc)
        self.npu = NpuSampler(proc, report)
        self.cpus = os.cpu_count() or 1
        self.cpu_previous: dict[str, tuple[float, int]] = {}

    def _cpu(self, cid: str, cgroup: Path, now: float) -> float | None:
        usage = read_cpu_usec(cgroup)
        if usage is None:
            return None
        previous = self.cpu_previous.get(cid)
        self.cpu_previous[cid] = (now, usage)
        if previous is None or now <= previous[0]:
            return None
        elapsed_usec = (now - previous[0]) * 1e6 * self.cpus
        return clamp_percent((usage - previous[1]) / elapsed_usec * 100)

    def _container(self, cid: str, cgroup: Path, host: dict, shares: dict | None) -> dict:
        meta = self.containers.get(cid)
        now = time.monotonic()
        item = {
            "id": cid[:12],
            "cpu": self._cpu(cid, cgroup, now),
            "ram": read_ram(cgroup),
            "gpu": None if host["gpu"] is None else 0.0,
            "gpu_mem": 0,
            "npu": None if host["npu"] is None else 0.0,
            **meta,
        }
        if meta["gpu_access"] and host["gpu"] is not None:
            item["gpu"], item["gpu_mem"] = self.gpu.sample(cid, cgroup, now)
        if meta["npu_access"] and host["npu"] is not None:
            item["npu"] = None if shares is None else clamp_percent(host["npu"] * shares.get(cid, 0.0))
        return item

    def sample(self) -> dict:
        cgroups = find_cgroups(self.cgroup_root)
        self.containers.update(list(cgroups), time.monotonic())
        used, total = self.host.ram()
        host = {
            "cpu": self.host.cpu(),
            "gpu": self.host.gpu(),
            "npu": self.host.npu(),
            "ram": used,
            "ram_total": total,
            "cpus": self.cpus,
        }
        wants_npu = any(self.containers.get(cid)["npu_access"] for cid in cgroups)
        shares = self.npu.shares() if wants_npu and host["npu"] is not None else None
        items = [self._container(cid, path, host, shares) for cid, path in cgroups.items()]
        self.cpu_previous = {c: v for c, v in self.cpu_previous.items() if c in cgroups}
        self.gpu.forget_missing(cgroups)
        return {"time": time.time(), "host": host, "containers": items}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--interval", type=float, default=2.0, help="секунды, 1-5")
    parser.add_argument("--count", type=int, default=0, help="число строк, 0 — без конца")
    args = parser.parse_args()
    interval = min(5.0, max(1.0, args.interval))

    # Постоянное имя в каталоге сеанса: расширение завершает сборщик через SIGKILL,
    # временные каталоги после этого накапливались бы.
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir())
    collector = Collector(Path("/sys"), Path("/proc"), runtime / "docker-gnome-top-npu.json")
    collector.sample()
    sent = 0
    deadline = time.monotonic() + 1.0
    while not args.count or sent < args.count:
        time.sleep(max(0.0, deadline - time.monotonic()))
        deadline = max(deadline + interval, time.monotonic())
        try:
            print(json.dumps(collector.sample(), separators=(",", ":")), flush=True)
        except BrokenPipeError:
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
            break
        sent += 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
