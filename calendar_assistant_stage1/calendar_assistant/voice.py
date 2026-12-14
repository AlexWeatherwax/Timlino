"""Локальная расшифровка голосовых сообщений Telegram с помощью whisper.cpp."""

import asyncio
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from telegram.error import TelegramError

from .config import PROJECT_ROOT

MODEL = PROJECT_ROOT / ".runtime" / "ggml-small.bin"
MAX_BYTES = 12 * 1024 * 1024
MAX_SECONDS = 180


def executable(name):
    return shutil.which(name) or f"/opt/homebrew/bin/{name}"


def transcribe_file(source: Path, folder: Path) -> str:
    decoded = folder / "voice.wav"
    output = folder / "speech"
    for args, limit in (
        ([executable("opusdec"), "--quiet", "--rate", "16000", source, decoded], 15),
        ([executable("whisper-cli"), "-m", MODEL, "-l", "ru", "-f", decoded, "-nt", "-otxt",
          "-of", output, "-nf", "-sns"], 100),
    ):
        subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       check=True, timeout=limit)
    return " ".join(output.with_suffix(".txt").read_text(encoding="utf-8").split())


async def transcribe(voice, slots):
    duration = voice.duration
    if hasattr(duration, "total_seconds"):
        duration = duration.total_seconds()
    if duration > MAX_SECONDS or (voice.file_size or 0) > MAX_BYTES:
        raise ValueError("Пришли, пожалуйста, голосовое до трёх минут и до 12 МБ.")
    try:
        async with slots:
            with TemporaryDirectory(prefix="timlino-voice-") as directory:
                folder = Path(directory)
                source = folder / "voice.ogg"
                attachment = await voice.get_file()
                if (attachment.file_size or 0) > MAX_BYTES:
                    raise ValueError("Файл слишком большой. Пришли голосовое до 12 МБ.")
                await attachment.download_to_drive(custom_path=source)
                text = await asyncio.to_thread(transcribe_file, source, folder)
    except (OSError, subprocess.SubprocessError, TelegramError, UnicodeError) as exc:
        raise ValueError("Не удалось разобрать голосовое. Повтори его или напиши, что нужно изменить.") from exc
    if not text or len(text) > 3200:
        raise ValueError("Можешь повторить покороче? Хочу точно понять, что нужно сделать.")
    return text
