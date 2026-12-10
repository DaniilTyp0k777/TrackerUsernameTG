"""
generator.py — генерация ликвидных юзернеймов для Telegram.

Стратегии:
  * evolved     — эволюция: лучшие ники прошлых запусков (таблица gene_pool в SQLite)
                  разбиваются на корни, скрещиваются (crypto|lord x web|pay -> cryptopay)
                  и мутируют (замена корня словом той же темы, аффикс, перестановка);
  * rare        — редкие словари (dictionaries/mythology, latin, scifi, adjectives):
                  aether+lord, void+punk, astral+forge — такие сквоттеры не перебирают;
  * market      — «как то, что уже продалось» на Fragment: корень дорогой продажи
                  (@crypto за 153k) + ликвидный суффикс/префикс -> cryptolord,
                  cryptowave, cryptofund, mycrypto;
  * themed      — склейка реальных слов IT / крипта / финансы: webpay, tokenbank;
  * word        — реальное слово целиком (wallet, invoice) — дороже всего;
  * portmanteau — склейка двух слов: dark + pilot -> darkpilot,
                  корень + слово: crypto -> crypt + lord -> cryptlord,
                  склейка с наложением: neon + onyx -> neonyx;
  * affix       — популярные приставки/суффиксы: wolf_dev, the_real_zen, x_neo;
  * leet        — лит-спик, только для длинных слов (7+ букв): blockchain -> bl0ckchain.

Бессмысленные слоги (vyna, zexor) и лит-спик коротких слов убраны:
на Fragment такие ники не продаются.

Против предсказуемости (metabot, dogebox — их давно заняли сквоттеры):
  * банальные суффиксы (bot, box, ai, pay, dev) выбираются в 7 раз реже;
  * заезженный корень (встречается в корпусе > 10 раз или уже > 10 раз в этой
    пачке) выбирается вдвое реже. Сам штраф к скору считает analyzer.py.

Ограничения Telegram, которые учитывает генератор:
  * только a-z, 0-9 и "_", первый символ — обязательно буква
    (поэтому "elite -> 3lit3" недопустимо, генератор сделает "el1t3");
  * обычный юзернейм — от 5 символов; 4-символьные существуют только как
    коллекционные на Fragment, поэтому MIN_LENGTH = 5 жестко;
  * нельзя "__" подряд и "_" в конце.
"""
from __future__ import annotations

import math
import random
import re
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from wordlists import (BANAL_ROOT_LIMIT, BANAL_SUFFIXES, HEAD_WORDS, PREMIUM_CATEGORIES,
                       RARE_CATEGORIES, TAIL_WORDS, flatten, load_dictionary, words_by_category)

# ---------------------------------------------------------------------------
# Константы
# ---------------------------------------------------------------------------
VOWELS = "aeiouy"

# Аффиксы. Первые — из ТЗ, остальные — популярные дополнения.
PREFIXES = ["the_real_", "x_", "its_", "im_", "real_", "mr_"]
SUFFIXES = ["_dev", "_gg", "_hq", "_io", "_x", "_pro", "_ton", "_eth", "hq", "io", "gg", "x"]

# Ликвидные суффиксы/префиксы для market-стратегии: так устроены дорогие
# составные ники на Fragment (cryptofund, cryptodev, livechart, mywallet, easypay).
MARKET_SUFFIXES = [
    "lord", "wave", "fund", "bank", "pay", "hub", "lab", "labs", "dao", "club",
    "pro", "king", "zone", "max", "app", "bot", "ai", "team", "capital", "market",
    "swap", "world", "city", "base", "land", "news", "chat", "shop", "store",
    "trade", "cash", "coin", "wallet", "house", "life", "verse", "guru", "star",
    "boss", "deal", "deals", "link", "card", "box", "dev", "code", "studio",
]
MARKET_PREFIXES = ["my", "the", "get", "go", "pro", "top", "best", "real", "meta",
                   "super", "mega", "smart", "easy", "fast", "open", "web", "ton"]
# Банальные суффиксы (bot, box, ai, pay, dev) берем в 7 раз реже остальных:
# X + bot сквоттеры уже перебрали, а analyzer все равно снимет за них 25 баллов.
BANAL_SUFFIX_WEIGHT = 0.15
# Корень, заезженный в корпусе или уже использованный > 10 раз в этой пачке,
# выбирается вдвое реже — генератор сам уходит к более редким сочетаниям.
BANAL_ROOT_WEIGHT = 0.5

