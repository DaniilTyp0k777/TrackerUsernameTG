"""
generator.py — генерация «красивых» юзернеймов для Telegram.

Стратегии:
  * portmanteau — склейка двух слов: dark + pilot -> darkpilot,
                  корень + слово: crypto -> crypt + lord -> cryptlord,
                  склейка с наложением: neon + onyx -> neonyx;
  * affix       — популярные приставки/суффиксы: wolf_dev, the_real_zen, x_neo;
  * leet        — лит-спик с сохранением читаемости: hacker -> h4ck3r;
  * short       — произносимые слоги: vyn, kro, zex -> vyna, krox, zexor.

Ограничения Telegram, которые учитывает генератор:
  * только a-z, 0-9 и "_", первый символ — обязательно буква
    (поэтому "elite -> 3lit3" недопустимо, генератор сделает "el1t3");
  * обычный юзернейм — от 5 символов; 4-символьные существуют только как
    коллекционные на Fragment; 3-символьных юзернеймов в Telegram нет вообще,
    поэтому 3-буквенные слоги используются как основа для 4-5-буквенных ников;
  * нельзя "__" подряд и "_" в конце.
"""
from __future__ import annotations

import random
import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from wordlists import flatten, load_dictionary

# ---------------------------------------------------------------------------
# Константы алфавита
# ---------------------------------------------------------------------------
VOWELS = "aeiouy"                       # "y" считаем гласной: vyn, kyra
ONSET = "bdfghjklmnprstvzx"             # согласные в начале слога (без q, c, w)
CODA = "bdfgklmnprstvxz"                # согласные в конце слога (без h, j)
CLUSTERS = [                            # благозвучные начала: kro, dra, sky...
    "br", "bl", "cr", "dr", "fr", "fl", "gr", "gl", "kr", "kl",
    "pr", "pl", "sk", "sl", "sn", "st", "tr", "vr",
]

# Шаблоны слогов: C — согласная, K — кластер, V — гласная, E — конечная согласная.
SHORT_PATTERNS = {
    3: ["CVE", "KV"],                   # vyn, zex, kro (только как основа)
    4: ["CVCV", "KVE", "VCVE"],         # vyna, krox, axon
    5: ["CVCVE", "KVCV", "CVECV"],      # zexor, kroma, zenko
}

# Аффиксы. Первые — из ТЗ, остальные — популярные дополнения.
PREFIXES = ["the_real_", "x_", "its_", "im_", "real_", "mr_"]
SUFFIXES = ["_dev", "_gg", "_hq", "_io", "_x", "_pro", "_ton", "_eth", "hq", "io", "gg", "x"]

# Лит-спик: только «читаемые» замены. g->9, b->8 и т.п. не используем — их хуже читают.
LEET = {"a": "4", "e": "3", "i": "1", "o": "0", "s": "5", "t": "7"}

# Валидный юзернейм Telegram: буква в начале, затем a-z/0-9/_, без "_" в конце.
VALID_RE = re.compile(r"^[a-z][a-z0-9_]*[a-z0-9]$")
MIN_LEN, MAX_LEN = 4, 32


@dataclass(frozen=True)
class Candidate:
    """Сгенерированный ник и стратегия, которой он получен."""

    username: str
    kind: str  # portmanteau | affix | leet | short


def is_valid_username(name: str) -> bool:
    """Проверка синтаксиса по правилам Telegram (без запросов в сеть)."""
    return (
        MIN_LEN <= len(name) <= MAX_LEN
        and VALID_RE.match(name) is not None
        and "__" not in name
    )


