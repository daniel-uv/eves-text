"""Автоматическая загрузка Ollama для приложения.

Если в системе не установлена Ollama, приложение скачивает официальный
архив для текущей ОС в свою папку данных, проверяет контрольную сумму и
распаковывает его. После этого служба Ollama запускается из этой папки.
Модуль не зависит от GTK и может работать в фоновом потоке.
"""

from __future__ import annotations

import hashlib
import http.client
import os
import platform
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Callable

RELEASE_BASE = "https://github.com/ollama/ollama/releases/latest/download"
USER_AGENT = "Eve's-Text-Ollama-Setup"
CHUNK_SIZE = 256 * 1024
TIMEOUT = 60


class OllamaSetupError(RuntimeError):
    """Не удалось скачать или распаковать Ollama."""


class OllamaSetupCancelled(OllamaSetupError):
    """Загрузка Ollama отменена пользователем."""


def data_dir() -> Path:
    """Папка данных приложения для скачанных компонентов."""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA")
        if base:
            return Path(base) / "Eve's Text"
        return Path.home() / "AppData" / "Local" / "Eve's Text"
    base = os.environ.get("XDG_DATA_HOME")
    if base:
        return Path(base) / "eves-text"
    return Path.home() / ".local" / "share" / "eves-text"


def runtime_dir() -> Path:
    """Куда приложение устанавливает свою копию Ollama."""
    return data_dir() / "ollama"


def managed_executable() -> Path:
    """Путь к исполняемому файлу установленной приложением Ollama."""
    if sys.platform == "win32":
        return runtime_dir() / "ollama.exe"
    return runtime_dir() / "bin" / "ollama"


def asset_name() -> str:
    """Имя архива Ollama для текущей системы."""
    machine = platform.machine().lower()
    if sys.platform == "win32":
        if machine in ("arm64", "aarch64"):
            return "ollama-windows-arm64.zip"
        return "ollama-windows-amd64.zip"
    if machine in ("aarch64", "arm64"):
        return "ollama-linux-arm64.tar.zst"
    return "ollama-linux-amd64.tar.zst"


def find_ollama() -> str | None:
    """Путь к исполняемому файлу ollama или None."""
    found = shutil.which("ollama")
    if found and Path(found).is_file():
        return found

    if sys.platform == "win32":
        candidates: list[Path] = []
        local = os.environ.get("LOCALAPPDATA")
        if local:
            candidates.append(Path(local) / "Programs" / "Ollama" / "ollama.exe")
        for variable in ("ProgramFiles", "ProgramFiles(x86)"):
            root = os.environ.get(variable)
            if root:
                candidates.append(Path(root) / "Ollama" / "ollama.exe")
        candidates.append(
            Path.home() / "AppData" / "Local" / "Programs" / "Ollama" / "ollama.exe"
        )
    else:
        candidates = [
            Path("/usr/local/bin/ollama"),
            Path("/usr/bin/ollama"),
            Path("/opt/homebrew/bin/ollama"),
            Path.home() / ".local" / "bin" / "ollama",
        ]
    candidates.append(managed_executable())

    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


def parse_sha256sum(text: str, filename: str) -> str:
    """Находит контрольную сумму файла в sha256sum.txt с GitHub Releases."""
    for line in text.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        digest = parts[0].strip().lower()
        name = parts[1].lstrip("*")
        if Path(name).name != filename:
            continue
        if len(digest) == 64 and all(ch in "0123456789abcdef" for ch in digest):
            return digest
    raise OllamaSetupError(
        f"Не удалось получить контрольную сумму Ollama для {filename}."
    )


def _fetch_sha256(asset: str, base_url: str, timeout: float = 30) -> str:
    url = f"{base_url.rstrip('/')}/sha256sum.txt"
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            text = response.read().decode("utf-8", "replace")
    except (OSError, http.client.HTTPException) as exc:
        raise OllamaSetupError(
            "Не удалось получить контрольную сумму Ollama.\n"
            f"Проверьте подключение к интернету и попробуйте ещё раз.\n{exc}"
        ) from exc
    return parse_sha256sum(text, asset)


