"""Установить автозапуск Тимлино и локальной Ollama для текущего пользователя macOS."""

import fcntl
import json
import os
import plistlib
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
PRIVATE = PROJECT / "secrets"
AGENTS = Path.home() / "Library" / "LaunchAgents"
DOMAIN = f"gui/{os.getuid()}"
BOT_LABEL = "ru.timlino.assistant"
MODEL_LABEL = "ru.timlino.ollama"


def launchctl(*args, check=True):
    return subprocess.run(["/bin/launchctl", *args], capture_output=True, text=True, check=check)


def stop_standalone(name, expected):
    """Переносим только ранее запущенный в этой папке экземпляр."""
    pid_file = PRIVATE / f"{name}.pid"
    if not pid_file.is_file():
        return
    pid = int(pid_file.read_text().strip())
    process = subprocess.run(["/bin/ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True)
    if process.returncode or expected not in process.stdout:
        pid_file.unlink(missing_ok=True)
        return
    cwd = subprocess.run(["/usr/sbin/lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"],
                         capture_output=True, text=True)
    if not any(line.startswith("n") and os.path.realpath(line[1:]) == str(PROJECT)
               for line in cwd.stdout.splitlines()):
        raise RuntimeError(f"У процесса {name} другая рабочая папка. Проверь, какой экземпляр обслуживает бота.")
    os.kill(pid, signal.SIGTERM)
    for _ in range(100):
        state = subprocess.run(["/bin/ps", "-p", str(pid), "-o", "stat="], capture_output=True, text=True)
        if state.returncode or state.stdout.strip().startswith("Z"):
            pid_file.unlink(missing_ok=True)
            return
        time.sleep(0.25)
    raise RuntimeError(f"Процесс {name} ещё завершает работу.")


def check_location(label, log_name):
    """После переноса разрешаем заменить только старую службу этого проекта."""
    path = AGENTS / f"{label}.plist"
    if not path.is_file():
        return
    config = plistlib.loads(path.read_bytes())
    previous = Path(config.get("WorkingDirectory", ""))
    if previous == PROJECT:
        return
    # launchd может заново создать пустую папку со старым логом.
    old_log = str(previous / "secrets" / log_name)
    moved = (
        previous.is_absolute() and previous.name == PROJECT.name
        and config.get("Label") == label
        and config.get("StandardOutPath") == old_log
        and config.get("StandardErrorPath") == old_log
        and not (previous / "calendar_assistant" / "bot.py").exists()
        and not (previous / ".env").exists()
        and not (previous / "secrets" / "assistant.sqlite3").exists()
    )
    if not moved:
        raise RuntimeError(f"Служба {label} уже настроена для другой папки.")


def agent(label, arguments, log_name, environment):
    path = AGENTS / f"{label}.plist"
    config = {
        "Label": label, "ProgramArguments": arguments, "WorkingDirectory": str(PROJECT),
        "RunAtLoad": True, "KeepAlive": {"SuccessfulExit": False}, "ThrottleInterval": 15,
        "Umask": 0o077, "StandardOutPath": str(PRIVATE / log_name), "StandardErrorPath": str(PRIVATE / log_name),
        "EnvironmentVariables": environment,
    }
    service = f"{DOMAIN}/{label}"
    if path.exists():
        existing = plistlib.loads(path.read_bytes())
        loaded = launchctl("print", service, check=False)
        if existing == config and loaded.returncode == 0:
            if "state = running" in loaded.stdout:
                if label == MODEL_LABEL:
                    return
                launchctl("kill", "SIGTERM", service)
                for _ in range(120):
                    if "state = running" not in launchctl("print", service, check=False).stdout:
                        break
                    time.sleep(0.25)
            launchctl("kickstart", service)
            return
    with tempfile.NamedTemporaryFile(dir=AGENTS, delete=False) as tmp:
        plistlib.dump(config, tmp)
    os.replace(tmp.name, path)
    if launchctl("print", service, check=False).returncode == 0:
        launchctl("bootout", service)
        for _ in range(120):
            if launchctl("print", service, check=False).returncode:
                break
            time.sleep(0.25)
    launchctl("enable", service)
    for attempt in range(8):
        boot = launchctl("bootstrap", DOMAIN, str(path), check=False)
        if boot.returncode == 0:
            return
        if attempt == 7 or "Input/output error" not in boot.stderr:
            raise RuntimeError(f"launchd не принял {label}: {boot.stderr.strip()}")
        time.sleep(1)


def wait_ready(check, name):
    for _ in range(120):
        if check():
            return
        time.sleep(0.5)
    raise RuntimeError(f"{name} ещё не подтвердил готовность. Проверь закрытый журнал в secrets.")


def main():
    if sys.platform != "darwin" or os.getuid() == 0:
        sys.exit("Запусти установку из обычной учётной записи macOS.")
    os.umask(0o077)
    PRIVATE.mkdir(exist_ok=True, mode=0o700)
    AGENTS.mkdir(parents=True, exist_ok=True)
    with (PRIVATE / "restart.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Тимлино уже запускается. Дождись результата в первом окне.")
            return
        start_services()


def start_services():
    check_location(BOT_LABEL, "bot.log")
    check_location(MODEL_LABEL, "ollama.log")
    python = PROJECT / ".venv/bin/python"
    ollama = shutil.which("ollama")
    if not python.is_file() or not ollama:
        sys.exit("Для запуска нужны окружение .venv и установленная Ollama.")
    sys.path.insert(0, str(PROJECT))
    from calendar_assistant.config import load_settings
    settings = load_settings()
    if not settings.ai_model:
        sys.exit("Укажи загруженную OLLAMA_MODEL в .env.")
    reader = PROJECT / ".runtime" / "ticket-text"
    source = PROJECT / "native" / "ticket_text.swift"
    if not reader.is_file() or source.stat().st_mtime > reader.stat().st_mtime:
        reader.parent.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory() as cache:
            subprocess.run(["/usr/bin/xcrun", "swiftc", "-O", "-module-cache-path", cache,
                            str(source), "-o", str(reader)], check=True)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def model_ready():
        try:
            with opener.open("http://127.0.0.1:11434/api/tags", timeout=2) as res:
                return any(item["name"] == settings.ai_model for item in json.load(res)["models"])
        except OSError:
            return False

    # При наличии независимого сервиса Ollama используем его как есть.
    print("Проверяю локальную модель…")
    own_model = launchctl("print", f"{DOMAIN}/{MODEL_LABEL}", check=False).returncode == 0
    if not model_ready() or (PRIVATE / "ollama.pid").exists() or own_model:
        stop_standalone("ollama", "ollama serve")
        agent(MODEL_LABEL, [ollama, "serve"], "ollama.log",
              {"OLLAMA_HOST": "127.0.0.1:11434", "OLLAMA_NO_CLOUD": "1", "OLLAMA_MAX_LOADED_MODELS": "1"})
    wait_ready(model_ready, "Ollama")
    print("Запускаю бота и проверяю подключение к Telegram…")
    log = PRIVATE / "bot.log"
    offset = log.stat().st_size if log.exists() else 0
    stop_standalone("bot", " -m calendar_assistant.bot")
    proxy_env = {key: value for key, value in os.environ.items()
                 if key.lower() in {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}}
    agent(BOT_LABEL, ["/usr/bin/caffeinate", "-s", str(python), "-u", "-m", "calendar_assistant.bot"],
          "bot.log", proxy_env)

    def bot_ready():
        if not log.exists():
            return False
        with log.open("rb") as stream:
            stream.seek(offset)
            if b"Application started" not in stream.read():
                return False
        return "state = running" in launchctl("print", f"{DOMAIN}/{BOT_LABEL}", check=False).stdout

    wait_ready(bot_ready, "Telegram")
    print("Тимлино запущен. Подключение к Telegram установлено. Можно закрыть окно.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        sys.exit(f"Не удалось запустить Тимлино. {exc}")
