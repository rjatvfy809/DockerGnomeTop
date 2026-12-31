#!/usr/bin/python3
"""Выдуманные данные вместо сборщика: для снимков экрана без имён своих контейнеров."""

import json
import math
import random
import time

GIB = 1024**3
SERVICES = [
    # имя, CPU %, RAM ГиБ, GPU %, NPU %
    ("shop-llm-1", 6.0, 3.1, 38.0, 21.0),
    ("shop-postgres-1", 4.2, 0.9, None, None),
    ("shop-api-1", 3.1, 0.4, None, None),
    ("shop-transcoder-1", 2.4, 0.3, 17.0, None),
    ("shop-worker-1", 1.8, 0.5, None, None),
    ("shop-redis-1", 0.6, 0.1, None, None),
    ("shop-nginx-1", 0.3, 0.05, None, None),
]


def wave(base, step, phase):
    swing = 1 + 0.45 * math.sin(step / 23 + phase) + 0.2 * math.sin(step / 5 + phase * 3)
    return round(max(0.0, base * swing * random.uniform(0.85, 1.15)), 2)


def sample(step, when):
    containers = []
    for index, (name, cpu, ram, gpu, npu) in enumerate(SERVICES):
        containers.append({
            "id": f"demo{index}", "name": name, "cpu": wave(cpu, step, index),
            "ram": int(ram * GIB * (1 + 0.05 * math.sin(step / 60 + index))),
            "gpu": wave(gpu, step, index) if gpu else 0.0,
            "gpu_mem": int(1.4 * GIB) if gpu and gpu > 30 else 0,
            "npu": wave(npu, step, index) if npu else 0.0,
            "gpu_access": gpu is not None, "npu_access": npu is not None,
        })
    host = {"cpu": 31.0, "gpu": 64.0, "npu": 24.0, "ram": 17 * GIB,
            "ram_total": 30 * GIB, "cpus": 12, "docker_ok": True,
            "gpu_source": "amdgpu", "npu_source": "amdxdna", "gpu_problem": None, "npu_problem": None}
    return {"time": when, "host": host, "containers": containers}


def main():
    random.seed(7)
    start = time.time() - 300
    for step in range(300):
        print(json.dumps(sample(step, start + step)), flush=True)
    step = 300
    while True:
        time.sleep(1)
        print(json.dumps(sample(step, time.time())), flush=True)
        step += 1


if __name__ == "__main__":
    main()
