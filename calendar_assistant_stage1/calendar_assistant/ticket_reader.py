"""Локальное извлечение текста билета. Файл живёт только на время чтения."""

import asyncio
import shutil
import tempfile
from pathlib import Path

from telegram.error import TelegramError

from .config import PROJECT_ROOT

READER = PROJECT_ROOT / ".runtime" / "ticket-text"
MAX_BYTES = 16 * 1024 * 1024
_slots = asyncio.Semaphore(2)


async def read_attachment(attachment):
    if (attachment.file_size or 0) > MAX_BYTES:
        return ""
    try:
        return await read_telegram_file(await attachment.get_file())
    except TelegramError:
        return ""


async def output_of(*command, timeout):
    worker = await asyncio.create_subprocess_exec(*command, stdout=asyncio.subprocess.PIPE,
                                                 stderr=asyncio.subprocess.DEVNULL)
    try:
        output, _ = await asyncio.wait_for(worker.communicate(), timeout=timeout)
    finally:
        if worker.returncode is None:
            worker.kill()
            await worker.wait()
    return output.decode("utf-8", errors="replace").strip()[:9000] if worker.returncode == 0 else ""


async def read_telegram_file(file):
    if (file.file_size or 0) > MAX_BYTES:
        return ""
    try:
        async with _slots:
            with tempfile.TemporaryDirectory(prefix="timlino-ticket-") as folder:
                path = Path(folder) / "ticket"
                await file.download_to_drive(path)
                if path.stat().st_size > MAX_BYTES:
                    return ""
                with path.open("rb") as stream:
                    is_pdf = stream.read(5) == b"%PDF-"
                poppler = shutil.which("pdftotext") or "/opt/homebrew/bin/pdftotext"
                if is_pdf and Path(poppler).is_file():
                    text = await output_of(poppler, "-f", "1", "-l", "6", "-layout", str(path), "-", timeout=12)
                    if sum(c.isalnum() for c in text) >= 40:
                        return text
                if READER.is_file():
                    return await output_of(str(READER), str(path), timeout=35)
    except (OSError, TelegramError, TimeoutError):
        pass
    return ""
