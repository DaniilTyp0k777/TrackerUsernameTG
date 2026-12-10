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
  * Корни — калибровка по квантилям fragment_sales: для каждого корня берется
    медианный перцентиль цены продаж с этим корнем (0..1) и число таких продаж.
    Выборка Fragment — топовые аукционы, абсолютные цены смещены вверх, поэтому
    используются только ранги: перцентиль 0.5 -> x1, 0.9 -> x3, 0.1 -> x0.33;
    корень без продаж -> перцентиль UNSEEN_ROOT_PCT. Спрос (число продаж) — x0.7..1.3.
    Так ники одной длины и схемы получают разные оценки (раньше 14 из 18 — ровно 24 TON).
  * Рынок — поправка по медианному перцентилю продаж этой длины (тоже ранги).
  * Аналоги — если в базе есть похожий проданный ник (@crypto для @cryptolord),
    оценка растет на долю от себя: × (1 + (длина корня / длина ника)² ×
    перцентиль цены аналога × COMPARABLE_MULT). Абсолютная цена аналога не
    переносится: топовые аукционы (@news за 994k) задирали оценку всех похожих.
  * Точное совпадение с продажей — возвращается цена сделки.

Все коэффициенты вынесены в константы — подстраивай под свои наблюдения.

Быстрая проверка:  python valuation.py
"""
from __future__ import annotations

import bisect
import math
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
COMPARABLE_MULT = 1.5      # аналог с ценой в верхнем перцентиле -> до +150% к оценке
LEET_DIGITS = set("013457")
UNSEEN_ROOT_PCT = 0.35     # корень без продаж на Fragment — чуть ниже медианы
ROOT_SPREAD = 4.0          # множитель корней = 2 ** (ROOT_SPREAD * (перцентиль - 0.5))
DEMAND_FULL = 10           # столько продаж с корнем — максимальный спрос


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

    def breakdown(self) -> str:
        """Разбивка оценки: база 120 x слова 0.2 x тема 1.8 x корни 1.6 x рынок 0.9 + аналог 3."""
        p = self.parts
        if "fragment_sale" in p:
            return f"сделка Fragment {format_ton(p['fragment_sale'])}"
        labels = (("length", "база"), ("word", "слова"), ("penalty", "штраф"), ("theme", "тема"),
                  ("roots", "корни"), ("market", "рынок"), ("form", "звучание"))
        out = " × ".join(f"{label} {p[key]:g}" for key, label in labels
                         if key in p and not (key != "length" and p[key] == 1.0))
        if p.get("comparable"):
            out += f" + аналог {p['comparable']:g}"
        return out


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
        self.root_pct: dict[str, list[float]] = {}
        self.cat_pct: dict[str, float] = {}     # медианный перцентиль продаж категории
        self._prices: list[float] = []
        self.length_factor: dict[int, float] = {}
        self._calibrate()

    def _calibrate(self) -> None:
        """
        Квантильная калибровка по fragment_sales: перцентиль цены каждой продажи
        внутри выборки -> списки перцентилей по корням и по длинам.
        Длина: медианный перцентиль 0.5 -> x1, 0.8 -> x1.5, 0.2 -> x0.66 (мягко).
        """
        if not self.db or not self.db.count():
            return
        sold = self.db.sold()
        if sold.empty:
            return
        pct = sold["price_ton"].rank(pct=True)
        self._prices = sorted(float(x) for x in sold["price_ton"])
        by_len: dict[int, list[float]] = {}
        by_cat: dict[str, list[float]] = {}
        for name, p in zip(sold["username"], pct):
            for r in self.db.roots_of(name):
                self.root_pct.setdefault(r, []).append(float(p))
            by_len.setdefault(len(name), []).append(float(p))
            by_cat.setdefault(self.db.category_of(name), []).append(float(p))
        self.cat_pct = {c: _median(v) for c, v in by_cat.items() if len(v) >= 3}
        self.length_factor = {n: round(2 ** (1.2 * (_median(v) - 0.5)), 2)
                              for n, v in by_len.items() if len(v) >= 3}

    def price_pct(self, price: float) -> float:
        """Перцентиль цены внутри выборки продаж Fragment (0..1)."""
        if not self._prices:
            return 0.5
        return bisect.bisect_right(self._prices, price) / len(self._prices)

    def _unseen_pct(self, root: str) -> float:
        """
        Корень без продаж: перцентиль его категории на Fragment (finance, crypto, ...)
        со скидкой за отсутствие своих сделок; категории нет — UNSEEN_ROOT_PCT.
        """
        cat = self.db.category_of(root) if self.db else "other"
        if cat in self.cat_pct and cat != "other":
            return round(self.cat_pct[cat] - 0.1, 3)
        return UNSEEN_ROOT_PCT - 0.05 * (len(root) > 5)

    def root_factor(self, name: str) -> float:
        """Множитель по перцентилям продаж корней ника и спросу на них (x0.17..x5)."""
        if not self.root_pct or not self.db:
            return 1.0
        roots = self.db.roots_of(name)
        pcts = [_median(self.root_pct[r]) if r in self.root_pct else self._unseen_pct(r) for r in roots]
        level = sum(pcts) / len(pcts) if pcts else UNSEEN_ROOT_PCT
        sales = sum(len(self.root_pct.get(r, [])) for r in roots)
        demand = 0.7 + 0.6 * min(1.0, math.log1p(sales) / math.log1p(DEMAND_FULL))
        return round(2 ** (ROOT_SPREAD * (level - 0.5)) * demand, 2)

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

        # 5. Корни (квантили продаж) и рынок по длине.
        roots = self.root_factor(letters)
        parts["roots"] = roots
        market = self.length_factor.get(len(name), 1.0)
        parts["market"] = round(market, 2)

        value = base * word_mult * penalty * theme * roots * market

        # 6. Аналоги из fragment_sales.
        comparable = None
        if self.db:
            similar = self.db.find_similar(name, limit=1)
            if similar:
                comparable = similar[0]
                share = comparable.relevance ** 2 * self.price_pct(comparable.price_ton) * COMPARABLE_MULT
                if comparable.status != SOLD:
                    share *= 0.5  # ставка на аукционе — еще не сделка
                bonus = value * share
                parts["comparable"] = round(bonus, 1)
                value += bonus

        return Valuation(name, round(value, 1), parts, comparable, is_word, premium)


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    mid = len(ordered) // 2
    return ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2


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
            print(f"{mark} {sample:14} {v.value_ton:>10.1f} TON  {v.breakdown()}  {hint}")
        demo.close()