# Суффиксы для редких ников: aether+lord, void+punk, astral+forge.
RARE_SUFFIXES = ["lord", "punk", "forge", "core", "born", "rune", "wing", "fall", "gate",
                 "craft", "shade", "flux", "verse", "wave", "rift", "lore", "mark", "smith"]

# Лит-спик: только «читаемые» замены. g->9, b->8 и т.п. не используем — их хуже читают.
LEET = {"a": "4", "e": "3", "i": "1", "o": "0", "s": "5", "t": "7"}
# Лит-спик снижает цену, поэтому применяется только к длинным словам.
LEET_MIN_WORD = 7

# Валидный юзернейм Telegram: буква в начале, затем a-z/0-9/_, без "_" в конце.
VALID_RE = re.compile(r"^[a-z][a-z0-9_]*[a-z0-9]$")
# Статус стартовых особей генофонда: реальные продажи Fragment (payme, neobank).
SEED_STATUS = "Seed"
SEED_SCORE = 70
# Пока в генофонде меньше стольких особей, его дополняют сиды с Fragment.
SEED_POOL_MIN = 20

# Жесткий минимум: ники короче 5 символов не генерируются (обычный Telegram
# их не принимает, а 4-символьные бывают только коллекционными на Fragment).
MIN_LENGTH = 5
MAX_LEN = 32


@dataclass(frozen=True)
class Candidate:
    """Сгенерированный ник и стратегия, которой он получен."""

    username: str
    kind: str  # evolved | rare | market | themed | word | portmanteau | affix | leet


def is_valid_username(name: str) -> bool:
    """Проверка синтаксиса по правилам Telegram (без запросов в сеть)."""
    return (
        MIN_LENGTH <= len(name) <= MAX_LEN
        and VALID_RE.match(name) is not None
        and "__" not in name
    )


