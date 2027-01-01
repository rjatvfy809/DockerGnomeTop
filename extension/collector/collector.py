#!/usr/bin/python3
"""Сборщик нагрузки Docker-контейнеров: раз в интервал пишет строку JSON в stdout.

CPU и RAM берутся из cgroup v2. Источники GPU и NPU выбираются автоматически
по драйверу (devices.py), доли контейнеров — из /proc/<pid>/fdinfo, nvidia-smi
или xrt-smi. Прав root не требуется.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

from devices import AmdNpu, Devices, Nvidia, counts_clients, find_gpus, find_npus
from util import clamp_percent, parse_number, read_text, run

CONTAINER_ID = re.compile(r"[0-9a-f]{64}")
PID_CGROUP = re.compile(r"docker[-/]([0-9a-f]{64})")
CGROUP_PATTERNS = ("system.slice/docker-*.scope", "docker/*")
METADATA_TTL = 30.0
INSPECT_RETRY = 5.0
INSPECT_LIMIT = 64 * 1024**2
IDLE_EXEC_TTL = 5.0
EXEC_LIMIT = 1024**2
MAX_EXEC_USERS = 4
SIZE_UNITS = {"": 1, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3}
GPU_MEMORY = re.compile(r"(vram|gtt|local|system|stolen)\d*")
# Не выводят счётчик, пока клиент ничего не посчитал: его отсутствие значит ноль.
COUNTING_DRIVERS = {"amdgpu", "i915", "xe", "amdxdna_accel_driver"}
NPU_DRIVERS = {"amdxdna_accel_driver", "intel_vpu"}
UNKNOWN = {"gpu_access": False, "npu_access": False, "drm": False, "nvidia": False}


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


def device_requests(host: dict) -> set[str]:
    """Устройства из `--gpus` и CDI (`--device nvidia.com/gpu=all`)."""
    found = set()
    for request in host.get("DeviceRequests") or []:
        names = [request.get("Driver") or "", *(request.get("DeviceIDs") or [])]
        text = " ".join(names).lower()
        capabilities = {c for group in request.get("Capabilities") or [] for c in group}
        if "/npu" in text:
            found.add("npu")
        elif "amd" in text or "intel" in text:
            found.add("drm")
        elif "nvidia" in text or "gpu" in capabilities:
            found.add("nvidia")
    return found


def runtime_devices(info: dict, host: dict) -> set[str]:
    """Устройства от среды запуска производителя (`--runtime nvidia` или amd)."""
    runtime = host.get("Runtime") or ""
    kind = {"nvidia": "nvidia", "amd": "drm"}.get(runtime)
    if kind is None:
        return set()
    prefix = f"{runtime.upper()}_VISIBLE_DEVICES="
    for item in (info.get("Config") or {}).get("Env") or []:
        if item.startswith(prefix):
            return set() if item.removeprefix(prefix) in ("", "void", "none") else {kind}
    return set()


def device_access(info: dict) -> set[str]:
    """Что доступно контейнеру: "drm" (/dev/dri), "nvidia", "npu"."""
    host = info.get("HostConfig") or {}
    sources = [item.get("PathOnHost") or "" for item in host.get("Devices") or []]
    sources += [item.get("Source") or "" for item in info.get("Mounts") or []]
    if host.get("Privileged") or "/dev" in sources:
        return {"drm", "nvidia", "npu"}
    found = device_requests(host) | runtime_devices(info, host)
    for kind, prefixes in (
        ("drm", ("/dev/dri", "/dev/kfd")),
        ("nvidia", ("/dev/nvidia",)),
        ("npu", ("/dev/accel",)),
    ):
        if any(source.startswith(prefixes) for source in sources):
            found.add(kind)
    return found


class Containers:
    """Имена и доступ к устройствам; docker вызывается только для новых id."""

    def __init__(self) -> None:
        self.known: dict[str, dict] = {}
        self.refreshed = float("-inf")
        self.retry_at = float("-inf")

    def update(self, ids: list[str], now: float) -> None:
        stale = now - self.refreshed > METADATA_TTL
        wanted = ids if stale else [i for i in ids if i not in self.known]
        # Недоступный docker не опрашивается каждый раз: ответа можно ждать секундами.
        if wanted and now >= self.retry_at:
            if self._inspect(wanted):
                self.refreshed = now if stale else self.refreshed
            else:
                self.retry_at = now + INSPECT_RETRY
        self.known = {i: self.known[i] for i in ids if i in self.known}

    def _inspect(self, ids: list[str]) -> bool:
        # Если контейнер уже исчез, docker вернёт код 1, но остальные выведет.
        command = ["docker", "inspect", "--type", "container", *ids]
        try:
            items = json.loads(run(command, limit=INSPECT_LIMIT, any_code=True) or "[]")
        except ValueError:
            return False
        for item in items:
            access = device_access(item)
            self.known[item["Id"]] = {
                "name": item["Name"].lstrip("/"),
                "gpu_access": bool(access & {"drm", "nvidia"}),
                "npu_access": "npu" in access,
                "drm": "drm" in access,
                "nvidia": "nvidia" in access,
            }
        return bool(items)

    def get(self, cid: str) -> dict:
        return self.known.get(cid) or {"name": cid[:12], **UNKNOWN}


# --- fdinfo ---------------------------------------------------------------


def parse_fdinfo(text: str) -> dict | None:
    """Счётчики одного клиента DRM (GPU или NPU) из одного файла fdinfo.

    engines: {движок: (занято, всего или None, число движков)}. Драйверы сообщают либо
    наносекунды (amdgpu, i915), либо такты вместе с их общим числом (xe).
    """
    fields = {}
    for line in text.splitlines():
        key, separator, value = line.partition(":")
        if separator and key.startswith("drm-"):
            fields[key.strip()] = value.strip()
    client = fields.get("drm-client-id")
    if client is None:
        return None
    numbers = {key: parse_number(value) for key, value in fields.items()}

    def number(key: str) -> int | None:
        return numbers[key][0] if numbers.get(key) else None

    engines = {}
    for key, value in numbers.items():
        if value is None:
            continue
        if key.startswith("drm-engine-") and value[1] == "ns":
            name, whole = key.removeprefix("drm-engine-"), None
        elif key.startswith("drm-cycles-"):
            name = key.removeprefix("drm-cycles-")
            whole = number(f"drm-total-cycles-{name}")
            if whole is None:
                continue
        else:
            continue
        engines[name] = (value[0], whole, number(f"drm-engine-capacity-{name}") or 1)
    return {
        "key": (fields.get("drm-pdev", ""), client),
        "npu": fields.get("drm-driver") in NPU_DRIVERS,
        "counts": bool(engines) or fields.get("drm-driver") in COUNTING_DRIVERS,
        "engines": engines,
        "memory": resident_memory(numbers),
    }


def resident_memory(numbers: dict[str, tuple[int, str] | None]) -> int:
    """Память устройства; старые ядра называют её drm-memory-*, новые drm-resident-*."""
    regions: dict[str, int] = {}
    for prefix in ("drm-memory-", "drm-resident-"):
        for key, value in numbers.items():
            region = key.removeprefix(prefix)
            if value and key.startswith(prefix) and GPU_MEMORY.fullmatch(region):
                regions[region] = value[0] * SIZE_UNITS.get(value[1], 1)
    return sum(regions.values())


def read_fdinfo(pid: int, proc: Path) -> list[str] | None:
    """fdinfo дескрипторов GPU и NPU процесса; None, если нет прав на чтение."""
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
            if not os.readlink(directory / fd).startswith(("/dev/dri/", "/dev/accel/")):
                continue
            texts.append((proc / str(pid) / "fdinfo" / fd).read_text(errors="replace"))
        except PermissionError:
            return None
        except OSError:
            continue
    return texts


def process_identity(pid: int, proc: Path) -> tuple[str, list[int]] | None:
    """("uid:gid", номера процесса во вложенных пространствах pid от хоста вглубь)."""
    status = read_text(proc / str(pid) / "status") or ""
    uid = re.search(r"^Uid:\s+(\d+)", status, re.MULTILINE)
    gid = re.search(r"^Gid:\s+(\d+)", status, re.MULTILINE)
    numbers = re.search(r"^NSpid:((?:\s+\d+)+)$", status, re.MULTILINE)
    if not (uid and gid and numbers):
        return None
    return f"{uid.group(1)}:{gid.group(1)}", [int(n) for n in numbers.group(1).split()]


def start_time(pid: int, proc: Path) -> int | None:
    # Имя процесса в скобках может содержать пробелы и скобки.
    fields = (read_text(proc / str(pid) / "stat") or "").rpartition(")")[2].split()
    return int(fields[19]) if len(fields) > 19 else None


def inner_pids(pids: list[int], denied: list[int], proc: Path) -> dict[str, list[int]]:
    """{"uid:gid": номера процессов denied, какими их видит сам контейнер}.

    Глубину пространства pid задаёт главный процесс контейнера — самый старый:
    остальные могут жить глубже (Docker в Docker) или ещё только входить в контейнер.
    """
    found = {pid: identity for pid in pids if (identity := process_identity(pid, proc))}
    ages = [(started, len(found[pid][1])) for pid in found if (started := start_time(pid, proc)) is not None]
    if not ages:
        return {}
    depth = min(ages)[1]
    users: dict[str, list[int]] = {}
    for pid in denied:
        if pid in found and len(found[pid][1]) >= depth:
            owner, numbers = found[pid]
            users.setdefault(owner, []).append(numbers[depth - 1])
    return users


def split_grep(output: str) -> list[str]:
    """Разобрать вывод `grep -H` обратно в тексты отдельных файлов."""
    files: dict[str, list[str]] = {}
    for line in output.splitlines():
        name, separator, rest = line.partition(":")
        if separator:
            files.setdefault(name, []).append(rest)
    return ["\n".join(lines) for lines in files.values()]


def exec_fdinfo(cid: str, user: str, pids: list[int]) -> list[str] | None:
    """Прочитать fdinfo процессов pids изнутри контейнера от имени их владельца.

    Все подряд читать нельзя: с `--pid host` и `--pid container:` контейнер видит
    чужие процессы, и их нагрузка приписалась бы ему.
    """
    paths = " ".join(f"/proc/{pid}/fdinfo/*" for pid in pids)
    script = f'grep -sH "^drm-" {paths}; true'
    output = run(["docker", "exec", "-u", user, cid, "sh", "-c", script], timeout=3.0, limit=EXEC_LIMIT)
    return None if output is None else split_grep(output)


class FdinfoSampler:
    """Загрузка GPU и NPU контейнером по счётчикам его клиентов DRM."""

    def __init__(self, proc: Path) -> None:
        self.proc = proc
        self.previous: dict[str, tuple[float, dict]] = {}
        self.idle_until: dict[str, float] = {}
        self.failed_until: dict[str, float] = {}

    def forget_missing(self, present: dict) -> None:
        self.previous = {c: v for c, v in self.previous.items() if c in present}
        self.idle_until = {c: v for c, v in self.idle_until.items() if c in present}
        self.failed_until = {c: v for c, v in self.failed_until.items() if c in present}

    def _collect(self, cid: str, cgroup: Path, now: float) -> list[str] | None:
        texts: list[str] = []
        denied: list[int] = []
        pids = cgroup_pids(cgroup)
        for pid in pids:
            found = read_fdinfo(pid, self.proc)
            if found is None:
                denied.append(pid)
            else:
                texts.extend(found)
        if not denied or now < self.idle_until.get(cid, 0.0):
            return texts
        # Зависший или неподходящий контейнер не должен тормозить каждый замер.
        if now < self.failed_until.get(cid, 0.0):
            return None
        users = inner_pids(pids, denied, self.proc)
        if not users:
            return texts  # процессы успели завершиться
        inside = []
        for user in sorted(users)[:MAX_EXEC_USERS]:
            found = exec_fdinfo(cid, user, users[user])
            if found is None:
                self.failed_until[cid] = now + IDLE_EXEC_TTL
                return None
            inside.extend(found)
        if not inside:
            self.idle_until[cid] = now + IDLE_EXEC_TTL
        return texts + inside

    def sample(self, cid: str, cgroup: Path, now: float) -> dict | None:
        """{"gpu": %, "npu": %, "memory": байты}; None, если fdinfo не прочитать."""
        texts = self._collect(cid, cgroup, now)
        if texts is None:
            self.previous.pop(cid, None)
            return None
        # Один клиент виден через несколько дескрипторов — ключ убирает повторы.
        clients = {c["key"]: c for c in map(parse_fdinfo, texts) if c}
        previous = self.previous.get(cid)
        self.previous[cid] = (now, clients)
        result = {"memory": sum(c["memory"] for c in clients.values() if not c["npu"])}
        for kind, npu in (("gpu", False), ("npu", True)):
            after = {key: c for key, c in clients.items() if c["npu"] == npu}
            result[kind] = None
            if previous is not None:
                result[kind] = engine_load(previous[1], after, now - previous[0])
        return result


def engine_load(before: dict, after: dict, elapsed: float) -> float | None:
    """Загрузка самого занятого движка; None, если драйвер не ведёт счётчиков."""
    if elapsed <= 0 or (after and not any(c["counts"] for c in after.values())):
        return None
    busy: dict[tuple[str, str], float] = {}
    for key, client in after.items():
        old = before.get(key)
        if old is None:
            continue
        for name, (used, whole, capacity) in client["engines"].items():
            used_before, whole_before, _ = old["engines"].get(name, (used, whole, capacity))
            period = elapsed * 1e9 if whole is None else whole - (whole_before or 0)
            if period > 0:
                # Одноимённые движки разных видеокарт складывать нельзя.
                engine = (key[0], name)
                share = max(0, used - used_before) / (period * capacity)
                busy[engine] = busy.get(engine, 0.0) + share
    return clamp_percent(max(busy.values(), default=0.0) * 100)


# --- NVIDIA ---------------------------------------------------------------


def nvidia_usage(processes: list | None, proc: Path) -> dict[str, tuple[float, int]] | None:
    """{контейнер: (загрузка самой занятой видеокарты, память)} по процессам."""
    if processes is None:
        return None
    loads: dict[str, dict[str, int]] = {}
    memory: dict[str, int] = {}
    for gpu, pid, load, used in processes:
        cid = pid_container(pid, proc)
        if cid:
            cards = loads.setdefault(cid, {})
            cards[gpu] = cards.get(gpu, 0) + load
            memory[cid] = memory.get(cid, 0) + used
    return {c: (clamp_percent(max(cards.values())), memory[c]) for c, cards in loads.items()}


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
                except (KeyError, TypeError, ValueError):
                    continue
    return contexts


def read_xrt() -> dict | None:
    """Отчёт xrt-smi. Он умеет писать только в файл, поэтому файл создаётся в памяти."""
    descriptor = os.memfd_create("docker-gnome-top-npu")
    try:
        command = ["xrt-smi", "examine", "-r", "aie-partitions", "-f", "JSON"]
        output = ["-o", f"/proc/self/fd/{descriptor}", "--force"]
        if run([*command, *output], pass_fds=(descriptor,)) is None:
            return None
        return json.loads(os.pread(descriptor, os.fstat(descriptor).st_size, 0))
    except (OSError, ValueError):
        return None
    finally:
        os.close(descriptor)


def pid_container(pid: int, proc: Path) -> str | None:
    match = PID_CGROUP.search(read_text(proc / str(pid) / "cgroup") or "")
    return match.group(1) if match else None


class NpuSampler:
    """Делит общую загрузку NPU по доле завершённых заданий контейнера."""

    def __init__(self, proc: Path) -> None:
        self.proc = proc
        self.previous: dict[tuple[int, str], int] | None = None

    def shares(self) -> dict[str, float] | None:
        document = read_xrt()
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


class Host:
    def __init__(self, proc: Path) -> None:
        self.proc = proc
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


# --- цикл -----------------------------------------------------------------


class Collector:
    def __init__(self, sys_root: Path, proc: Path) -> None:
        self.cgroup_root = sys_root / "fs/cgroup"
        self.containers = Containers()
        self.host = Host(proc)
        self.proc = proc
        self.gpus = Devices(sys_root, find_gpus)
        self.npus = Devices(sys_root, find_npus)
        self.fdinfo = FdinfoSampler(proc)
        self.npu = NpuSampler(proc)
        self.npu_counts_clients: bool | None = None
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

    def _shared_usage(self, metas: list[dict]) -> tuple[dict | None, dict | None]:
        """Запросы, общие для всех контейнеров: nvidia-smi и xrt-smi.

        Выполняются, только если есть контейнер, которому они нужны.
        """
        nvidia = shares = None
        card = self.gpus.named("nvidia")
        if isinstance(card, Nvidia) and any(m["nvidia"] for m in metas):
            nvidia = nvidia_usage(card.processes(), self.proc)
        npu = next((s for s in self.npus.sources if isinstance(s, AmdNpu)), None)
        if npu and any(m["npu_access"] for m in metas):
            if self.npu_counts_clients is None:
                self.npu_counts_clients = any(map(counts_clients, Path("/dev/accel").glob("accel*")))
            if not self.npu_counts_clients:
                shares = self.npu.shares()
        else:
            self.npu.previous = None
        return nvidia, shares

    def _device_usage(
        self, cid: str, cgroup: Path, now: float, nvidia: dict | None, shares: dict | None, npu: float | None
    ) -> dict:
        """Загрузка GPU и NPU контейнером: None — нет данных, 0 — не используется."""
        meta = self.containers.get(cid)
        drm = any(not isinstance(s, Nvidia) for s in self.gpus.sources) and meta["drm"]
        own_npu = meta["npu_access"] and self.npus.sources
        usage = {"gpu": 0.0, "gpu_mem": 0, "npu": 0.0}
        found = None
        if drm or (own_npu and self.npu_counts_clients):
            found = self.fdinfo.sample(cid, cgroup, now)
        loads = []
        if drm:
            loads.append(found and found["gpu"])
            usage["gpu_mem"] += found["memory"] if found else 0
        if meta["nvidia"] and self.gpus.named("nvidia"):
            load, memory = (None, 0) if nvidia is None else nvidia.get(cid, (0.0, 0))
            loads.append(load)
            usage["gpu_mem"] += memory
        if loads:
            usage["gpu"] = max((v for v in loads if v is not None), default=None)
        if own_npu:
            if self.npu_counts_clients:
                usage["npu"] = found and found["npu"]
            elif shares is None or npu is None:
                usage["npu"] = None
            else:
                usage["npu"] = clamp_percent(npu * shares.get(cid, 0.0))
        return usage

    def sample(self) -> dict:
        cgroups = find_cgroups(self.cgroup_root)
        now = time.monotonic()
        self.containers.update(list(cgroups), now)
        self.gpus.update(now)
        self.npus.update(now)
        gpu, npu = self.gpus.sample(now), self.npus.sample(now)
        used, total = self.host.ram()
        host = {
            "cpu": self.host.cpu(),
            "gpu": gpu["load"],
            "npu": npu["load"],
            "ram": used,
            "ram_total": total,
            "cpus": self.cpus,
            "gpu_source": gpu["source"],
            "npu_source": npu["source"],
            "gpu_problem": gpu["problem"],
            "npu_problem": npu["problem"],
            "docker_ok": not cgroups or bool(self.containers.known),
        }
        metas = {cid: self.containers.get(cid) for cid in cgroups}
        nvidia, shares = self._shared_usage(list(metas.values()))
        items = []
        for cid, cgroup in cgroups.items():
            now = time.monotonic()
            items.append({
                "id": cid[:12],
                "cpu": self._cpu(cid, cgroup, now),
                "ram": read_ram(cgroup),
                **self._device_usage(cid, cgroup, now, nvidia, shares, npu["load"]),
                **{key: metas[cid][key] for key in ("name", "gpu_access", "npu_access")},
            })
        self.cpu_previous = {c: v for c, v in self.cpu_previous.items() if c in cgroups}
        self.fdinfo.forget_missing(cgroups)
        return {"time": time.time(), "host": host, "containers": items}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--interval", type=float, default=2.0, help="секунды, 1-5")
    parser.add_argument("--count", type=int, default=0, help="число строк, 0 — без конца")
    args = parser.parse_args()
    interval = min(5.0, max(1.0, args.interval))

    collector = Collector(Path("/sys"), Path("/proc"))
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
