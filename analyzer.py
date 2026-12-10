"""
analyzer.py — глубокий анализ юзернейма: смысл, фонетика, визуальная чистота.

Итоговый балл 0-100 складывается из частей (разбивка — UsernameAnalysis.parts,
короткая строка — breakdown_text):

    длина        0-15   короткие дороже (5 символов — максимум)
    ликвидность  0-20   liquidity_points: ранги цен и число продаж похожих ников на
                        Fragment (по корню, категории, длине) — калибровка по квантилям,
                        а не по абсолютным ценам, потому что выборка топовых аукционов
                        смещена вверх
    семантика    0-35   analyze_semantics: реальные корни, тематика, сочетаемость
    фонетика     0-20   analyze_phonetics (0-25) x 0.8: 3+ согласные подряд, чередование
    визуал       0-10   analyze_visuals (0-15) x 2/3: путаница rn/m, l/1, o/0, повторы
    штраф        до -33 analyze_predictability: банальный суффикс (X+bot/box/ai/pay/dev)
                        -25, заезженный корень (встречается в корпусе > 10 раз) -4 каждый

Плюс оценка стоимости в TON (valuation.Valuator) и короткий отчет «почему такой балл».

Быстрая проверка:  python analyzer.py
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Optional

from wordlists import (BANAL_ROOT_LIMIT, BANAL_SUFFIXES, PREMIUM_CATEGORIES, RARE_CATEGORIES,
                       load_dictionary, root_frequency)

BANAL_SUFFIX_PENALTY = 25    # X + bot / box / ai / pay / dev
BANAL_ROOT_PENALTY = 4       # за каждый заезженный корень (не больше двух)

VOWELS = set("aeiouy")

# Короткие слова, которые считаем корнями, хотя в них 2 буквы.
SHORT_ROOTS = {"ai", "io", "my", "go", "up", "me", "hq", "ox"}

# Слова с негативной окраской: ник с ними продается хуже (bug, scam, dump...).
NEGATIVE_WORDS = {
    "bug", "bugs", "fail", "error", "scam", "dump", "rekt", "dead", "sus", "noob",
    "poor", "loss", "debt", "crash", "virus", "spam", "fake", "broke", "glitch",
    "trash", "toxic", "lag", "slow", "weak", "bad", "sad", "ugly", "fraud",
}
# «Сильные» положительные слова-определения. В паре с негативом дают противоречие
# (pure + bug), в паре с тематикой — усиливают (pure + defi).
POSITIVE_WORDS = {
    "pure", "prime", "royal", "gold", "elite", "smart", "fast", "lucky", "rich",
    "best", "top", "super", "mega", "ultra", "true", "real", "bright", "ice",
    "cold", "neo", "alpha", "first", "grand", "magic", "swift", "nova",
}

# Визуально путающиеся сочетания (в нижнем регистре, как в Telegram).
CONFUSABLE_PAIRS = {"rn": "m", "vv": "w", "cl": "d", "nn": "m", "ii": "u"}
# Цифры, которые легко спутать с буквами.
CONFUSABLE_DIGITS = {"1": "l/i", "0": "o", "5": "s", "8": "b", "6": "b", "9": "g"}

# Порядок категорий: первая подходящая — «главная» категория слова.
CATEGORY_ORDER = ("finance", "crypto", "it", "nouns", "games", "english", "slang", "nicks",
                  *RARE_CATEGORIES)


@dataclass
class PartResult:
    """Результат одной функции анализа: балл, заметки для отчета и детали."""

    score: float
    notes: list[str] = field(default_factory=list)
    details: dict = field(default_factory=dict)


@dataclass
class UsernameAnalysis:
    username: str
    score: int                      # 0-100
    value_ton: float                # оценка стоимости (valuation.py)
    parts: dict[str, float]         # вклад каждой части
    report: str                     # короткое объяснение для таблицы
    hint: str = ""                  # похожая продажа на Fragment
    value_breakdown: str = ""       # разбивка оценки TON по компонентам (valuation.py)


class Analyzer:
    """Держит словари и базу Fragment, чтобы не загружать их для каждого ника."""

    def __init__(self, db=None, valuator=None, dictionary_dir: str = "dictionaries") -> None:
        self.db = db                    # fragment_data.FragmentDB или None
        self.valuator = valuator        # valuation.Valuator или None
        self.dictionary = db.dictionary if db is not None else load_dictionary(dictionary_dir)

        self.words = {w for ws in self.dictionary.values() for w in ws if len(w) >= 3}
        self.words |= SHORT_ROOTS
        self.max_word = max(len(w) for w in self.words)
        self.category: dict[str, str] = {}
        for cat in CATEGORY_ORDER:
            for w in self.dictionary.get(cat, []):
                self.category.setdefault(w, cat)

        # Корпус для «банальности» корней: словари + продажи Fragment (+ генофонд
        # и текущая пачка генерации — добавляются через set_corpus).
        self._base_corpus = [w for ws in self.dictionary.values() for w in ws]
        if db is not None:
            self._base_corpus += list(db.dataframe()["username"])
        self.root_counts: dict[str, int] = {}
        self.set_corpus([])
        self._build_liquidity()

    def set_corpus(self, extra_names: list[str]) -> None:
        """Пересчитывает частоту корней с учетом генофонда и свежей пачки ников."""
        self.root_counts = root_frequency(self.words, self._base_corpus + list(extra_names))

    def is_banal_root(self, root: str) -> bool:
        return self.root_counts.get(root, 0) > BANAL_ROOT_LIMIT

    # ------------------------------------------------------------------
    # Разбиение на корни
    # ------------------------------------------------------------------
    def segment(self, letters: str) -> tuple[list[str], float]:
        """
        Разбивает строку на словарные корни (динамическое программирование):
        максимум покрытых букв, при равенстве — меньше слов. defiice -> [defi, ice].
        Возвращает (корни, доля покрытых букв).
        """
        n = len(letters)
        if n == 0:
            return [], 0.0
        # best[i] = (покрыто, -слов, список корней) для letters[:i]
        best: list[tuple[int, int, list[str]]] = [(0, 0, [])] * (n + 1)
        for i in range(1, n + 1):
            cand = best[i - 1]
            for j in range(max(0, i - self.max_word), i - 1):
                piece = letters[j:i]
                if piece in self.words:
                    prev = best[j]
                    option = (prev[0] + len(piece), prev[1] - 1, prev[2] + [piece])
                    if option[:2] > cand[:2]:
                        cand = option
            best[i] = cand
        covered, _, roots = best[n]
        return roots, covered / n

    def split2(self, letters: str) -> Optional[list[str]]:
        """
        Разбиение ровно на два словарных слова, даже если ник сам есть в словаре:
        paybox -> [pay, box], neobank -> [neo, bank], checkup -> [check, up].
        Из нескольких вариантов берем тот, где короткая часть длиннее. None — не делится.
        """
        best: Optional[list[str]] = None
        for i in range(2, len(letters) - 1):
            head, tail = letters[:i], letters[i:]
            if head in self.words and tail in self.words:
                if best is None or min(len(head), len(tail)) > min(map(len, best)):
                    best = [head, tail]
        return best

    def parts_of(self, letters: str) -> list[str]:
        """Корни для генофонда: словарное слово-склейку (paybox) делим на два слова."""
        roots, cov = self.segment(letters)
        if len(roots) == 1 and cov == 1.0:
            return self.split2(letters) or roots
        return roots if cov == 1.0 else []

    # ------------------------------------------------------------------
    # 1. Семантика
    # ------------------------------------------------------------------
    def analyze_semantics(self, username: str) -> PartResult:
        """
        Смысл ника (0-35): из реальных ли слов он состоит, есть ли дорогая
        тематика (IT / крипта / финансы) и сочетаются ли корни.
        defi + ice -> отлично (крипта + «холодное» определение);
        bug + pure -> плохо (негатив + противоречие).
        """
        letters = re.sub(r"[^a-z]", "", username.lower())
        roots, cov = self.segment(letters)
        notes: list[str] = []

        if cov == 1.0 and len(roots) == 1:
            score, notes = 30, ["одно слово"]
        elif cov == 1.0 and len(roots) == 2:
            score = 24
        elif cov == 1.0:
            score, notes = 14, ["3+ корня"]
        elif cov >= 0.6:
            score, notes = 10, ["частично слова"]
        elif cov > 0:
            score, notes = 4, ["почти без смысла"]
        else:
            score, notes = 0, ["нет корней"]

        cats = [self.category.get(r, "other") for r in roots]
        negative = [r for r in roots if r in NEGATIVE_WORDS]
        positive = [r for r in roots if r in POSITIVE_WORDS]
        premium = [r for r, c in zip(roots, cats) if c in PREMIUM_CATEGORIES and r not in NEGATIVE_WORDS]

        if premium:
            score += 5
            notes.append(cats[roots.index(premium[0])])
        if len(roots) >= 2 and premium and not negative:
            # Тематика + определение или две тематики — хорошее сочетание.
            others = [c for r, c in zip(roots, cats) if r not in premium]
            if not others or any(r in POSITIVE_WORDS for r in roots) or set(others) <= {"english", "nouns"}:
                score += 3
                notes.append("сочетается")
        rare = [r for r, c in zip(roots, cats) if c in RARE_CATEGORIES]
        if rare and not negative:
            # Мифология / латынь / Sci-Fi / редкие прилагательные: aether+lord, void+punk.
            # Бонус чуть выше премиум-тематики: у редких корней нет аналогов на Fragment.
            score += 6
            notes.append("редкая тема")
            if len(roots) >= 2 and "сочетается" not in notes:
                score += 3
                notes.append("сочетается")
        if negative:
            score -= 12
            notes.append(f"негатив: {negative[0]}")
            if positive:
                score -= 5
                notes.append("противоречие")

        return PartResult(max(0.0, min(35.0, score)), notes,
                          {"roots": roots, "coverage": round(cov, 2), "categories": cats})

    # ------------------------------------------------------------------
    # 2. Фонетика
    # ------------------------------------------------------------------
    @staticmethod
    def analyze_phonetics(username: str) -> PartResult:
        """
        Произносимость (0-25): штраф за 3+ согласные подряд (xkrt) и 3+ гласные
        (aeio), бонус за чередование гласных и согласных.
        """
        letters = re.sub(r"[^a-z]", "", username.lower())
        if not letters:
            return PartResult(0, ["нет букв"])
        score = 12.0
        notes: list[str] = []

        worst_c = worst_v = run_c = run_v = 0
        for ch in letters:
            if ch in VOWELS:
                run_v, run_c = run_v + 1, 0
            else:
                run_c, run_v = run_c + 1, 0
            worst_c, worst_v = max(worst_c, run_c), max(worst_v, run_v)
        if worst_c >= 3:
            score -= 6 * (worst_c - 2)
            notes.append(f"{worst_c} согл. подряд")
        if worst_v >= 3:
            score -= 4 * (worst_v - 2)
            notes.append(f"{worst_v} гласн. подряд")

        if len(letters) > 1:
            switches = sum((letters[i] in VOWELS) != (letters[i + 1] in VOWELS)
                           for i in range(len(letters) - 1))
            ratio = switches / (len(letters) - 1)
            score += 10 * ratio
            if ratio >= 0.7:
                notes.append("читается легко")
        if not any(ch in VOWELS for ch in letters):
            score -= 8
            notes.append("без гласных")
        if letters[-1] in VOWELS or letters[-1] in "nrlmsx":
            score += 3                       # мягкое окончание: nova, token, lord
        return PartResult(max(0.0, min(25.0, score)), notes, {"worst_consonants": worst_c})

    # ------------------------------------------------------------------
    # 3. Визуал
    # ------------------------------------------------------------------
    @staticmethod
    def analyze_visuals(username: str) -> PartResult:
        """
        Визуальная чистота (0-15): путаница букв (rn = m, vv = w, cl = d),
        цифры, похожие на буквы (l = 1, o = 0), повторы символов, подчеркивания.
        """
        name = username.lower()
        score = 15.0
        notes: list[str] = []

        for pair, looks_like in CONFUSABLE_PAIRS.items():
            if pair in name:
                score -= 3
                notes.append(f"{pair}≈{looks_like}")
        for digit, looks_like in CONFUSABLE_DIGITS.items():
            if digit in name:
                score -= 4
                notes.append(f"{digit}≈{looks_like}")
        other_digits = sum(ch.isdigit() and ch not in CONFUSABLE_DIGITS for ch in name)
        score -= 2 * other_digits
        if re.search(r"(.)\1\1", name):
            score -= 5
            notes.append("тройной повтор")
        elif len(re.findall(r"(.)\1", name)) >= 2:
            score -= 2
            notes.append("много двойных букв")
        if "_" in name:
            score -= 2 * name.count("_")
            notes.append("есть _")
        return PartResult(max(0.0, min(15.0, score)), notes)

    # ------------------------------------------------------------------
    # Базовые параметры и итог
    # ------------------------------------------------------------------
    @staticmethod
    def length_points(username: str) -> float:
        table = {5: 15, 6: 13, 7: 11, 8: 9, 9: 7, 10: 5, 11: 3, 12: 2}
        return float(table.get(len(username), 15 if len(username) < 5 else 1))

    def fragment_hint(self, valuation) -> str:
        """Похожая продажа на Fragment для отчета (из valuation)."""
        comp = getattr(valuation, "comparable", None)
        if comp is None or comp.relation == "точное совпадение":
            return ""
        return comp.describe()

    # ------------------------------------------------------------------
    # 5. Ликвидность (калибровка по рангам продаж Fragment)
    # ------------------------------------------------------------------
    def _build_liquidity(self) -> None:
        """
        Выборка Fragment — топовые аукционы, абсолютные цены смещены вверх. Поэтому
        используем ранги: перцентиль цены каждой продажи (0..1) внутри выборки и
        число продаж с тем же корнем / категорией / длиной (спрос).
        """
        self._liq_root: dict[str, list[float]] = {}
        self._liq_cat: dict[str, list[float]] = {}
        self._liq_len: dict[int, list[float]] = {}
        if self.db is None:
            return
        sold = self.db.sold()
        if sold.empty:
            return
        pct = sold["price_ton"].rank(pct=True)
        for name, p in zip(sold["username"], pct):
            roots, cov = self.segment(re.sub(r"[^a-z]", "", name))
            if cov < 1.0:
                roots = []
            for r in set(roots):
                self._liq_root.setdefault(r, []).append(float(p))
            for c in {self.category.get(r, "other") for r in roots} or {"other"}:
                self._liq_cat.setdefault(c, []).append(float(p))
            self._liq_len.setdefault(len(name), []).append(float(p))

    def liquidity_points(self, name: str, roots: list[str]) -> tuple[float, str]:
        """
        0-20: насколько такие ники продаются (не «красота»).
          * качество (0-10): средний перцентиль цены продаж с тем же корнем (вес 0.5),
            той же категорией (0.3) и той же длиной (0.2);
          * спрос (0-10): сколько продаж у корней и категорий ника (лог-шкала, 20+ = максимум).
        """
        if not getattr(self, "_liq_len", None):
            return 0.0, ""
        cats = {self.category.get(r, "other") for r in roots} or {"other"}
        root_p = [p for r in roots for p in self._liq_root.get(r, [])]
        cat_p = [p for c in cats for p in self._liq_cat.get(c, [])]
        len_p = self._liq_len.get(len(name), [])

        parts, weights = [], []
        for values, w in ((root_p, 0.5), (cat_p, 0.3), (len_p, 0.2)):
            if values:
                parts.append(sum(values) / len(values) * w)
                weights.append(w)
        quality = sum(parts) / sum(weights) if weights else 0.0
        demand_n = len(root_p) + 0.2 * len(cat_p)
        demand = min(1.0, math.log1p(demand_n) / math.log1p(20))
        points = round(10 * quality + 10 * demand, 1)
        note = f"спрос {len(root_p)} прод." if root_p else ""
        return points, note

    # ------------------------------------------------------------------
    # 4. Предсказуемость (штраф)
    # ------------------------------------------------------------------
    def analyze_predictability(self, username: str, roots: Optional[list[str]] = None) -> PartResult:
        """
        Штраф (0..-33) за ники, которые сквоттеры перебрали первыми:
          * банальный суффикс: metabot, dogebox, bankai, gamepay, webdev -> -25;
          * заезженный корень (встречается в корпусе > 10 раз) -> -4 за каждый, максимум 2.
        Реальные слова целиком (robot, inbox) не штрафуются: суффикс считается,
        только если ник разбивается на 2+ корня и последний корень — из стоп-листа.
        """
        if roots is None:
            roots, _ = self.segment(re.sub(r"[^a-z]", "", username.lower()))
        penalty = 0.0
        notes: list[str] = []
        if len(roots) >= 2 and roots[-1] in BANAL_SUFFIXES:
            penalty -= BANAL_SUFFIX_PENALTY
            notes.append(f"банально: -{roots[-1]}")
        banal = [r for r in roots if self.is_banal_root(r)][:2]
        if banal:
            penalty -= BANAL_ROOT_PENALTY * len(banal)
            notes.append("заезжено: " + ", ".join(banal))
        return PartResult(penalty, notes, {"banal_roots": banal})

    def analyze(self, username: str) -> UsernameAnalysis:
        name = username.lower().lstrip("@")
        sem = self.analyze_semantics(name)
        pho = self.analyze_phonetics(name)
        vis = self.analyze_visuals(name)
        roots = sem.details.get("roots") or []
        pred = self.analyze_predictability(name, roots)

        valuation = self.valuator.estimate(name) if self.valuator else None
        if valuation is not None and "fragment_sale" not in valuation.parts:
            # Звучание и вид (0.75..1.25): ники одной длины и схемы оцениваются по-разному.
            form = round(0.75 + 0.5 * (0.6 * pho.score / 25 + 0.4 * vis.score / 15), 2)
            valuation.parts["form"] = form
            valuation.value_ton = round(valuation.value_ton * form, 1)
        hint = self.fragment_hint(valuation)
        liq, liq_note = self.liquidity_points(name, roots)
        # Веса: длина 15 + ликвидность 20 + семантика 35 + фонетика 20 + визуал 10 = 100.
        parts = {
            "length": self.length_points(name),
            "liquidity": liq,
            "semantics": sem.score,
            "phonetics": round(pho.score * 0.8, 1),
            "visuals": round(vis.score * 2 / 3, 1),
            "predictability": pred.score,
        }
        score = int(round(max(0.0, min(100.0, sum(parts.values())))))

        head = "+".join(roots) if roots else "—"
        # Штраф за банальность показываем первым — это главное объяснение низкого балла.
        notes = pred.notes + ([liq_note] if liq_note else []) + sem.notes + pho.notes + vis.notes
        report = " · ".join([head] + notes[:4])
        value = valuation.value_ton if valuation else 0.0
        return UsernameAnalysis(name, score, value, parts, report, hint,
                                valuation.breakdown() if valuation else "")


# ---------------------------------------------------------------------------
# Функции модуля (как в ТЗ) — используют общий Analyzer без базы Fragment.
# ---------------------------------------------------------------------------
_default: Optional[Analyzer] = None


def _get() -> Analyzer:
    global _default
    if _default is None:
        _default = Analyzer()
    return _default


def breakdown_text(parts: dict[str, float]) -> str:
    """Короткая разбивка скора для отладки: L15 Lq12 S32 P18 V10 B-25."""
    labels = (("length", "L"), ("liquidity", "Lq"), ("semantics", "S"),
              ("phonetics", "P"), ("visuals", "V"), ("predictability", "B"))
    return " ".join(f"{short}{parts.get(key, 0):g}" for key, short in labels)


def analyze_semantics(username: str) -> PartResult:
    return _get().analyze_semantics(username)


def analyze_phonetics(username: str) -> PartResult:
    return Analyzer.analyze_phonetics(username)


def analyze_visuals(username: str) -> PartResult:
    return Analyzer.analyze_visuals(username)


def analyze_predictability(username: str) -> PartResult:
    return _get().analyze_predictability(username)


if __name__ == "__main__":
    for sample in ["defiice", "bugpure", "cryptolord", "metabot", "dogebox", "aetherlord",
                   "voidpunk", "robot", "xkrtzab", "burnrn", "l1ght", "tokenbank"]:
        s, p, v = analyze_semantics(sample), analyze_phonetics(sample), analyze_visuals(sample)
        pr = analyze_predictability(sample)
        print(f"{sample:12} sem={s.score:4.1f} {s.details.get('roots')} {s.notes} | "
              f"pho={p.score:4.1f} | vis={v.score:4.1f} {v.notes} | pred={pr.score:5.1f} {pr.notes}")