# ---------------------------------------------------------------------------
# Генофонд: накопленные хорошие ники (SQLite, таблица gene_pool)
# ---------------------------------------------------------------------------
class GenePool:
    """
    Хранит проверенные хорошие ники прошлых запусков: только свободные (Available),
    прошедшие пороги скора и стоимости (их задает main.py). Эволюционный генератор
    скрещивает именно их — от запуска к запуску пул становится «умнее».
    Свободные ники получают бонус к фитнесу.
    """

    def __init__(self, db_path: str | Path = "data/cache.sqlite3") -> None:
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(db_path))
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS gene_pool (
                username   TEXT PRIMARY KEY,
                score      INTEGER NOT NULL,      -- балл analyzer.py, 0-100
                value_ton  REAL NOT NULL,         -- оценка стоимости
                status     TEXT,                  -- Available / Taken / ... или NULL (dry-run)
                source     TEXT,                  -- fragment | generated
                generation INTEGER NOT NULL,      -- номер запуска, в котором ник попал в пул
                added_at   TEXT NOT NULL
            )
            """
        )
        self.conn.commit()

    @staticmethod
    def fitness(score: float, value_ton: float, status: Optional[str]) -> float:
        """
        Пригодность особи: балл + логарифм цены + бонус за свободный ник.
        Сиды с Fragment: цена — реальная сделка, но сам ник занят, поэтому
        логарифм цены берется с половинным весом.
        """
        if status == SEED_STATUS:
            return score + 5 * math.log10(max(value_ton, 0) + 1)
        bonus = 15 if status == "Available" else 0
        return score + 10 * math.log10(max(value_ton, 0) + 1) + bonus

    def count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM gene_pool").fetchone()[0]

    def next_generation(self) -> int:
        row = self.conn.execute("SELECT MAX(generation) FROM gene_pool").fetchone()
        return (row[0] or 0) + 1

    @staticmethod
    def qualifies(score: float, status: Optional[str]) -> bool:
        """
        В генофонд попадают ТОЛЬКО свободные ники (Available) — их корни реально
        работают. Пороги скора и стоимости main.py проверяет до вызова add_many.
        Занятые (в т.ч. каналами), непроверенные (dry-run) и прочие — нет.
        Исключение — сиды (status Seed): реальные продажи Fragment для старта эволюции.
        """
        return status in ("Available", SEED_STATUS)

    def seed_count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM gene_pool WHERE status = ?",
                                 (SEED_STATUS,)).fetchone()[0]

    def add_seeds(self, seeds: list[tuple[str, float]]) -> int:
        """
        Сиды (ник, цена продажи) — если своих особей меньше SEED_POOL_MIN. Когда
        своих свободных находок становится достаточно, сиды удаляются.
        """
        own = self.count() - self.seed_count()
        if own >= SEED_POOL_MIN:
            self.conn.execute("DELETE FROM gene_pool WHERE status = ?", (SEED_STATUS,))
            self.conn.commit()
            return 0
        now = datetime.now().isoformat(timespec="seconds")
        added = 0
        for name, price in seeds:
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO gene_pool (username, score, value_ton, status, source, "
                "generation, added_at) VALUES (?, ?, ?, ?, 'fragment', 0, ?)",
                (name, SEED_SCORE, float(price), SEED_STATUS, now),
            )
            added += cur.rowcount
        self.conn.commit()
        return added

    def prune(self) -> int:
        """Убирает из пула записи, которые не проходят qualifies() (например, из старых версий)."""
        rows = self.conn.execute("SELECT username, score, status FROM gene_pool").fetchall()
        bad = [(u,) for u, s, st in rows if not self.qualifies(s, st)]
        self.conn.executemany("DELETE FROM gene_pool WHERE username = ?", bad)
        self.conn.commit()
        return len(bad)

    def add_many(self, rows: list[tuple[str, int, float, Optional[str]]], source: str = "generated") -> int:
        """
        rows: (username, score, value_ton, status). Сохраняет только подходящие
        (qualifies); ник, который перестал подходить (например, его заняли), удаляется.
        Возвращает число сохраненных.
        """
        gen = self.next_generation()
        now = datetime.now().isoformat(timespec="seconds")
        saved = 0
        for name, score, value, status in rows:
            if not self.qualifies(score, status):
                if status is not None:
                    self.conn.execute("DELETE FROM gene_pool WHERE username = ?", (name,))
                continue
            saved += 1
            self.conn.execute(
                """
                INSERT INTO gene_pool (username, score, value_ton, status, source, generation, added_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(username) DO UPDATE SET
                    score = MAX(score, excluded.score),
                    value_ton = MAX(value_ton, excluded.value_ton),
                    status = excluded.status
                """,
                (name, int(score), float(value), status, source, gen, now),
            )
        self.conn.commit()
        return saved

    def top(self, n: int = 60) -> list[tuple[str, float]]:
        """[(ник, фитнес)] — лучшие особи для скрещивания."""
        rows = self.conn.execute("SELECT username, score, value_ton, status FROM gene_pool").fetchall()
        ranked = sorted(((u, self.fitness(s, v, st)) for u, s, v, st in rows),
                        key=lambda x: x[1], reverse=True)
        return ranked[:n]

    def close(self) -> None:
        self.conn.close()


class UsernameGenerator:
    """Генератор ников: рыночные корни Fragment, реальные слова, склейки, аффиксы."""

    # Доля каждой стратегии в итоговой пачке (нормализуется автоматически).
    # Классический режим (как раньше, но без бессмысленных слогов):
    DEFAULT_MIX = {"portmanteau": 0.40, "themed": 0.25, "affix": 0.20, "leet": 0.15}
    # Smart Generate — только ликвидные стратегии:
    SMART_MIX = {"market": 0.55, "themed": 0.25, "word": 0.10, "portmanteau": 0.10}
    # Интерактивный режим: эволюция генофонда + редкие словари + немного рыночных стратегий.
    EVOLVED_MIX = {"evolved": 0.45, "rare": 0.15, "market": 0.15, "themed": 0.15, "word": 0.10}
    # Базовые доли для обучающегося режима; learning.StrategyAllocator сдвигает их
    # к стратегиям с высокой долей свободных (evolved >= 40%, остальные >= 10%, rare <= 15%).
    LEARNING_MIX = {"evolved": 0.45, "themed": 0.15, "market": 0.15, "rare": 0.12, "word": 0.13}

    # Вероятность мутации потомка при скрещивании.
    MUTATION_RATE = 0.35

    def __init__(
        self,
        dictionary_dir: str | Path = "dictionaries",
        seed: int | None = None,
        min_length: int = MIN_LENGTH,
        max_length: int = 14,
        patterns: list[tuple[str, float]] | None = None,
    ) -> None:
        """
        patterns — [(корень, вес)] из FragmentDB.get_top_patterns().root_weights():
        корни дорогих продаж, на основе которых строятся market-ники.
        """
        self.rng = random.Random(seed)
        self.dictionary = load_dictionary(dictionary_dir)
        self.words = sorted(flatten(self.dictionary))
        self.min_length = max(MIN_LENGTH, min_length)   # короче 5 — никогда
        self.max_length = min(MAX_LEN, max_length)
        self._pools: dict[object, list[str]] = {}   # кэш выборок слов по длине

        # Тематические слова (IT / крипта / финансы) и реальные существительные.
        self.premium = sorted(w for w in words_by_category(self.dictionary, PREMIUM_CATEGORIES)
                              if len(w) >= 3)
        self.real_words = sorted(set(self.premium) | set(self.dictionary.get("nouns", [])))
        # Редкие словари (мифология, латынь, Sci-Fi, прилагательные) из dictionaries/*.txt.
        self.rare_words = sorted(w for w in words_by_category(self.dictionary, RARE_CATEGORIES)
                                 if len(w) >= 3)
        # Только «чисто редкие» слова (не встречаются в обычных категориях).
        common = words_by_category(self.dictionary, ("english", "nouns", "it", "crypto",
                                                     "finance", "games", "slang"))
        self._rare_set = set(self.rare_words) - common
        # Учет банальности: внешняя проверка (analyzer.is_banal_root) + счетчик этой пачки.
        self.is_banal_root: Callable[[str], bool] = lambda _root: False
        # Обратная связь обучающегося цикла (set_feedback); по умолчанию нейтральная.
        self.root_feedback: Callable[[str], float] = lambda _root: 1.0
        self.suffix_feedback: Callable[[str], float] = lambda _suffix: 1.0
        self.banned_prefixes: set[str] = set()
        self.banned_suffixes: set[str] = set()
        self._root_uses: Counter[str] = Counter()
        # Ники, которые нельзя выдавать: черный список (проданные/аукционные на Fragment,
        # занятые, Invalid). Заполняет main.py до генерации.
        self.exclude: set[str] = set()
        # Целевое распределение длин {5: 0.15, 6: 0.30, ...}: генератор не выдает
        # заметно больше ников одной длины, чем нужно (см. generate).
        self.length_target: dict[int, float] = {}
        self._want: Optional[int] = None     # целевая длина текущей попытки (generate)
        self.heads = sorted(w for w in HEAD_WORDS if len(w) >= 2)
        self.tails = sorted(w for w in TAIL_WORDS if len(w) >= 2)
        self.patterns: list[tuple[str, float]] = []
        self.set_patterns(patterns or [])
        # Генофонд для эволюции: [(ник, фитнес)] и функция разбиения ника на корни.
        self.gene_pool: list[tuple[str, float]] = []
        self.segmenter: Callable[[str], list[str]] = self._simple_segment
        self._root_category: dict[str, str] = {}
        for cat, words in self.dictionary.items():
            for w in words:
                self._root_category.setdefault(w, cat)

        # Индекс «первые k букв -> слова» для склеек с наложением (neon + onyx).
        self._prefix_index: dict[str, list[str]] = defaultdict(list)
        for word in self.words:
            for k in (2, 3):
                if len(word) > k:
                    self._prefix_index[word[:k]].append(word)

    # ------------------------------------------------------------------
    # Вспомогательные функции
    # ------------------------------------------------------------------
    @staticmethod
    def root(word: str) -> str:
        """Корень слова: у длинных слов отрезаем конечную гласную (crypto -> crypt)."""
        if len(word) >= 5 and word[-1] in VOWELS:
            return word[:-1]
        return word

    def _pick(self, min_len: int = 2, max_len: int = 12) -> str:
        """Случайное слово из словаря с ограничением длины."""
        key = (min_len, max_len)
        if key not in self._pools:
            self._pools[key] = [w for w in self.words if min_len <= len(w) <= max_len] or self.words
        return self.rng.choice(self._pools[key])

    def _fits(self, name: str) -> bool:
        return self.min_length <= len(name) <= self.max_length and is_valid_username(name)

    def set_patterns(self, patterns: list[tuple[str, float]]) -> None:
        """
        Принимает корни дорогих продаж. Берем только реальные слова из словаря
        (иначе «danbao» за 1.58M породит мусор вроде danbaolord).
        """
        known = set(self.words)
        self.patterns = [(r, max(float(w), 0.1)) for r, w in patterns if r in known and r.isalpha()]
        if not self.patterns:
            # Базы Fragment нет — опираемся на тематический словарь с равными весами.
            self.patterns = [(w, 1.0) for w in self.premium if 3 <= len(w) <= 7]

    # ------------------------------------------------------------------
    # 0. Эволюция: скрещивание и мутация лучших ников из gene_pool
    # ------------------------------------------------------------------
    def set_gene_pool(self, parents: list[tuple[str, float]],
                      segmenter: Callable[[str], list[str]] | None = None) -> None:
        """
        parents — [(ник, фитнес)] из GenePool.top(); segmenter — функция ник -> корни
        (например, analyzer.Analyzer.segment). Пустой пул -> эволюция стартует
        с корней дорогих продаж Fragment (self.patterns).
        """
        self.gene_pool = [(p, max(f, 0.1)) for p, f in parents if p]
        if segmenter is not None:
            self.segmenter = segmenter

    def _simple_segment(self, name: str) -> list[str]:
        """Запасное разбиение: самое длинное словарное слово в начале + остаток."""
        letters = re.sub(r"[^a-z]", "", name)
        known = set(self.words)
        for k in range(len(letters), 2, -1):
            head, tail = letters[:k], letters[k:]
            if head in known:
                return [head] + ([tail] if tail in known else [])
        return []

    def _parent_roots(self) -> list[tuple[str, float]]:
        """Корни родителей с весом родителя: cryptolord (фитнес 80) -> crypto, lord."""
        heads, tails = self._parent_parts()
        roots = dict(heads)
        for r, w in tails:
            roots[r] = max(roots.get(r, 0), w)
        return list(roots.items())

    def _parent_parts(self) -> tuple[list[tuple[str, float]], list[tuple[str, float]]]:
        """
        «Головы» и «хвосты» родителей с весом родителя: pay+box -> голова pay, хвост box.
        Позиции сохраняются при скрещивании: pay+box x neo+bank -> paybank, neobox
        (а не boxpay). Пустой генофонд -> корни дорогих продаж Fragment как головы и
        типичные окончания как хвосты. Редкие словари сюда больше не подмешиваются:
        именно они давали коллапс мод (styx, deus, ymir).
        """
        heads: dict[str, float] = {}
        tails: dict[str, float] = {}
        for name, fit in self.gene_pool:
            parts = [r for r in self.segmenter(name) if len(r) >= 2]
            if len(parts) >= 2:
                heads[parts[0]] = max(heads.get(parts[0], 0), fit)
                tails[parts[-1]] = max(tails.get(parts[-1], 0), fit)
            elif len(parts) == 1 and len(parts[0]) >= 3:
                heads[parts[0]] = max(heads.get(parts[0], 0), fit)
        if not heads:
            heads = {r: w for r, w in self.patterns}
        if not tails:
            avg = sum(heads.values()) / max(len(heads), 1)
            tails = {t: avg for t in self.tails if t in MARKET_SUFFIXES or t in ("up", "me")}
        return list(heads.items()), list(tails.items())

    # --- банальность ---------------------------------------------------
    def set_banality(self, is_banal_root: Callable[[str], bool]) -> None:
        """Проверка «корень заезжен» (например, analyzer.Analyzer.is_banal_root)."""
        self.is_banal_root = is_banal_root

    def set_feedback(self, root_weight: Callable[[str], float] | None = None,
                     suffix_weight: Callable[[str], float] | None = None,
                     banned_prefixes: tuple[str, ...] = (),
                     banned_suffixes: tuple[str, ...] = ()) -> None:
        """
        Обратная связь от обучающегося цикла (learning.RootStats):
          * root_weight(root)  — множитель веса корня (часто занят -> <1, дает свободные -> >1);
          * suffix_weight(suf) — то же для окончаний;
          * banned_*           — банальные шаблоны, которые фильтр все равно отсечет,
                                 поэтому генератор их не собирает и не тратит попытки.
        """
        if root_weight is not None:
            self.root_feedback = root_weight
        if suffix_weight is not None:
            self.suffix_feedback = suffix_weight
        self.banned_prefixes = set(banned_prefixes)
        self.banned_suffixes = set(banned_suffixes)

    def _root_weight(self, root: str, weight: float) -> float:
        """
        Вес корня: обратная связь из истории проверок x штраф за заезженность
        (в корпусе или уже > 10 раз в этой пачке — вдвое реже) x разнообразие:
        каждые 5 использований в пачке снижают вес еще на одну «долю» — в партию
        корень все равно попадет не больше 2 раз, нужны другие корни.
        """
        weight *= self.root_feedback(root) / (1 + self._root_uses[root] / 5)
        if self.is_banal_root(root) or self._root_uses[root] > BANAL_ROOT_LIMIT:
            return weight * BANAL_ROOT_WEIGHT
        return weight

    def _choose_root(self, pool: list[tuple[str, float]]) -> str:
        names, weights = zip(*((r, self._root_weight(r, w)) for r, w in pool))
        root = self.rng.choices(names, weights)[0]
        self._root_uses[root] += 1
        return root

    # --- подгонка под целевую длину ----------------------------------------
    def _head_pool(self, pool: list[tuple[str, float]]) -> list[tuple[str, float]]:
        """Головы, после которых остается место хотя бы на 2-буквенный хвост."""
        if not self._want:
            return pool
        if self._want <= 6 and self.rng.random() < 0.75:
            # Коротким никам нужна голова из 3 букв (3+3: sun+way), иначе остаются только
            # хвосты up/me, а их в партии не больше 3 каждого.
            # Своих коротких голов мало, а каждый корень в партии — не больше 2 раз,
            # поэтому добавляем все 3-буквенные определения (с половинным весом).
            short = dict((r, w) for r, w in pool if len(r) == 3)
            avg = sum(w for _, w in pool) / max(len(pool), 1)
            for h in self.heads:
                if len(h) == 3:
                    short.setdefault(h, avg / 2)
            return list(short.items())
        return [(r, w) for r, w in pool if 3 <= len(r) <= self._want - 2] or pool

    def _tail_for(self, head: str, options: list[str]) -> str:
        """Хвост, с которым ник получится целевой длины; '' — такого нет."""
        options = [t for t in options if t != head and not head.endswith(t)]
        if self._want:
            options = [t for t in options if len(t) == self._want - len(head)]
        return self._suffix(options) if options else ""

    def _head_for(self, tail: str, options: list[str]) -> str:
        """Голова (определение) под целевую длину для готового хвоста."""
        options = [h for h in options if h != tail and h not in self.banned_prefixes]
        if self._want:
            options = [h for h in options if len(h) == self._want - len(tail)]
        return self.rng.choice(options) if options else ""

    def _suffix(self, options: list[str] = MARKET_SUFFIXES) -> str:
        """Суффикс: банальные (bot, box, ai, pay, dev) реже, запрещенные — никогда."""
        options = [s for s in options if s not in self.banned_suffixes] or list(options)
        weights = [(BANAL_SUFFIX_WEIGHT if s in BANAL_SUFFIXES else 1.0) * self.suffix_feedback(s)
                   for s in options]
        return self.rng.choices(options, weights)[0]

    def _prefix(self) -> str:
        options = [p for p in MARKET_PREFIXES if p not in self.banned_prefixes] or MARKET_PREFIXES
        return self.rng.choice(options)

    def _mutate(self, roots: list[str]) -> list[str]:
        """
        Одна мутация с сохранением ролей: голову меняем на слово-определение той же
        темы (pay+box -> cash+box), хвост — на типичное окончание (pay+box -> pay+up).
        Перестановок больше нет: lord+crypto, box+pay не читаются.
        """
        roots = list(roots)
        if len(roots) == 1:
            return [roots[0], self._suffix(self.tails)]
        if self.rng.random() < 0.5:
            cat = self._root_category.get(roots[0])
            same = [w for w in self.heads if self._root_category.get(w) == cat] or self.heads
            roots[0] = self.rng.choice(same)
        else:
            roots[-1] = self._suffix(self.tails)
        return roots

    def evolved(self) -> str:
        """Один потомок: голова родителя A + хвост родителя B (+ мутация)."""
        heads, tails = self._parent_parts()
        a = self._choose_root(self._head_pool(heads))
        parent_tails = [t for t, _ in tails if not (a in self._rare_set and t in self._rare_set)]
        b = self._tail_for(a, parent_tails) if self.rng.random() > self.MUTATION_RATE else ""
        if not b:
            # Мутация хвоста: типичное окончание вместо хвоста родителя (pay+box -> pay+up).
            b = self._tail_for(a, self.tails)
        if not b:
            return ""
        if self.rng.random() < self.MUTATION_RATE / 2:
            # Мутация головы: другое определение той же длины и темы (pay+box -> cash+box).
            cat = self._root_category.get(a)
            same = [h for h in self.heads if self._root_category.get(h) == cat and len(h) == len(a)]
            a = self.rng.choice(same) if same else a
        return a + b

    def generate_evolved_names(self, count: int = 200) -> list[Candidate]:
        """Только эволюционные ники: скрещивание и мутация лучших корней генофонда."""
        return self.generate(count, {"evolved": 1.0})

    # ------------------------------------------------------------------
    # 1. Market — по образцу дорогих продаж Fragment
    # ------------------------------------------------------------------
    def _pattern_root(self) -> str:
        return self._choose_root(self.patterns)

    def market(self) -> str:
        """
        Корень дорогой продажи + ликвидный аффикс:
        @crypto (153k) -> cryptolord, cryptowave, cryptofund, mycrypto.
        """
        root = self._choose_root(self._head_pool(self.patterns))
        roll = self.rng.random()
        if roll < 0.75:
            return self._tail_for(root, MARKET_SUFFIXES + ["up", "me"]) and \
                root + self._tail_for(root, MARKET_SUFFIXES + ["up", "me"])
        if roll < 0.90:
            prefixes = [p for p in MARKET_PREFIXES if p not in self.banned_prefixes]
            head = self._head_for(root, prefixes)
            return head + root if head else ""
        # Два рыночных корня: bank + chat -> bankchat
        tail = self._tail_for(root, [r for r, _ in self.patterns])
        return root + tail if tail else ""

    # ------------------------------------------------------------------
    # 1b. Rare — мифология, латынь, Sci-Fi, редкие прилагательные
    # ------------------------------------------------------------------
    def rare(self) -> str:
        """
        Редкие сочетания, которые сквоттеры не перебирают: редкий корень +
        типичное окончание (aether+lord, void+punk) или определение + редкий корень
        (sun+ares, dark+wyrm). Две редкие части подряд не склеиваются.
        """
        if not self.rare_words:
            return ""
        pool = [(w, 1.0) for w in self.rare_words if len(w) >= 4]
        if self.rng.random() < 0.6:
            if self._want:
                pool = [(w, f) for w, f in pool if len(w) <= self._want - 2] or pool
            a = self._choose_root(pool)
            tail = self._tail_for(a, [t for t in RARE_SUFFIXES + self.tails if t not in self._rare_set])
            return a + tail if tail else ""
        if self._want:
            pool = [(w, f) for w, f in pool if len(w) <= self._want - 3] or pool
        b = self._choose_root(pool)
        head = self._head_for(b, [h for h in self.heads if h not in self._rare_set])
        return head + b if head else ""

    # ------------------------------------------------------------------
    # 2. Themed — склейка реальных тематических слов
    # ------------------------------------------------------------------
    def themed(self) -> str:
        """
        IT / крипта / финансы + слово в понятной роли: tokenbank, coinflow, smartcoin.
        Тематическое слово либо голова (+ типичное окончание), либо хвост (определение + он).
        """
        pool = [(w, 1.0) for w in self.premium]
        a = self.rng.choice(self._head_pool(pool))[0]
        if self.rng.random() < 0.6:
            b = self._tail_for(a, self.tails)
            return a + b if b else ""
        if self._want:
            fit = [w for w in self.premium if 3 <= len(w) <= self._want - 3]
            a = self.rng.choice(fit) if fit else a
        head = self._head_for(a, self.heads)
        return head + a if head else ""

    # ------------------------------------------------------------------
    # 3. Word — реальное слово целиком
    # ------------------------------------------------------------------
    def word(self) -> str:
        """Реальное слово (5-9 букв). Свободные такие редки, но стоят дороже всего."""
        if "word" not in self._pools:
            self._pools["word"] = [w for w in self.real_words if 5 <= len(w) <= 9]
        candidates = self._pools["word"]
        if self._want and self._want >= 7 and self.rng.random() < 0.6:
            # Длинные ники хорошо закрывают склейки, а коротких (5-6) склеек мало —
            # слова чаще берем короткие.
            self._want = self.rng.choice((5, 6))
        if self._want:
            candidates = [w for w in candidates if len(w) == self._want] or candidates
        return self.rng.choice(candidates) if candidates else ""

    # ------------------------------------------------------------------
    # 4. Портманто (склейки)
    # ------------------------------------------------------------------
    def portmanteau(self) -> str:
        """Склеивает два слова одним из трех способов."""
        a = self._pick(3, 7)
        strategy = self.rng.random()

        if strategy < 0.30:
            # Склейка с наложением: конец первого слова = начало второго.
            for k in (3, 2):
                tail = a[-k:]
                options = [w for w in self._prefix_index.get(tail, []) if w != a]
                if options:
                    b = self.rng.choice(options)
                    return a + b[k:]          # neon + onyx -> neonyx
            # Наложение не нашлось — падаем в обычную склейку.

        b = self._pick(3, 7)
        if a == b:
            b = self._pick(3, 7)
        if strategy < 0.65:
            return a + b                      # dark + pilot -> darkpilot
        return self.root(a) + b               # crypto + lord -> cryptlord

    # ------------------------------------------------------------------
    # 5. Аффиксы
    # ------------------------------------------------------------------
    def with_affix(self) -> str:
        """Слово (или короткая склейка) + приставка или суффикс."""
        base = self._pick(3, 7) if self.rng.random() < 0.7 else self.portmanteau()
        if self.rng.random() < 0.3:
            return self.rng.choice(PREFIXES) + base   # the_real_zen, x_neo
        return base + self.rng.choice(SUFFIXES)       # wolf_dev, neonhq

    # ------------------------------------------------------------------
    # 6. Лит-спик (только длинные слова)
    # ------------------------------------------------------------------
    def leetify(self, word: str, replace_all: bool | None = None) -> str | None:
        """
        Заменяет буквы на цифры, сохраняя читаемость.
        Первая буква никогда не заменяется (Telegram требует букву в начале).
        Возвращает None, если заменять нечего.
        """
        positions = [i for i, ch in enumerate(word) if i > 0 and ch in LEET]
        if not positions:
            return None
        if replace_all is None:
            replace_all = len(positions) <= 2 and self.rng.random() < 0.6
        if replace_all:
            chosen = positions                                   # hacker -> h4ck3r
        else:
            k = self.rng.randint(1, min(2, len(positions)))      # zero -> z3ro
            chosen = self.rng.sample(positions, k)
        chars = list(word)
        for i in chosen:
            chars[i] = LEET[chars[i]]
        return "".join(chars)

    def leet(self) -> str | None:
        """Лит-спик только для длинных слов: для 4-6 букв он превращает ник в мусор."""
        base = self._pick(LEET_MIN_WORD, 12) if self.rng.random() < 0.6 else self.portmanteau()
        if len(base) < LEET_MIN_WORD:
            return None
        return self.leetify(base)

    # ------------------------------------------------------------------
    # Основной метод
    # ------------------------------------------------------------------
    def generate(self, count: int = 1000, mix: dict[str, float] | None = None) -> list[Candidate]:
        """
        Генерирует `count` уникальных валидных ников.
        `mix` — доли стратегий, например UsernameGenerator.SMART_MIX
        или {"market": 0.7, "themed": 0.3}.
        """
        mix = mix or self.DEFAULT_MIX
        makers = {
            "market": self.market,
            "themed": self.themed,
            "word": self.word,
            "portmanteau": self.portmanteau,
            "affix": self.with_affix,
            "leet": self.leet,
            "evolved": self.evolved,
            "rare": self.rare,
        }
        kinds = [k for k in mix if k in makers and mix[k] > 0]
        if not kinds:
            raise ValueError(f"Неизвестные стратегии в mix: {list(mix)}")
        weights = [mix[k] for k in kinds]

        seen: set[str] = set()
        lengths: Counter[int] = Counter()
        result: list[Candidate] = []
        attempts, max_attempts = 0, count * 60
        while len(result) < count and attempts < max_attempts:
            attempts += 1
            kind = self.rng.choices(kinds, weights)[0]
            if self.length_target:
                # Целевая длина попытки: стратегии подбирают части под нее.
                lens, shares = zip(*self.length_target.items())
                self._want = self.rng.choices(lens, shares)[0]
            name = makers[kind]()
            if not name:
                continue
            name = name.lower()
            if name in seen or name in self.exclude or not self._fits(name):
                continue
            if self.length_target and not self._length_ok(len(name), lengths, count):
                continue
            seen.add(name)
            lengths[len(name)] += 1
            result.append(Candidate(name, kind))
        self._want = None
        return result

    def _length_ok(self, length: int, lengths: Counter, count: int) -> bool:
        """
        Не даем одной длине забить всю пачку: длины из целевого распределения —
        до 1.5 x своей доли, прочие — до 10% пачки. Отбор партии (select_batch)
        потом доводит распределение до цели.
        """
        share = self.length_target.get(length, 0.0)
        limit = 1.5 * share * count if share else 0.10 * count
        return lengths[length] < max(limit, 3)


if __name__ == "__main__":
    # Быстрая проверка: python generator.py
    gen = UsernameGenerator(seed=42, min_length=5, max_length=8)
    for cand in gen.generate(30, UsernameGenerator.SMART_MIX):
        print(f"{cand.kind:12} {cand.username}")
