"""Install the per-user macOS service without changing system sleep settings."""

import argparse
import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

LABEL = "ru.gerasibot.bot"
ROOT = Path(__file__).resolve().parent


def service_config(root: Path, uv: str, search_path: str) -> dict:
    return {
        "Label": LABEL,
        "ProgramArguments": [uv, "run", "--locked", "python", "-u", str(root / "start.py")],
        "WorkingDirectory": str(root),
        "EnvironmentVariables": {"PATH": search_path},
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 30,
        "ExitTimeOut": 30,
        "Umask": 0o077,
        "StandardOutPath": str(root / ".local/bot.log"),
        "StandardErrorPath": str(root / ".local/bot.log"),
    }


def launchctl(*arguments: str, check: bool = True, quiet: bool = False):
    return subprocess.run(
        ["/bin/launchctl", *arguments],
        check=check,
        stdout=subprocess.DEVNULL if quiet else None,
        stderr=subprocess.DEVNULL if quiet else None,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("install", "start", "stop", "status"))
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("Эта служба предназначена только для macOS.")
    domain = f"gui/{os.getuid()}"
    target = f"{domain}/{LABEL}"
    destination = Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"
    if args.action == "status":
        sys.exit(launchctl("print", target, check=False).returncode)
    if args.action == "stop":
        launchctl("disable", target)
        if launchctl("print", target, check=False, quiet=True).returncode == 0:
            launchctl("bootout", target)
        print("Автозапуск отключён, служба бота остановлена.")
        return
    if args.action == "install":
        uv = shutil.which("uv")
        if uv is None:
            parser.error("Не найден uv. Установите его перед настройкой службы.")
        if not (ROOT / ".env").is_file():
            parser.error("Сначала настройте .env в каталоге проекта.")
        (ROOT / ".local").mkdir(mode=0o700, exist_ok=True)
        destination.parent.mkdir(parents=True, exist_ok=True)
        config = service_config(ROOT, uv, os.environ.get("PATH", "/usr/bin:/bin"))
        temporary = destination.with_suffix(".plist.tmp")
        try:
            with temporary.open("wb") as file:
                plistlib.dump(config, file)
            temporary.chmod(0o600)
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)
        if launchctl("print", target, check=False, quiet=True).returncode == 0:
            launchctl("bootout", target)
    elif not destination.is_file():
        parser.error("Сначала выполните make service-install.")
    launchctl("enable", target)
    if launchctl("print", target, check=False, quiet=True).returncode != 0:
        launchctl("bootstrap", domain, str(destination))
    print("Фоновая служба бота включена. Состояние: make service-status.")


if __name__ == "__main__":
    main()
