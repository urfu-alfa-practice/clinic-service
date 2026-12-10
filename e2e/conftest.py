"""Инфраструктура системных тестов: приложение на чистой базе и браузер Playwright.

Фикстура `server` запускает `python -m app --demo --db <временный файл>` на свободном
порту и дожидается готовности главной страницы. Каждый тест получает собственное
приложение, поэтому тесты независимы: порядок и повторные запуски не влияют на результат.
Тесты работают с приложением только по HTTP, как настоящий пользователь.
"""

import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from urllib.request import urlopen

import pytest
from playwright.sync_api import Playwright

PROJECT_ROOT = Path(__file__).resolve().parent.parent
STARTUP_TIMEOUT_SECONDS = 30.0


def free_port() -> int:
    """Возвращает свободный порт, чтобы тесты не мешали работающему серверу."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def server(tmp_path: Path) -> Iterator[str]:
    """Приложение с демо-данными на чистой временной базе; возвращает базовый адрес."""
    port = free_port()
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "app",
            "--demo",
            "--db",
            str(tmp_path / "clinic.sqlite3"),
            "--port",
            str(port),
        ],
        cwd=PROJECT_ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    base_url = f"http://127.0.0.1:{port}"
    try:
        wait_until_ready(process, base_url)
        yield base_url
    finally:
        stop(process)


def wait_until_ready(process: subprocess.Popen[str], base_url: str) -> None:
    """Ждёт ответа главной страницы; при неудаче объясняет причину с хвостом лога."""
    deadline = time.monotonic() + STARTUP_TIMEOUT_SECONDS
    while True:
        if process.poll() is not None:
            raise RuntimeError(f"Приложение завершилось до готовности.\n{last_log(process)}")
        try:
            with urlopen(base_url, timeout=1) as response:
                if response.status == 200:
                    return
        except OSError:
            pass
        if time.monotonic() > deadline:
            process.kill()
            message = f"Приложение не ответило за {STARTUP_TIMEOUT_SECONDS:.0f} с.\n"
            raise RuntimeError(message + last_log(process))
        time.sleep(0.1)


def last_log(process: subprocess.Popen[str]) -> str:
    """Хвост вывода приложения: без него причина падения не видна."""
    output = process.communicate()[0] or ""
    return output[-2000:]


def stop(process: subprocess.Popen[str]) -> None:
    """Останавливает приложение и дожидается завершения процесса."""
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()


@pytest.fixture
def browser_context_args(
    server: str,
    pytestconfig: pytest.Config,
    playwright: Playwright,
    device: str | None,
    _pw_artifacts_folder: tempfile.TemporaryDirectory,
) -> dict[str, object]:
    """Контекст браузера: страницы открывают относительные адреса приложения.

    Повторяет фикстуру плагина, но с функциональным охватом: родная session-scoped
    опирается на base_url, объявленный устаревшим способом, а в проекте предупреждения
    считаются ошибками.
    """
    context_args: dict[str, object] = {}
    if device:
        context_args.update(playwright.devices[device])
    context_args["base_url"] = server
    if pytestconfig.getoption("--video") in ("on", "retain-on-failure"):
        context_args["record_video_dir"] = _pw_artifacts_folder.name
    return context_args
