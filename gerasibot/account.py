import re
import unicodedata

from .config import UserError

STATUSES = ["authorized", "not_authorized", "unknown"]
ACCOUNT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "status": {"type": "string", "enum": STATUSES},
        "name": {"type": "string"},
        "grade": {"type": "string"},
        "email": {"type": "string"},
    },
    "required": ["status", "name", "grade", "email"],
}


def _normalize(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def validate_account(account: object, evidence: object) -> dict:
    if not isinstance(evidence, dict) or not evidence.get("ok"):
        error = evidence if isinstance(evidence, dict) else {}
        raise UserError(
            error.get("code", "NO_BROWSER_EVIDENCE"),
            error.get(
                "message", "Codex не получил данные из браузера. Проверьте инструмент Фоксфорда."
            ),
        )
    if (
        not isinstance(account, dict)
        or account.get("status") not in STATUSES
        or set(account) != set(ACCOUNT_SCHEMA["required"])
        or any(
            not isinstance(account[key], str) or len(account[key]) > 200
            for key in ("name", "grade", "email")
        )
    ):
        raise UserError("CODEX_RESULT", "Codex вернул некорректный результат. Повторите запрос.")
    snapshot = evidence.get("snapshot")
    if not isinstance(snapshot, dict):
        raise UserError("NO_BROWSER_EVIDENCE", "Не получен текст страницы Фоксфорда.")
    top = _normalize(
        "\n".join(snapshot.get(key, "") for key in ("header_text", "top_controls", "top_area_text"))
    )
    text = _normalize(top + "\n" + snapshot.get("visible_text", ""))
    if any(
        account[key] and _normalize(account[key]) not in text for key in ("name", "grade", "email")
    ):
        raise UserError(
            "ACCOUNT_UNVERIFIED", "Не удалось подтвердить данные аккаунта по тексту страницы."
        )
    if account["status"] == "authorized":
        if not any(
            value.strip() and _normalize(value) in top
            for value in (account["name"], account["email"])
        ):
            raise UserError(
                "ACCOUNT_UNVERIFIED",
                "Имя или почту не удалось подтвердить в верхнем меню аккаунта.",
            )
        if re.search(r"/user/(?:login|registration)(?:[/?#]|$)", snapshot.get("url", "")):
            raise UserError(
                "ACCOUNT_UNVERIFIED",
                "Фоксфорд открыл страницу входа. Авторизуйтесь в выбранном профиле Яндекса.",
            )
    return account


def format_account(account: dict) -> str:
    if account["status"] == "not_authorized":
        return (
            "В выбранном профиле Яндекс Браузера нет активного входа в Фоксфорд. "
            "Войдите в аккаунт в этом профиле и повторите запрос."
        )
    if account["status"] == "unknown":
        return "Страница Фоксфорда открылась, но определить активный аккаунт по видимым данным не удалось."
    lines = ["Аккаунт Фоксфорд:"]
    if account["name"]:
        lines.append(f"Имя / профиль: {account['name']}")
    if account["grade"]:
        lines.append(f"Класс: {account['grade']}")
    lines.append(
        f"Почта: {account['email']}" if account["email"] else "Почта на странице не отображается."
    )
    lines.append("Данные проверены сейчас в Яндекс Браузере.")
    return "\n".join(lines)
