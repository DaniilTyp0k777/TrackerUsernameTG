"""
valuation.py — оценка рыночной стоимости юзернейма в TON.

scorer.py отвечает на вопрос «красивый ли ник» (0-100), а этот модуль —
«сколько за него реально заплатят на Fragment». Модель эвристическая:

    value = база_по_длине × множитель_слова × тематика × поправка_рынка
            + бонус_аналогов

  * Длина — короткие дороже (LENGTH_BASE — ориентир для ника из одного
    реального слова; дальше умножается на множители ниже).
  * Словарь — одно реальное слово ×1.0, два слова ×0.2, частично слова ×0.06,
    мусор ×0.02. Лит-спик, цифры и «_» дополнительно режут цену.
  * Тематика — IT / крипта / финансы ×1.8 (так продается на Fragment).
  * Рынок — поправка по медиане продаж этой длины из fragment_sales.
  * Аналоги — если в базе есть похожий проданный ник (@crypto для @cryptolord),
    добавляется доля его цены: price × (длина корня / длина ника)² × COMPARABLE_FACTOR,
    но не больше max(4 × оценка ника, 50 TON).
  * Точное совпадение с продажей — возвращается цена сделки.

Все коэффициенты вынесены в константы — подстраивай под свои наблюдения.

Быстрая проверка:  python valuation.py
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from fragment_data import SOLD, Comparable, FragmentDB, format_ton
from scorer import UsernameScorer
from wordlists import PREMIUM_CATEGORIES, flatten, load_dictionary, words_by_category

# Порог «дорогого» ника — такие подсвечиваются золотым.
GOLD_THRESHOLD_TON = 50.0

# Ориентир цены (TON) для ника из одного реального слова данной длины.
LENGTH_BASE = {4: 2500, 5: 900, 6: 300, 7: 120, 8: 55, 9: 30, 10: 18, 11: 12, 12: 8}
LONG_BASE = 5  # 13+ символов

THEME_MULT = 1.8           # IT / крипта / финансы
COMPARABLE_FACTOR = 0.001  # какая доля цены похожего проданного ника переносится
COMPARABLE_CAP_MULT = 4.0  # бонус аналога — не больше 4× собственной оценки ника...
COMPARABLE_CAP_MIN = 50.0  # ...но до 50 TON разрешено всегда
LEET_DIGITS = set("013457")


@dataclass
class Valuation:
    """Оценка ника и вклад каждого фактора (для отладки и таблицы)."""

    username: str
    value_ton: float
    parts: dict[str, float] = field(default_factory=dict)
    comparable: Optional[Comparable] = None
    is_word: bool = False
    premium: bool = False

    @property
    def is_gold(self) -> bool:
        return self.value_ton > GOLD_THRESHOLD_TON

    def short(self) -> str:
        return f"{format_ton(self.value_ton)} TON"


class Valuator:
    """Оценщик. Без базы Fragment тоже работает — только без аналогов и рыночной поправки."""

    def __init__(self, db: Optional[FragmentDB] = None,
                 dictionary: Optional[dict[str, list[str]]] = None) -> None:
        self.db = db
        self.dictionary = dictionary or (db.dictionary if db else load_dictionary())
        self.words = flatten(self.dictionary)
        self.premium = {w for w in words_by_category(self.dictionary, PREMIUM_CATEGORIES) if len(w) >= 2}
        # Переиспользуем покрытие словарем из скоринга (динамическое программирование).
        self.scorer = UsernameScorer(self.words)
        self.length_factor = self._market_length_factor()

    def _market_length_factor(self) -> dict[int, float]:
        """Насколько продажи этой длины дороже/дешевле средней (мягко, 0.7..1.5)."""
        if not self.db or not self.db.count():
            return {}
        stats = self.db.length_stats()
        if stats.empty:
            return {}
        overall = float(stats["median_price"].median())
        return {
            int(row.length): min(1.5, max(0.7, (row.median_price / overall) ** 0.3))
            for row in stats.itertuples(index=False)
        }

    # ------------------------------------------------------------------
    def estimate(self, username: str) -> Valuation:
        name = username.lower().lstrip("@")
        parts: dict[str, float] = {}

        # 0. Точное совпадение с продажей — цена известна.
        if self.db:
            exact = self.db.lookup(name)
            if exact and exact.status == SOLD:
                return Valuation(name, exact.price_ton, {"fragment_sale": exact.price_ton}, exact,
                                 is_word=name in self.words, premium=name in self.premium)

        # 1. Длина.
        base = float(LENGTH_BASE.get(len(name), LONG_BASE if len(name) > 12 else LENGTH_BASE[4]))
        parts["length"] = base

        # 2. Словарь (лит-спик расшифровываем, «_» убираем).
        core = name.replace("_", "")
        decoded = self.scorer.decode_leet(core)
        letters = re.sub(r"[^a-z]", "", decoded)
        cov, n_words = self.scorer.coverage(letters)
        is_word = letters in self.words and letters == decoded
        if is_word:
            word_mult = 1.0
        elif cov == 1.0 and n_words == 2:
            word_mult = 0.2
        elif cov == 1.0:
            word_mult = 0.08
        elif cov >= 0.6:
            word_mult = 0.06
        elif cov > 0:
            word_mult = 0.03
        else:
            word_mult = 0.02
        parts["word"] = word_mult

        # 3. Цифры и подчеркивания.
        digits = [c for c in core if c.isdigit()]
        penalty = 1.0
        if digits:
            leet = all(d in LEET_DIGITS for d in digits) and cov >= 0.6
            penalty *= 0.3 if leet else 0.2 ** min(len(digits), 2)
        penalty *= 0.4 ** name.count("_")
        parts["penalty"] = penalty

        # 4. Тематика: хоть один корень из IT / крипты / финансов.
        # Короткие корни (web, eth) — только в начале, иначе «ton» найдется в «button».
        premium = letters in self.premium or any(
            letters.startswith(w) if len(w) == 3 else (letters.startswith(w) or letters.endswith(w))
            for w in self.premium if len(w) >= 3
        )
        theme = THEME_MULT if premium else 1.0
        parts["theme"] = theme

        # 5. Рынок по длине.
        market = self.length_factor.get(len(name), 1.0)
        parts["market"] = round(market, 2)

        value = base * word_mult * penalty * theme * market

        # 6. Аналоги из fragment_sales.
        comparable = None
        if self.db:
            similar = self.db.find_similar(name, limit=1)
            if similar:
                comparable = similar[0]
                share = comparable.relevance ** 2 * COMPARABLE_FACTOR
                if comparable.status != SOLD:
                    share *= 0.5  # ставка на аукционе — еще не сделка
                bonus = comparable.price_ton * share * penalty
                # Аналог не должен «перекрикивать» сам ник: @news за 994k
                # не делает @newsbot тысячником.
                bonus = min(bonus, max(COMPARABLE_CAP_MULT * value, COMPARABLE_CAP_MIN) * penalty)
                parts["comparable"] = round(bonus, 1)
                value += bonus

        return Valuation(name, round(value, 1), parts, comparable, is_word, premium)


# ---------------------------------------------------------------------------
_default: Optional[Valuator] = None


def estimate_value(username: str, db: Optional[FragmentDB] = None) -> float:
    """
    Цена ника в TON. Без db используется оценщик по умолчанию
    (база fragment_sales из data/cache.sqlite3, если она есть).
    """
    global _default
    if db is not None:
        return Valuator(db).estimate(username).value_ton
    if _default is None:
        _default = Valuator(FragmentDB())
    return _default.estimate(username).value_ton


if __name__ == "__main__":
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as tmp:
        demo = FragmentDB(Path(tmp) / "demo.sqlite3")
        print(demo.ensure_data())
        val = Valuator(demo)
        for sample in ["crypto", "cryptolord", "cryptowave", "cryptofund2", "webdev", "bankpay",
                       "darkpilot", "h4ck3r_dev", "zexor", "newsbot", "wallet", "xkjdhsjdf"]:
            v = val.estimate(sample)
            mark = "GOLD" if v.is_gold else "    "
            hint = v.comparable.describe() if v.comparable else ""
            print(f"{mark} {sample:14} {v.value_ton:>10.1f} TON  {v.parts}  {hint}")
        demo.close()
