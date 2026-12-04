import asyncio
import sys

from .browser import resolve_cdp_endpoint
from .config import DASHBOARD_URL, Config, UserError, load_environment
from .native_browser import open_login_browser


async def _login() -> None:
    config = Config.from_env()
    if config.cdp_endpoint == "auto":
        resolve_cdp_endpoint(config)
        print("Основная сессия Яндекса обнаружена. Дополнительный браузер не запускается.")
        print(f"Проверьте вход на {DASHBOARD_URL} в основном Яндексе, затем выполните make.")
        print("При новом подключении бот может вызвать запрос разрешения в браузере.")
        return
    already_running = await open_login_browser(config)
    print(
        "Отдельный Яндекс уже запущен."
        if already_running
        else "Отдельный Яндекс запущен обычным способом."
    )
    print(f"Откройте {DASHBOARD_URL} и войдите в нужный аккаунт вручную.")
    print("Оставьте этот браузер открытым и запустите бота командой make.")
    print(
        "Если здесь тоже HTTP 403, вход пока невозможен: проверьте доступ к сайту в обычном Яндексе и обратитесь в поддержку Фоксфорда."
    )


def main() -> None:
    load_environment()
    try:
        asyncio.run(_login())
    except UserError as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        pass
    except Exception:
        print(
            "Не удалось открыть страницу для входа. Проверьте настройки браузера.", file=sys.stderr
        )
        sys.exit(1)