def _download_part(
    url: str,
    part: Path,
    on_bytes: Callable[[int, int], None] | None = None,
    cancel=None,
    timeout: float = TIMEOUT,
) -> None:
    """Скачивает архив в ``part``, продолжая недокачанный файл через Range."""
    existing = part.stat().st_size if part.is_file() else 0
    headers = {"User-Agent": USER_AGENT}
    if existing:
        headers["Range"] = f"bytes={existing}-"
    request = urllib.request.Request(url, headers=headers)
    try:
        response = urllib.request.urlopen(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        if exc.code == 416 and existing:
            # Файл уже скачан полностью — контрольная сумма проверит это.
            return
        raise OllamaSetupError(
            f"Не удалось скачать Ollama: ошибка {exc.code} {exc.reason}"
        ) from exc
    except (OSError, http.client.HTTPException) as exc:
        raise OllamaSetupError(
            "Не удалось скачать Ollama.\n"
            f"Проверьте подключение к интернету и попробуйте ещё раз.\n{exc}"
        ) from exc

    with response:
        status = getattr(response, "status", None) or response.getcode()
        length = int(response.headers.get("Content-Length") or 0)
        if existing and status == 206:
            mode = "ab"
            done = existing
            content_range = response.headers.get("Content-Range", "")
            total = 0
            if "/" in content_range:
                try:
                    total = int(content_range.rsplit("/", 1)[1])
                except ValueError:
                    total = 0
            if total <= 0:
                total = done + length
        else:
            mode = "wb"
            done = 0
            total = length

        if on_bytes is not None:
            on_bytes(done, total)
        part.parent.mkdir(parents=True, exist_ok=True)
        last_report = 0.0
        try:
            with part.open(mode) as handle:
                while True:
                    if cancel is not None and cancel.is_set():
                        raise OllamaSetupCancelled("Загрузка Ollama отменена.")
                    chunk = response.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    handle.write(chunk)
                    done += len(chunk)
                    now = time.monotonic()
                    if on_bytes is not None and (
                        now - last_report >= 0.2 or done == total
                    ):
                        last_report = now
                        on_bytes(done, total)
        except OllamaSetupCancelled:
            raise
        except (OSError, http.client.HTTPException) as exc:
            raise OllamaSetupError(
                "Соединение прервалось во время скачивания Ollama.\n"
                "Попробуйте ещё раз — загрузка продолжится с того же места.\n"
                f"{exc}"
            ) from exc


def _sha256_file(path: Path, cancel=None) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            if cancel is not None and cancel.is_set():
                raise OllamaSetupCancelled("Проверка Ollama отменена.")
            block = handle.read(1024 * 1024)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def _extract_zip(archive: Path, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    root = destination.resolve()
    try:
        with zipfile.ZipFile(archive) as bundle:
            for info in bundle.infolist():
                target = (destination / info.filename).resolve()
                if target != root and root not in target.parents:
                    raise OllamaSetupError(
                        "Архив Ollama содержит недопустимый путь."
                    )
            bundle.extractall(destination)
    except zipfile.BadZipFile as exc:
        raise OllamaSetupError("Архив Ollama повреждён.") from exc


def _extract_tar_zst(archive: Path, destination: Path) -> None:
    zstd = shutil.which("zstd")
    if zstd is None:
        raise OllamaSetupError(
            "Для распаковки Ollama нужна программа zstd.\n"
            "Установите её командой: sudo apt install zstd"
        )
    tar = shutil.which("tar")
    if tar is None:
        raise OllamaSetupError("Для распаковки Ollama нужна программа tar.")
    destination.mkdir(parents=True, exist_ok=True)
    decompressor = subprocess.Popen(
        [zstd, "-dc", str(archive)],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    assert decompressor.stdout is not None
    extractor = subprocess.Popen(
        [tar, "-xf", "-", "-C", str(destination)],
        stdin=decompressor.stdout,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    decompressor.stdout.close()
    _, stderr = extractor.communicate()
    decompressor.wait()
    if extractor.returncode != 0:
        detail = stderr.decode("utf-8", "replace").strip()
        raise OllamaSetupError(
            "Не удалось распаковать архив Ollama."
            + (f"\n{detail}" if detail else "")
        )


def extract_archive(archive: Path, destination: Path, name: str | None = None) -> None:
    """Распаковывает архив Ollama (zip для Windows, tar.zst для Linux)."""
    kind = (name or archive.name).lower()
    if kind.endswith(".zip"):
        _extract_zip(archive, destination)
    elif kind.endswith((".tar.zst", ".tzst")):
        _extract_tar_zst(archive, destination)
    else:
        raise OllamaSetupError(f"Неизвестный формат архива Ollama: {kind}")


def ensure_ollama(
    progress: Callable[[str, int, int], None] | None = None,
    cancel=None,
    base_url: str | None = None,
) -> str:
    """Устанавливает Ollama в папку приложения и возвращает путь к файлу.

    ``progress(phase, completed, total)`` получает фазы ``ollama_download``,
    ``ollama_verify`` и ``ollama_extract``. При установленной копии ничего
    не скачивается. ``cancel`` — threading.Event для отмены загрузки.
    """
    executable = managed_executable()
    if executable.is_file():
        return str(executable)

    base = (base_url or RELEASE_BASE).rstrip("/")
    asset = asset_name()
    downloads = data_dir() / "downloads"
    downloads.mkdir(parents=True, exist_ok=True)
    part = downloads / (asset + ".part")
    url = f"{base}/{asset}"

    def report(phase: str, completed: int, total: int) -> None:
        if progress is not None:
            progress(phase, completed, total)

    expected = _fetch_sha256(asset, base)

    for attempt in range(2):
        if cancel is not None and cancel.is_set():
            raise OllamaSetupCancelled("Загрузка Ollama отменена.")
        resume_size = part.stat().st_size if part.is_file() else 0
        report("ollama_download", resume_size, 0)
        _download_part(
            url,
            part,
            on_bytes=lambda done, total: report("ollama_download", done, total),
            cancel=cancel,
        )
        report("ollama_verify", 0, 0)
        actual = _sha256_file(part, cancel)
        if actual == expected:
            break
        part.unlink(missing_ok=True)
        if attempt == 1:
            raise OllamaSetupError(
                "Контрольная сумма скачанной Ollama не совпала.\n"
                "Попробуйте скачать ещё раз."
            )

    if cancel is not None and cancel.is_set():
        raise OllamaSetupCancelled("Загрузка Ollama отменена.")
    report("ollama_extract", 0, 0)

    final_dir = runtime_dir()
    staging = final_dir.with_name(final_dir.name + ".new")
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True, exist_ok=True)
    try:
        extract_archive(part, staging, name=asset)
        relative = executable.relative_to(final_dir)
        installed = staging / relative
        if not installed.is_file():
            raise OllamaSetupError(
                "В архиве Ollama не найден исполняемый файл."
            )
        if sys.platform != "win32":
            os.chmod(installed, 0o755)
        if final_dir.exists():
            shutil.rmtree(final_dir)
        final_dir.parent.mkdir(parents=True, exist_ok=True)
        staging.replace(final_dir)
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)

    part.unlink(missing_ok=True)
    return str(executable)
