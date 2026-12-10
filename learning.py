"""
learning.py — обучающийся цикл: история проверок, черный список, статистика
корней и шаблонов, адаптивное распределение стратегий, фильтр качества.

Как это работает (каждый запуск main.py):
  1. NameHistory (таблица name_history в SQLite) помнит каждый проверенный ник:
     стратегия, корни, статус, скор, оценка в TON, время.
  2. Черный список: Taken / Taken (User) / Taken (Channel) / Reserved / Invalid /
     Fragment / проданные и выставленные на Fragment ники никогда не генерируются и
     не проверяются повторно. Error — перепроверяется. Available — уже найден,
     повторно не тратим запрос.
  3. RootStats: для каждого корня и шаблона (префикс, суффикс, схема сборки)
     считается доля свободных. Корни, которые почти всегда заняты, получают
     меньший вес в генераторе, корни из свободных находок — больший.
  4. StrategyAllocator: больше ников из стратегий с высокой долей Available,
     но не меньше 10% на каждую (exploration); evolved — не меньше 40%, пока
     генофонд не пуст; ники с редкими корнями — не больше 15% партии; стратегия
     word урезается до минимума, если после 100+ проверок у нее < 3% свободных.
  5. QualityFilter + prefilter_invalid: мусор, банальные шаблоны, склейки без
     смысла и заведомо недопустимые ники отсекаются ДО обращения к Telegram.
  6. select_batch: партия на проверку с квотами стратегий, целевым распределением
     длин, лимитами повторов корня (2) и окончания (3).
"""
from __future__ import annotations

import math
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Optional

from wordlists import ACRONYMS, HEAD_WORDS, RARE_CATEGORIES, TAIL_WORDS

# Статусы, после которых ник больше никогда не генерируется и не проверяется.
BLACKLIST_STATUSES = {
    "Taken", "Taken (User)", "Taken (Channel)", "Taken (Local)", "Reserved", "Invalid",
    "Fragment", "Sold",
}
FOUND_STATUS = "Available"          # уже найден — повторно не проверяем
RETRY_STATUSES = {"Error"}          # перепроверяем

STRATEGIES = ("evolved", "rare", "market", "themed", "word")

# Банальные шаблоны: префикс + слово и слово + суффикс. Пропускаются, только если
# у шаблона есть подтвержденные продажи на Fragment (см. QualityFilter.allowed_templates).
BANAL_PREFIXES = ("my", "go", "web", "top", "the", "best", "get")
BANAL_TEMPLATE_SUFFIXES = ("bot", "hub", "box", "pro", "max", "dao")

# Категории «понятных» слов. Составной ник должен содержать хотя бы одно такое
# слово, иначе это случайная склейка редких корней (lex+ymir, nox+ymir, pax+opal).
COMMON_CATEGORIES = ("english", "nouns", "it", "crypto", "finance", "games", "slang")

# Telegram резервирует ники с этими словами; их проверка почти всегда дает Invalid.
RESERVED_SUBSTRINGS = ("telegram", "admin", "support", "fragment", "official")
# Окончание bot разрешено только ботам — обычный аккаунт такой ник не займет.
BOT_SUFFIX = "bot"

VALID_RE = re.compile(r"^[a-z][a-z0-9_]{3,30}[a-z0-9]$")

DEFAULT_PRIOR_RATE = 0.10    # априорная доля свободных, пока статистики мало
PRIOR_STRENGTH = 5.0         # «вес» априорной оценки в наблюдениях
WEIGHT_MIN, WEIGHT_MAX = 0.25, 4.0
MIN_STRATEGY_SHARE = 0.10
EVOLVED_MIN_SHARE = 0.40      # эволюция — основной источник, пока генофонд не пуст
RARE_MAX_SHARE = 0.15         # ники с корнями из редких словарей — не больше 15% партии
WEAK_MIN_CHECKS = 100         # после стольких проверок стратегию можно признать слабой...
WEAK_MIN_RATE = 0.03          # ...если у нее меньше 3% свободных
VOWELS = set("aeiouy")
# Двухбуквенные слова, которые читаются только как окончание: pay+me, check+up.
SHORT_TAILS = ("me", "up")
# Целевое распределение длин партии (доли), см. вопрос в main.py.
DEFAULT_LENGTH_TARGET = {5: 0.15, 6: 0.30, 7: 0.30, 8: 0.25}


