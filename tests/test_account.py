import copy
import unittest

from gerasibot.account import format_account, validate_account
from gerasibot.config import UserError

ACCOUNT = {"status": "authorized", "name": "Тестовый ученик", "grade": "4 класс", "email": ""}
EVIDENCE = {
    "ok": True,
    "snapshot": {
        "url": "https://foxford.ru/elementary/dashboard",
        "header_text": "Главная\nТестовый ученик\n4 класс",
        "top_controls": "",
        "visible_text": "Главная\nТестовый ученик\n4 класс",
    },
}


class AccountTests(unittest.TestCase):
    def assert_code(self, code, function, *args):
        with self.assertRaises(UserError) as error:
            function(*args)
        self.assertEqual(error.exception.code, code)

    def test_confirmed_account_without_invented_email(self):
        text = format_account(validate_account(ACCOUNT, EVIDENCE))
        self.assertIn("Тестовый ученик", text)
        self.assertIn("Почта на странице не отображается", text)

    def test_requires_fresh_browser_evidence(self):
        self.assert_code("NO_BROWSER_EVIDENCE", validate_account, ACCOUNT, None)

    def test_rejects_invented_email(self):
        self.assert_code(
            "ACCOUNT_UNVERIFIED",
            validate_account,
            {**ACCOUNT, "email": "invented@example.com"},
            EVIDENCE,
        )

    def test_teacher_in_lesson_content_is_not_current_profile(self):
        evidence = copy.deepcopy(EVIDENCE)
        evidence["snapshot"]["visible_text"] += "\nПреподаватель Тестовый учитель"
        self.assert_code(
            "ACCOUNT_UNVERIFIED",
            validate_account,
            {**ACCOUNT, "name": "Тестовый учитель"},
            evidence,
        )

    def test_login_redirect_is_not_authorized(self):
        evidence = copy.deepcopy(EVIDENCE)
        evidence["snapshot"]["url"] = "https://foxford.ru/user/registration"
        self.assert_code("ACCOUNT_UNVERIFIED", validate_account, ACCOUNT, evidence)

    def test_preserves_browser_error(self):
        self.assert_code(
            "BROWSER_BUSY",
            validate_account,
            ACCOUNT,
            {"ok": False, "code": "BROWSER_BUSY", "message": "Закройте Яндекс."},
        )

    def test_unknown_and_login_results_do_not_publish_partial_fields(self):
        for status in ("unknown", "not_authorized"):
            self.assertNotIn(ACCOUNT["name"], format_account({**ACCOUNT, "status": status}))

    def test_malformed_model_response_is_rejected(self):
        for account in (None, [], {**ACCOUNT, "email": None}, {**ACCOUNT, "unexpected": "field"}):
            with self.subTest(account=account):
                self.assert_code("CODEX_RESULT", validate_account, account, EVIDENCE)
