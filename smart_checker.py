"""
smart_checker.py — умный чекер: та же проверка Telegram + сверка с базой Fragment.

checker.py не меняется: SmartChecker вызывает UsernameChecker.check как есть
(кэш, прокси, паузы, FloodWait, Fragment). Сверху: если ник свободен, ищем
в fragment_sales похожие проданные ники и дописываем подсказку:
«свободен, похожий @web3 продан за 224k TON».
"""
from __future__ import annotations

from checker import CheckResult, Status, UsernameChecker


class SmartChecker(UsernameChecker):
    def __init__(self, *args, fragment_db=None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.fragment_db = fragment_db   # fragment_data.FragmentDB или None

    async def check(self, username: str) -> CheckResult:
        result = await super().check(username)
        if result.status != Status.AVAILABLE or self.fragment_db is None:
            return result
        try:
            hint = self.fragment_db.similar_hint(result.username)
        except Exception:  # noqa: BLE001 — аналитика не должна ломать проверку
            hint = ""
        if hint:
            result = CheckResult(result.username, result.status, f"свободен, {hint}", result.cached)
        return result
