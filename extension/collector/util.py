"""Чтение файлов и запуск команд, которые не могут подвесить или переполнить сборщик."""

from __future__ import annotations

import os
import re
import select
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path

OUTPUT_LIMIT = 4 * 1024**2
LEADING_NUMBER = re.compile(r"\s*(\d{1,20})(?!\d)\s*(\w*)")


def read_text(path: Path) -> str | None:
    try:
        return path.read_text(errors="replace")
    except OSError:
        return None


def read_int(path: Path) -> int | None:
    number = parse_number(read_text(path) or "")
    return number[0] if number else None


def parse_number(text: str) -> tuple[int, str] | None:
    """(число, единица) из начала строки: "12 KiB" -> (12, "KiB")."""
    match = LEADING_NUMBER.match(text)
    return (int(match.group(1)), match.group(2)) if match else None


def clamp_percent(value: float) -> float:
    return round(min(100.0, max(0.0, value)), 2)


def run(
    command: list[str],
    timeout: float = 5.0,
    limit: int = OUTPUT_LIMIT,
    any_code: bool = False,
    pass_fds: tuple[int, ...] = (),
) -> str | None:
    """stdout команды; None при ошибке, тайм-ауте или выводе больше limit байт.

    Предел нужен потому, что `docker exec` запускает программы из чужого образа.
    """
    deadline = time.monotonic() + timeout
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            pass_fds=pass_fds,
        )
    except OSError:
        return None
    output = bytearray()
    with process:
        try:
            while True:
                left = max(0.0, deadline - time.monotonic())
                if not select.select([process.stdout], [], [], left)[0]:
                    raise subprocess.TimeoutExpired(command, timeout)
                chunk = os.read(process.stdout.fileno(), 65536)
                if not chunk:
                    break
                output += chunk
                if len(output) > limit:
                    raise ValueError("слишком большой вывод")
            code = process.wait(max(0.1, deadline - time.monotonic()))
        except (subprocess.TimeoutExpired, ValueError, OSError):
            process.kill()
            return None
    return output.decode(errors="replace") if code == 0 or any_code else None


class Background:
    """Медленный запрос в отдельном потоке: остальные метрики его не ждут."""

    def __init__(self, query: Callable[[], object], ttl: float = 10.0) -> None:
        self.query = query
        self.ttl = ttl
        self.result: tuple[float, object] | None = None
        self.thread: threading.Thread | None = None

    def _work(self) -> None:
        value = self.query()
        self.result = (time.monotonic(), value)

    def latest(self) -> object | None:
        """Последний ответ не старше ttl; заодно запускает следующий запрос."""
        if self.thread is None or not self.thread.is_alive():
            self.thread = threading.Thread(target=self._work, daemon=True)
            self.thread.start()
        result = self.result
        if result is None or time.monotonic() - result[0] > self.ttl:
            return None
        return result[1]
