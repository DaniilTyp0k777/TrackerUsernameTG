"""
scorer.py — оценка «ценности» юзернейма от 0 до 100.

Задача скоринга — отсеять мусор (xkjdhsjdf) и поднять наверх короткие,
читаемые и осмысленные ники. Критерии:

  * Длина:       4-5 символов — максимум, 10+ — штраф за каждый лишний символ.
  * Читаемость:  3+ согласные подряд (xkrt) — штраф;
                 чередование гласных и согласных — бонус.
  * Цифры:       нет цифр — бонус; лит-спик (h4ck3r) — нейтрально;
                 «случайные» цифры — штраф.
  * Смысл:       ник целиком состоит из слов словаря — большой бонус,
                 частично — бонус поменьше.
  * Подчеркивания немного снижают ценность (wolf_dev дешевле, чем wolfdev).
"""
from __future__ import annotations

from dataclasses import dataclass, field

VOWELS = set("aeiouy")
# Обратная таблица лит-спика: 4 -> a, 3 -> e и т.д.
LEET_REVERSE = {"4": "a", "3": "e", "1": "i", "0": "o", "5": "s", "7": "t"}

BASE_SCORE = 30


@dataclass
class ScoreBreakdown:
    """Итоговый балл и вклад каждого критерия (удобно для отладки)."""

    total: int
    parts: dict[str, int] = field(default_factory=dict)


class UsernameScorer:
    def __init__(self, dictionary: set[str], min_word_len: int = 3) -> None:
        # Короткие слова (2 буквы) не считаем «смыслом» — они есть почти везде.
        self.words = {w for w in dictionary if len(w) >= min_word_len}
        self.max_word_len = max((len(w) for w in self.words), default=0)

    # ------------------------------------------------------------------
    @staticmethod
    def decode_leet(name: str) -> str:
        """h4ck3r -> hacker. Нелит-спиковые цифры остаются как есть."""
        return "".join(LEET_REVERSE.get(ch, ch) for ch in name)

    def coverage(self, text: str) -> tuple[float, int]:
        """
        Какая доля букв покрыта словами из словаря (динамическое программирование:
        максимизируем число покрытых символов). Возвращает (доля, число слов).
        """
        n = len(text)
        if n == 0:
            return 0.0, 0
        # best[i] = (покрыто символов в text[:i], слов использовано)
        best: list[tuple[int, int]] = [(0, 0)] * (n + 1)
        for i in range(1, n + 1):
            # Вариант 1: символ i-1 не покрыт словом
            cand = best[i - 1]
            # Вариант 2: text[j:i] — слово из словаря
            for j in range(max(0, i - self.max_word_len), i - 2):
                if text[j:i] in self.words:
                    covered = best[j][0] + (i - j)
                    words = best[j][1] + 1
                    # больше покрытие лучше; при равенстве — меньше слов
                    if covered > cand[0] or (covered == cand[0] and words < cand[1]):
                        cand = (covered, words)
            best[i] = cand
        covered, words = best[n]
        return covered / n, words

    # ------------------------------------------------------------------
    def breakdown(self, username: str) -> ScoreBreakdown:
        name = username.lower()
        parts: dict[str, int] = {"base": BASE_SCORE}

        # --- 1. Длина -------------------------------------------------
        length = len(name)
        length_bonus = {4: 30, 5: 26, 6: 20, 7: 14, 8: 8, 9: 2}
        parts["length"] = length_bonus.get(length, -(length - 9) * 5)

        # Для анализа читаемости и смысла убираем "_" и расшифровываем лит-спик.
        core = name.replace("_", "")
        decoded = self.decode_leet(core)
        letters = "".join(ch for ch in decoded if ch.isalpha())

        # --- 2. Читаемость --------------------------------------------
        readability = 0
        run_c = run_v = 0
        for ch in letters:
            if ch in VOWELS:
                run_v += 1
                if run_c >= 3:
                    readability -= 12 * (run_c - 2)   # xkrt — штраф за каждую лишнюю
                run_c = 0
            else:
                run_c += 1
                if run_v >= 3:
                    readability -= 8 * (run_v - 2)    # aaai — тоже нечитаемо
                run_v = 0
        if run_c >= 3:
            readability -= 12 * (run_c - 2)
        if run_v >= 3:
            readability -= 8 * (run_v - 2)
        if len(letters) > 1:
            switches = sum(
                (letters[i] in VOWELS) != (letters[i + 1] in VOWELS)
                for i in range(len(letters) - 1)
            )
            readability += round(15 * switches / (len(letters) - 1))
        parts["readability"] = readability

        # --- 3. Смысл -------------------------------------------------
        cov, word_count = self.coverage(decoded)
        if cov == 1.0 and word_count <= 2:
            meaning = 25          # darkpilot, h4ck3r — целиком из слов
        elif cov == 1.0:
            meaning = 18          # 3+ слова — уже длинновато
        elif cov >= 0.6:
            meaning = 12          # cryptlord (crypt + lord), neonyx
        elif cov > 0:
            meaning = 5
        else:
            meaning = 0
        parts["meaning"] = meaning

        # --- 4. Цифры -------------------------------------------------
        digits = [ch for ch in core if ch.isdigit()]
        if not digits:
            parts["digits"] = 10
        else:
            is_leet = all(d in LEET_REVERSE for d in digits) and cov >= 0.6
            parts["digits"] = 0 if is_leet else -12 * len(digits)

        # --- 5. Подчеркивания -----------------------------------------
        parts["underscore"] = -4 * name.count("_")

        total = max(0, min(100, sum(parts.values())))
        return ScoreBreakdown(total, parts)

    def score(self, username: str) -> int:
        """Балл от 0 до 100."""
        return self.breakdown(username).total


if __name__ == "__main__":
    # Быстрая проверка: python scorer.py
    from wordlists import flatten, load_dictionary

    scorer = UsernameScorer(flatten(load_dictionary()))
    for sample in ["vyna", "zexor", "darkpilot", "cryptlord", "neonyx", "h4ck3r",
                   "h4ck3r_dev", "the_real_wolf", "xkjdhsjdf", "a1b2c3d4"]:
        bd = scorer.breakdown(sample)
        print(f"{sample:15} {bd.total:3}  {bd.parts}")