class UsernameGenerator:
    """Генератор мутаций, портманто, аффиксов, лит-спика и коротких слогов."""

    # Доля каждой стратегии в итоговой пачке (нормализуется автоматически).
    DEFAULT_MIX = {"portmanteau": 0.40, "short": 0.25, "leet": 0.20, "affix": 0.15}

    def __init__(
        self,
        dictionary_dir: str | Path = "dictionaries",
        seed: int | None = None,
        min_length: int = 4,
        max_length: int = 14,
    ) -> None:
        self.rng = random.Random(seed)
        self.dictionary = load_dictionary(dictionary_dir)
        self.words = sorted(flatten(self.dictionary))
        self.min_length = max(MIN_LEN, min_length)
        self.max_length = min(MAX_LEN, max_length)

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
        while True:
            word = self.rng.choice(self.words)
            if min_len <= len(word) <= max_len:
                return word

    def _fits(self, name: str) -> bool:
        return self.min_length <= len(name) <= self.max_length and is_valid_username(name)

    # ------------------------------------------------------------------
    # 1. Портманто (склейки)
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
    # 2. Аффиксы
    # ------------------------------------------------------------------
    def with_affix(self) -> str:
        """Слово (или короткая склейка) + приставка или суффикс."""
        base = self._pick(3, 7) if self.rng.random() < 0.7 else self.portmanteau()
        if self.rng.random() < 0.3:
            return self.rng.choice(PREFIXES) + base   # the_real_zen, x_neo
        return base + self.rng.choice(SUFFIXES)       # wolf_dev, neonhq

    # ------------------------------------------------------------------
    # 3. Лит-спик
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
        base = self._pick(4, 9) if self.rng.random() < 0.6 else self.portmanteau()
        return self.leetify(base)

    # ------------------------------------------------------------------
    # 4. Короткие произносимые комбинации
    # ------------------------------------------------------------------
    def _syllable(self, pattern: str) -> str:
        out = []
        for ch in pattern:
            if ch == "C":
                out.append(self.rng.choice(ONSET))
            elif ch == "K":
                out.append(self.rng.choice(CLUSTERS))
            elif ch == "V":
                # "y" реже остальных, чтобы не было перебора yy
                out.append(self.rng.choice("aaeeiioouuy"))
            elif ch == "E":
                out.append(self.rng.choice(CODA))
        return "".join(out)

    def short(self) -> str:
        """
        4-5-буквенный произносимый ник. 3-буквенные слоги (vyn, kro, zex)
        генерируются как основа и дополняются до допустимой длины.
        """
        roll = self.rng.random()
        if roll < 0.35:
            # 3-буквенный слог + гласная/согласная -> 4 буквы (vyn -> vyna)
            base = self._syllable(self.rng.choice(SHORT_PATTERNS[3]))
            tail = self.rng.choice(VOWELS[:5]) if base[-1] not in VOWELS else self.rng.choice(CODA)
            return base + tail
        length = 4 if roll < 0.55 else 5
        return self._syllable(self.rng.choice(SHORT_PATTERNS[length]))

    # ------------------------------------------------------------------
    # Основной метод
    # ------------------------------------------------------------------
    def generate(self, count: int = 1000, mix: dict[str, float] | None = None) -> list[Candidate]:
        """
        Генерирует `count` уникальных валидных ников.
        `mix` — доли стратегий, например {"portmanteau": 0.5, "short": 0.5}.
        """
        mix = mix or self.DEFAULT_MIX
        makers = {
            "portmanteau": self.portmanteau,
            "affix": self.with_affix,
            "leet": self.leet,
            "short": self.short,
        }
        kinds = [k for k in mix if k in makers and mix[k] > 0]
        weights = [mix[k] for k in kinds]

        seen: set[str] = set()
        result: list[Candidate] = []
        attempts, max_attempts = 0, count * 60
        while len(result) < count and attempts < max_attempts:
            attempts += 1
            kind = self.rng.choices(kinds, weights)[0]
            name = makers[kind]()
            if not name:
                continue
            name = name.lower()
            if name in seen or not self._fits(name):
                continue
            seen.add(name)
            result.append(Candidate(name, kind))
        return result


if __name__ == "__main__":
    # Быстрая проверка: python generator.py
    gen = UsernameGenerator(seed=42)
    for cand in gen.generate(30):
        print(f"{cand.kind:12} {cand.username}")