# ---------------------------------------------------------------------------
# Предфильтр заведомо недопустимых ников (до Telegram)
# ---------------------------------------------------------------------------
def prefilter_invalid(username: str) -> Optional[str]:
    """
    Причина, по которой Telegram вернет Invalid/Reserved, или None, если ник можно
    отправлять. Разбор Invalid из прошлых прогонов: синтаксис, окончание «bot»
    (только для ботов), служебные слова Telegram.
    """
    name = username.lower()
    if len(name) < 5:
        return "короче 5 символов"
    if not VALID_RE.match(name) or "__" in name:
        return "недопустимые символы"
    if name.endswith(BOT_SUFFIX):
        return "окончание bot доступно только ботам"
    for word in RESERVED_SUBSTRINGS:
        if word in name:
            return f"служебное слово «{word}»"
    return None


# ---------------------------------------------------------------------------
# История и черный список
# ---------------------------------------------------------------------------
@dataclass
class HistoryRecord:
    username: str
    kind: str
    roots: list[str]
    status: str
    score: int = 0
    value_ton: float = 0.0
    detail: str = ""


class NameHistory:
    """Таблица name_history: результат каждой проверки (и ники Fragment)."""

    def __init__(self, db_path: str | Path = "data/cache.sqlite3") -> None:
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(db_path))
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS name_history (
                username   TEXT PRIMARY KEY,
                kind       TEXT,          -- стратегия генератора или 'fragment'
                roots      TEXT,          -- корни через '+'
                status     TEXT NOT NULL, -- Available / Taken (User) / Invalid / Sold ...
                score      INTEGER,
                value_ton  REAL,
                detail     TEXT,
                checked_at TEXT NOT NULL
            )
            """
        )
        self.conn.commit()

    # --- запись ------------------------------------------------------
    def record(self, rec: HistoryRecord) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO name_history "
            "(username, kind, roots, status, score, value_ton, detail, checked_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (rec.username.lower(), rec.kind, "+".join(rec.roots), rec.status, int(rec.score),
             float(rec.value_ton), rec.detail, datetime.now().isoformat(timespec="seconds")),
        )
        self.conn.commit()

    def sync_fragment(self, names: Iterable[str]) -> int:
        """Ники из fragment_sales (продано / аукцион) — в черный список. Возвращает новых."""
        known = self.statuses()
        new = [(n.lower(),) for n in names if n.lower() not in known]
        now = datetime.now().isoformat(timespec="seconds")
        self.conn.executemany(
            "INSERT OR IGNORE INTO name_history (username, kind, roots, status, score, value_ton, "
            f"detail, checked_at) VALUES (?, 'fragment', '', 'Sold', 0, 0, 'Fragment', '{now}')",
            new,
        )
        self.conn.commit()
        return len(new)

    def reset(self) -> None:
        """Сброс обучения: удаляет историю проверок (ники Fragment подтянутся снова)."""
        self.conn.execute("DELETE FROM name_history")
        self.conn.commit()

    # --- чтение ------------------------------------------------------
    def statuses(self) -> dict[str, str]:
        return dict(self.conn.execute("SELECT username, status FROM name_history"))

    def skip_reason(self, username: str, statuses: Optional[dict[str, str]] = None) -> Optional[str]:
        """Почему ник не надо проверять: в черном списке или уже найден. None — проверять."""
        status = (statuses if statuses is not None else self.statuses()).get(username.lower())
        if status is None or status in RETRY_STATUSES:
            return None
        if status == FOUND_STATUS:
            return "уже найден ранее"
        return f"черный список ({status})"

    def checked(self) -> list[tuple[str, str, str]]:
        """(kind, roots, status) всех ников, реально проверенных в Telegram."""
        return list(self.conn.execute(
            "SELECT kind, roots, status FROM name_history WHERE kind != 'fragment'"))

    def training_rows(self) -> list[tuple[str, str, str, str]]:
        """(username, kind, roots, status) реальных проверок — для модели P(free)."""
        return list(self.conn.execute(
            "SELECT username, kind, roots, status FROM name_history WHERE kind != 'fragment'"))

    def close(self) -> None:
        self.conn.close()


# ---------------------------------------------------------------------------
# Статистика корней и шаблонов
# ---------------------------------------------------------------------------
def templates_of(roots: list[str]) -> list[str]:
    """Шаблоны ника: префикс, суффикс, схема сборки (pre:my, suf:bot, n2)."""
    if not roots:
        return []
    out = [f"n{len(roots)}"]
    if len(roots) >= 2:
        out += [f"pre:{roots[0]}", f"suf:{roots[-1]}"]
    return out


@dataclass
class Rate:
    available: int = 0
    total: int = 0

    def smoothed(self, prior: float) -> float:
        return (self.available + PRIOR_STRENGTH * prior) / (self.total + PRIOR_STRENGTH)


@dataclass
class RootStats:
    """Доля свободных по корням, шаблонам и стратегиям (из name_history)."""

    roots: dict[str, Rate] = field(default_factory=dict)
    templates: dict[str, Rate] = field(default_factory=dict)
    strategies: dict[str, Rate] = field(default_factory=dict)
    prior: float = DEFAULT_PRIOR_RATE

    @classmethod
    def from_history(cls, rows: Iterable[tuple[str, str, str]]) -> "RootStats":
        stats = cls()
        total = available = 0
        for kind, roots_str, status in rows:
            if status in RETRY_STATUSES:
                continue
            ok = status == FOUND_STATUS
            roots = [r for r in (roots_str or "").split("+") if r]
            total += 1
            available += ok
            stats._add(stats.strategies, kind or "?", ok)
            for r in set(roots):
                stats._add(stats.roots, r, ok)
            for t in templates_of(roots):
                stats._add(stats.templates, t, ok)
        if total >= 20:
            # Глобальная доля свободных (сглаженно), чтобы веса были относительными.
            stats.prior = max(0.01, (available + PRIOR_STRENGTH * DEFAULT_PRIOR_RATE)
                              / (total + PRIOR_STRENGTH))
        return stats

    @staticmethod
    def _add(table: dict[str, Rate], key: str, ok: bool) -> None:
        rate = table.setdefault(key, Rate())
        rate.total += 1
        rate.available += ok

    def _weight(self, table: dict[str, Rate], key: str) -> float:
        rate = table.get(key)
        if rate is None:
            return 1.0
        w = rate.smoothed(self.prior) / self.prior
        return max(WEIGHT_MIN, min(WEIGHT_MAX, w))

    def root_weight(self, root: str) -> float:
        """Множитель веса корня в генераторе: <1 — корень обычно занят, >1 — дает свободные."""
        return self._weight(self.roots, root)

    def template_weight(self, template: str) -> float:
        return self._weight(self.templates, template)

    def name_weight(self, roots: list[str]) -> float:
        """Итоговый множитель для ника: среднее геометрическое корней и шаблонов."""
        weights = [self.root_weight(r) for r in roots] + [self.template_weight(t) for t in templates_of(roots)]
        if not weights:
            return 1.0
        product = 1.0
        for w in weights:
            product *= w
        return product ** (1 / len(weights))


def weak_strategies(stats: Optional[RootStats], kinds: Iterable[str] = ("word",),
                    min_checks: int = WEAK_MIN_CHECKS, min_rate: float = WEAK_MIN_RATE) -> set[str]:
    """Стратегии, у которых после min_checks проверок меньше min_rate свободных."""
    if stats is None:
        return set()
    weak = set()
    for kind in kinds:
        rate = stats.strategies.get(kind)
        if rate and rate.total >= min_checks and rate.available / rate.total < min_rate:
            weak.add(kind)
    return weak


def constrained_shares(raw: dict[str, float], floors: dict[str, float],
                       caps: dict[str, float]) -> dict[str, float]:
    """
    Нормирует веса в доли с ограничениями floor <= доля <= cap (water-filling):
    закрепляет стратегии, вышедшие за границы, и делит остаток между остальными.
    """
    kinds = list(raw)
    fixed: dict[str, float] = {}
    for _ in range(len(kinds) * 2 + 1):
        free = [k for k in kinds if k not in fixed]
        if not free:
            break
        budget = 1.0 - sum(fixed.values())
        total = sum(raw[k] for k in free) or 1.0
        shares = {k: budget * raw[k] / total for k in free}
        low = {k for k in free if shares[k] < floors.get(k, 0.0) - 1e-12}
        high = {k for k in free if shares[k] > caps.get(k, 1.0) + 1e-12}
        if not low and not high:
            fixed.update(shares)
            break
        for k in low:
            fixed[k] = floors.get(k, 0.0)
        for k in high:
            fixed[k] = caps.get(k, 1.0)
    # Все стратегии уперлись в границы, а сумма != 1: остаток отдаем тем, у кого есть
    # запас до потолка (пропорционально весам), — простая нормировка сломала бы потолки.
    for _ in range(len(kinds)):
        rest = 1.0 - sum(fixed.get(k, 0.0) for k in kinds)
        room = {k: caps.get(k, 1.0) - fixed.get(k, 0.0) for k in kinds}
        open_ = [k for k in kinds if room[k] > 1e-12]
        if abs(rest) < 1e-9 or not open_ or rest < 0:
            break
        total = sum(raw[k] for k in open_) or float(len(open_))
        for k in open_:
            fixed[k] = fixed.get(k, 0.0) + min(room[k], rest * (raw[k] or 1.0) / total)
    total = sum(fixed.values()) or 1.0
    return {k: round(fixed.get(k, 0.0) / total, 4) for k in kinds}


class StrategyAllocator:
    """
    Доли стратегий: пропорционально доле Available с ограничениями
      * каждая стратегия — не меньше 10% (exploration);
      * evolved — не меньше 40%, если генофонд не пуст;
      * rare — не больше 15% (редкие словари давали коллапс мод);
      * слабые стратегии (weak_strategies) — ровно минимум 10%.
    """

    def __init__(self, base_mix: dict[str, float], min_share: float = MIN_STRATEGY_SHARE,
                 evolved_min: float = EVOLVED_MIN_SHARE, rare_max: float = RARE_MAX_SHARE) -> None:
        self.base = {k: v for k, v in base_mix.items() if v > 0}
        self.min_share = min_share
        self.evolved_min = evolved_min
        self.rare_max = rare_max

    def mix(self, stats: Optional[RootStats], pool_size: int = 0,
            weak: Iterable[str] = ()) -> dict[str, float]:
        kinds = list(self.base)
        if stats is None or not stats.strategies:
            raw = dict(self.base)
        else:
            raw = {k: self.base[k] * (stats.strategies.get(k, Rate()).smoothed(stats.prior) / stats.prior)
                   for k in kinds}
        floor = min(self.min_share, 1.0 / len(kinds))
        floors = {k: floor for k in kinds}
        caps = {k: 1.0 for k in kinds}
        if "evolved" in kinds and pool_size > 0:
            floors["evolved"] = max(floor, self.evolved_min)
        if "rare" in kinds:
            caps["rare"] = max(floor, self.rare_max)
        for k in weak:
            if k in kinds:
                caps[k] = floor
        return constrained_shares(raw, floors, caps)


# ---------------------------------------------------------------------------
# Фильтр качества и антибанальность
# ---------------------------------------------------------------------------
@dataclass
class QualityConfig:
    banal_prefixes: tuple[str, ...] = BANAL_PREFIXES
    banal_suffixes: tuple[str, ...] = BANAL_TEMPLATE_SUFFIXES
    max_root_repeats: int = 2          # один корень — не больше N раз в партии
    max_suffix_repeats: int = 3        # одно окончание (последний корень) — не больше N раз
    max_length_share: float = 0.40     # не больше 40% ников одной длины
    rare_max_share: float = RARE_MAX_SHARE   # ники с редкими корнями — не больше 15%


class QualityFilter:
    """
    Пропускает только осмысленные ники:
      * ник = 1 реальное слово или ровно 2 слова из словарей (полное покрытие);
      * в паре хотя бы одно «понятное» слово (не два редких корня: lexymir);
      * без аббревиатур и корней без гласных (apicars, llmdog);
      * пара сочетается по смыслу: «определение + слово» (neo+bank, sun+ares) или
        «слово + типичное окончание» (pay+box, check+up, man+city); редкий корень —
        только с такой парой (styx+red, seth+tea, bet+ymir отсекаются). Роли слов —
        wordlists.HEAD_WORDS / TAIL_WORDS + роли корней из продаж Fragment;
      * банальные шаблоны (my/go/web/top/the/best/get + X, X + bot/hub/box/pro/max/dao)
        запрещены, если у шаблона нет подтвержденных продаж на Fragment.
    Ограничения на партию (повтор корня/суффикса, доля одной длины) — select().
    """

    def __init__(self, segment: Callable[[str], tuple[list[str], float]],
                 category: Callable[[str], str],
                 sold_names: Iterable[str] = (),
                 config: Optional[QualityConfig] = None,
                 split2: Optional[Callable[[str], Optional[list[str]]]] = None) -> None:
        self.segment = segment
        self.category = category
        self.cfg = config or QualityConfig()
        self.split2 = split2
        sold = [re.sub(r"[^a-z]", "", n.lower()) for n in sold_names]
        self.sold_set = set(sold)
        self.allowed_templates = self._templates_with_sales(sold)
        self.heads, self.tails = set(HEAD_WORDS), set(TAIL_WORDS)
        self._learn_roles(sold)

    def _learn_roles(self, sold: list[str]) -> None:
        """Роли корней из продаж Fragment: man+city -> man (голова), city (хвост)."""
        for name in sold:
            roots, cov = self.segment(name) if name else ([], 0.0)
            if cov == 1.0 and len(roots) == 1 and self.split2:
                roots = self.split2(name) or roots
            if cov == 1.0 and len(roots) == 2 and not any(r in ACRONYMS for r in roots):
                self.heads.add(roots[0])
                self.tails.add(roots[1])

    def _templates_with_sales(self, sold_names: Iterable[str]) -> set[str]:
        """Банальные шаблоны, у которых есть реальные продажи (paybox -> suf:box)."""
        allowed: set[str] = set()
        for name in sold_names:
            letters = re.sub(r"[^a-z]", "", name.lower())
            # Проверяем по краям ника, а не по разбиению: paybox есть в словаре
            # целиком и разбился бы в одно слово, хотя это pay + box.
            for pre in self.cfg.banal_prefixes:
                if letters.startswith(pre) and self._is_word(letters[len(pre):]):
                    allowed.add(f"pre:{pre}")
            for suf in self.cfg.banal_suffixes:
                if letters.endswith(suf) and self._is_word(letters[:-len(suf)]):
                    allowed.add(f"suf:{suf}")
        return allowed

    def _is_word(self, text: str) -> bool:
        roots, cov = self.segment(text) if len(text) >= 2 else ([], 0.0)
        return cov == 1.0 and len(roots) == 1

    def reject_reason(self, username: str) -> Optional[str]:
        """Причина отказа или None, если ник осмысленный."""
        letters = re.sub(r"[^a-z]", "", username.lower())
        if letters != username.lower():
            return "цифры или _"
        roots, cov = self.segment(letters)
        if cov < 1.0 or not roots:
            return "не разбивается на слова"
        if len(roots) > 2:
            return "больше 2 слов"
        if len(roots) == 2:
            cats = [self.category(r) for r in roots]
            if not any(c in COMMON_CATEGORIES for c in cats):
                return "склейка редких корней"
            if any(c in RARE_CATEGORIES and len(r) <= 3 for r, c in zip(roots, cats)):
                # lex, nox, vox, pax: короткие латинские корни давали коллапс мод
                # (lexymir, noxdoge, paxopal) и почти не читаются как слово.
                return "короткий редкий корень"
            if any(r in ACRONYMS for r in roots):
                return "аббревиатура в склейке"
            if any(not VOWELS & set(r) for r in roots):
                return "корень без гласных"
            head, tail = roots
            if len(head) < 3 and head not in self.cfg.banal_prefixes:
                return "корень из 1-2 букв"
            if len(tail) < 3 and (tail not in SHORT_TAILS or head not in self.heads):
                return "корень из 1-2 букв"
            if head in self.cfg.banal_prefixes and f"pre:{head}" not in self.allowed_templates:
                return f"банальный шаблон {head}+X"
            if tail in self.cfg.banal_suffixes and f"suf:{tail}" not in self.allowed_templates:
                return f"банальный шаблон X+{tail}"
            # Банальный шаблон с продажами на Fragment (pay+box) играет роль головы/хвоста.
            head_ok = head in self.heads or f"pre:{head}" in self.allowed_templates
            tail_ok = tail in self.tails or f"suf:{tail}" in self.allowed_templates
            rare = [c in RARE_CATEGORIES for c in cats]
            if rare[0] and not tail_ok:
                return "редкий корень без пары"          # styx+red, seth+tea
            if rare[1] and not head_ok:
                return "редкий корень без пары"          # bet+ymir, sly+opus
            if self.category(tail) == "adjectives":
                return "прилагательное в конце"          # tech+rapt, plus+feral
            if not rare[0] and not rare[1] and letters not in self.sold_set \
                    and not (head_ok and tail_ok):
                return "слова не сочетаются"             # cars+bike, pizza+me, game+liar
        return None

    def roots(self, username: str) -> list[str]:
        return self.segment(re.sub(r"[^a-z]", "", username.lower()))[0]

    def select(self, ranked: list, top: int, roots_of: Callable[[object], list[str]],
               name_of: Callable[[object], str]) -> tuple[list, Counter]:
        """
        Берет лучшие из отсортированного списка с ограничениями на партию:
        повтор корня, повтор окончания, доля одной длины. Возвращает (выбранные, причины отказа).
        """
        chosen: list = []
        root_uses: Counter = Counter()
        suffix_uses: Counter = Counter()
        length_uses: Counter = Counter()
        skipped: Counter = Counter()
        max_per_length = max(1, int(top * self.cfg.max_length_share))
        for item in ranked:
            if len(chosen) >= top:
                break
            roots = roots_of(item)
            name = name_of(item)
            if any(root_uses[r] >= self.cfg.max_root_repeats for r in roots):
                skipped["повтор корня"] += 1
                continue
            if len(roots) >= 2 and suffix_uses[roots[-1]] >= self.cfg.max_suffix_repeats:
                skipped["повтор окончания"] += 1
                continue
            if length_uses[len(name)] >= max_per_length:
                skipped["перебор одной длины"] += 1
                continue
            chosen.append(item)
            root_uses.update(set(roots))
            if len(roots) >= 2:
                suffix_uses[roots[-1]] += 1
            length_uses[len(name)] += 1
        return chosen, skipped


    def has_rare_root(self, roots: list[str]) -> bool:
        return any(self.category(r) in RARE_CATEGORIES for r in roots)

    def select_batch(self, ranked: list, top: int, quotas: dict[str, float],
                     roots_of: Callable[[object], list[str]], name_of: Callable[[object], str],
                     kind_of: Callable[[object], str],
                     length_target: Optional[dict[int, float]] = None,
                     no_overflow: tuple[str, ...] = ("word", "rare")) -> tuple[list, Counter]:
        """
        Партия на проверку из отсортированного (лучшие первыми) списка:
          1. каждая стратегия получает свою квоту (quotas — доли, сумма 1);
          2. длины — по length_target (5:15%, 6:30%, ...), одна длина — не больше
             max_length_share; если какой-то длины не хватает, свободные места
             добираются последним проходом без целевых долей (но с потолком 40%);
          3. корень — не больше max_root_repeats раз, окончание — max_suffix_repeats,
             ники с редкими корнями — не больше rare_max_share партии;
          4. стратегии из no_overflow (word — одиночные слова почти всегда заняты,
             rare — редкие словари давали коллапс мод) не
             добирают свободные места сверх своей квоты.
        Возвращает (партия, причины отсева).
        """
        length_target = length_target or {}
        hard_len = max(1, int(top * self.cfg.max_length_share + 1e-9))
        len_quota = {n: min(hard_len, round(top * share)) for n, share in length_target.items()}
        kind_quota = _round_quotas(quotas, top)
        rare_cap = int(top * self.cfg.rare_max_share + 1e-9)
        # Минимумы стратегий (evolved 40%, прочие 10%), которые нельзя «съесть» добором
        # других стратегий. Если кандидатов стратегии не хватило, резерв отдается в конце.
        supply_kind = Counter(kind_of(item) for item in ranked)
        floor_n = {k: min(kind_quota.get(k, 0), supply_kind[k],
                          math.ceil(top * (EVOLVED_MIN_SHARE if k == "evolved" else MIN_STRATEGY_SHARE) - 1e-9))
                   for k in quotas}

        chosen: list = []
        taken: set[int] = set()
        root_uses: Counter = Counter()
        suffix_uses: Counter = Counter()
        length_uses: Counter = Counter()
        kind_uses: Counter = Counter()
        skipped: Counter = Counter()
        rare_used = 0

        def fits(item, strict_len: bool, strict_kind: bool, reserve: bool = True,
                 floor_only: bool = False) -> Optional[str]:
            roots, name, kind = roots_of(item), name_of(item), kind_of(item)
            if any(root_uses[r] >= self.cfg.max_root_repeats for r in roots):
                return "повтор корня"
            if len(roots) >= 2 and suffix_uses[roots[-1]] >= self.cfg.max_suffix_repeats:
                return "повтор окончания"
            cap = len_quota.get(len(name), 0) if (strict_len and length_target) else hard_len
            if length_uses[len(name)] >= cap:
                return "перебор одной длины"
            if floor_only and kind_uses[kind] >= floor_n.get(kind, 0):
                return "квота стратегии"
            if (strict_kind or kind in no_overflow) and kind_uses[kind] >= kind_quota.get(kind, 0):
                return "квота стратегии"
            if not strict_kind and reserve:
                # Добор сверх квоты не должен отнимать места у минимумов других стратегий.
                owed = sum(max(0, n - kind_uses[k]) for k, n in floor_n.items() if k != kind)
                if top - len(chosen) - 1 < owed:
                    return "квота стратегии"
            if self.has_rare_root(roots) and rare_used >= rare_cap:
                return "лимит редких корней"
            return None

        def run(indices: Iterable[int], strict_len: bool, strict_kind: bool, count: bool,
                reserve: bool = True, floor_only: bool = False) -> None:
            nonlocal rare_used
            for idx in indices:
                if len(chosen) >= top:
                    return
                if idx in taken:
                    continue
                item = ranked[idx]
                reason = fits(item, strict_len, strict_kind, reserve, floor_only)
                if reason:
                    if count:
                        skipped[reason] += 1
                    continue
                roots, name = roots_of(item), name_of(item)
                chosen.append(item)
                taken.add(idx)
                root_uses.update(set(roots))
                if len(roots) >= 2:
                    suffix_uses[roots[-1]] += 1
                length_uses[len(name)] += 1
                kind_uses[kind_of(item)] += 1
                rare_used += self.has_rare_root(roots)

        in_rank = range(len(ranked))
        if length_target:
            # Короткие ники (5-6 букв) делят немного коротких корней с длинными: если идти
            # строго по рейтингу, sun/ton/art уходят в sunwave/tonaqua, и на 6 букв корней
            # не остается. Поэтому длины заполняются по очереди, от самой дефицитной
            # (меньше всего кандидатов на место в квоте); внутри длины — по рейтингу:
            # сначала в пределах квот стратегий, потом добор без них.
            groups: dict[int, list[int]] = {n: [] for n in len_quota}
            for i in in_rank:
                groups.setdefault(len(name_of(ranked[i])), []).append(i)
            # Стратегии с самым малым запасом кандидатов на свой минимум выбирают первыми:
            # market и evolved часто делят одни корни (ton, coin, pay), и без этого
            # evolved забирал их все.
            kind_order = sorted(floor_n, key=lambda k: (supply_kind[k] / max(floor_n[k], 1), k))
            for n in sorted(len_quota, key=lambda n: (len(groups[n]) / max(len_quota[n], 1), n)):
                for k in kind_order:
                    run([i for i in groups[n] if kind_of(ranked[i]) == k], strict_len=True,
                        strict_kind=True, count=False, floor_only=True)
                run(groups[n], strict_len=True, strict_kind=True, count=False)
                run(groups[n], strict_len=True, strict_kind=False, count=False)
        else:
            run(in_rank, strict_len=False, strict_kind=True, count=False)
        # Последние проходы — по рейтингу, без целевых долей длин (только потолок 40%);
        # если evolved-кандидатов не хватило на 40%, их резерв отдается остальным.
        run(in_rank, strict_len=False, strict_kind=False, count=False)
        run(in_rank, strict_len=False, strict_kind=False, count=True, reserve=False)
        skipped.pop("квота стратегии", None)
        return chosen, skipped


def _round_quotas(shares: dict[str, float], total: int) -> dict[str, int]:
    """Доли -> целые квоты (метод наибольшего остатка), сумма = total."""
    raw = {k: v * total for k, v in shares.items()}
    out = {k: int(v + 1e-9) for k, v in raw.items()}
    rest = total - sum(out.values())
    for k in sorted(raw, key=lambda k: raw[k] - out[k], reverse=True)[:max(rest, 0)]:
        out[k] += 1
    return out


def fragment_seeds(sold_names: Iterable[str], parts_of: Callable[[str], list[str]],
                   is_rare: Callable[[str], bool] = lambda _r: False,
                   min_len: int = 5, max_len: int = 8) -> list[str]:
    """
    Стартовый генофонд из реальных продаж Fragment: составные ники брендового типа
    длиной 5-8 букв (payme, paybox, checkup, neobank, mancity). Нужны, пока свой
    генофонд пуст или мал, — иначе эволюции не из чего скрещивать.
    """
    seeds = []
    for name in sold_names:
        letters = name.lower()
        if not (letters.isalpha() and min_len <= len(letters) <= max_len):
            continue
        parts = parts_of(letters)
        if len(parts) != 2 or any(p in ACRONYMS or not VOWELS & set(p) for p in parts):
            continue
        head, tail = parts
        if len(head) < 3 or (len(tail) < 3 and tail not in SHORT_TAILS):
            continue
        if is_rare(head) or is_rare(tail):
            continue
        seeds.append(letters)
    return sorted(set(seeds))


def is_rare_category(category: str) -> bool:
    return category in RARE_CATEGORIES
