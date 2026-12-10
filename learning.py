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
     но не меньше 10% на каждую (exploration).
  5. QualityFilter + prefilter_invalid: мусор, банальные шаблоны, заведомо
     недопустимые ники отсекаются ДО обращения к Telegram.
"""
from __future__ import annotations

import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Optional

from wordlists import RARE_CATEGORIES

# Статусы, после которых ник больше никогда не генерируется и не проверяется.
BLACKLIST_STATUSES = {
    "Taken", "Taken (User)", "Taken (Channel)", "Reserved", "Invalid", "Fragment", "Sold",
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


class StrategyAllocator:
    """Доли стратегий: пропорционально доле Available, но не меньше 10% каждой."""

    def __init__(self, base_mix: dict[str, float], min_share: float = MIN_STRATEGY_SHARE) -> None:
        self.base = {k: v for k, v in base_mix.items() if v > 0}
        self.min_share = min_share

    def mix(self, stats: Optional[RootStats]) -> dict[str, float]:
        kinds = list(self.base)
        if stats is None or not stats.strategies:
            raw = dict(self.base)
        else:
            raw = {k: self.base[k] * (stats.strategies.get(k, Rate()).smoothed(stats.prior) / stats.prior)
                   for k in kinds}
        total = sum(raw.values()) or 1.0
        floor = min(self.min_share, 1.0 / len(kinds))
        free = 1.0 - floor * len(kinds)
        return {k: round(floor + free * raw[k] / total, 4) for k in kinds}


# ---------------------------------------------------------------------------
# Фильтр качества и антибанальность
# ---------------------------------------------------------------------------
@dataclass
class QualityConfig:
    banal_prefixes: tuple[str, ...] = BANAL_PREFIXES
    banal_suffixes: tuple[str, ...] = BANAL_TEMPLATE_SUFFIXES
    max_root_repeats: int = 3          # один корень — не больше N раз в партии
    max_suffix_repeats: int = 3        # одно окончание (последний корень) — не больше N раз
    max_length_share: float = 0.40     # не больше 40% ников одной длины


class QualityFilter:
    """
    Пропускает только осмысленные ники:
      * ник = 1 реальное слово или ровно 2 слова из словарей (полное покрытие);
      * в паре хотя бы одно «понятное» слово (не два редких корня: lexymir);
      * банальные шаблоны (my/go/web/top/the/best/get + X, X + bot/hub/box/pro/max/dao)
        запрещены, если у шаблона нет подтвержденных продаж на Fragment.
    Ограничения на партию (повтор корня/суффикса, доля одной длины) — select().
    """

    def __init__(self, segment: Callable[[str], tuple[list[str], float]],
                 category: Callable[[str], str],
                 sold_names: Iterable[str] = (),
                 config: Optional[QualityConfig] = None) -> None:
        self.segment = segment
        self.category = category
        self.cfg = config or QualityConfig()
        self.allowed_templates = self._templates_with_sales(sold_names)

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
            if any(len(r) < 3 and r not in self.cfg.banal_prefixes for r in roots):
                return "корень из 1-2 букв"
            if roots[0] in self.cfg.banal_prefixes and f"pre:{roots[0]}" not in self.allowed_templates:
                return f"банальный шаблон {roots[0]}+X"
            if roots[-1] in self.cfg.banal_suffixes and f"suf:{roots[-1]}" not in self.allowed_templates:
                return f"банальный шаблон X+{roots[-1]}"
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


def is_rare_category(category: str) -> bool:
    return category in RARE_CATEGORIES
