"""
wordlists.py — базовые словари для генератора и скоринга.

Словари разбиты по категориям (английские слова, IT, крипта, игры, сленг, ники).
Можно расширять их без правки кода: положи файл `dictionaries/<категория>.txt`
(одно слово в строке, строки с `#` игнорируются) — он будет подхвачен автоматически.
"""
from __future__ import annotations

import re
from pathlib import Path

# Встроенные базовые списки. Специально без мусора и очень длинных слов:
# из них потом собираются портманто, аффиксы и лит-спик.
BASE_WORDS: dict[str, list[str]] = {
    "english": [
        "dark", "night", "shadow", "storm", "fire", "ice", "wolf", "fox", "hawk",
        "raven", "lion", "tiger", "ghost", "star", "moon", "sun", "sky", "wave",
        "stone", "iron", "gold", "silver", "neon", "nova", "void", "blade", "pilot",
        "lord", "king", "queen", "prince", "hunter", "rider", "drift", "flux",
        "pulse", "echo", "zen", "vibe", "dream", "wild", "lucky", "swift", "silent",
        "rapid", "atom", "orbit", "rocket", "comet", "lunar", "solar", "alpha",
        "omega", "prime", "zero", "max", "ultra", "mega", "nano", "micro", "hyper",
        "super", "pure", "cold", "bold", "calm", "grim", "sly", "odd", "red", "blue",
        "black", "white", "frost", "ember", "spark", "light", "rain", "cloud",
        "magic", "royal", "silk", "venom", "steel", "crown", "sword", "arrow",
    ],
    "it": [
        "code", "dev", "hack", "hacker", "byte", "bit", "data", "stack", "node",
        "root", "admin", "sudo", "kernel", "linux", "shell", "bash", "script",
        "python", "rust", "java", "debug", "bug", "pixel", "logic", "cyber", "tech",
        "net", "web", "api", "git", "cache", "proxy", "server", "neural", "quantum",
        "robot", "bot", "matrix", "binary", "syntax", "lambda", "vector", "crypt",
        "cipher", "token", "algo", "array", "loop", "async", "cloud", "docker",
    ],
    "crypto": [
        "crypto", "coin", "chain", "block", "ledger", "wallet", "hodl", "pump",
        "whale", "bull", "bear", "satoshi", "ether", "defi", "nft", "stake", "mint",
        "swap", "yield", "miner", "hash", "ton", "gem", "degen", "ape", "lambo",
        "fomo", "based", "rekt", "airdrop", "vault", "trader", "rich", "cash",
        "money", "bank", "fund", "profit", "flip", "bitcoin", "solana",
    ],
    "games": [
        "gamer", "play", "player", "game", "quest", "loot", "raid", "boss", "tank",
        "sniper", "ninja", "samurai", "knight", "wizard", "mage", "rogue", "elf",
        "orc", "dragon", "titan", "legend", "hero", "clan", "guild", "arena",
        "spawn", "combo", "arcade", "noob", "pro", "elite", "rank", "glitch",
        "speed", "run", "frag", "clutch", "ace", "mvp", "slayer", "warden",
    ],
    "slang": [
        "vibe", "drip", "sus", "lit", "goat", "fam", "bro", "dude", "chill", "hype",
        "flex", "swag", "lowkey", "savage", "cap", "nocap", "yeet", "mood", "slay",
        "epic", "wavy", "fresh", "cool", "zoom", "baller", "boujee", "gang",
    ],
    "nicks": [
        "neo", "rex", "ash", "kai", "zed", "jax", "vex", "lux", "nyx", "rio", "leo",
        "kira", "yuki", "ryu", "zara", "mira", "onyx", "blaze", "viper", "phantom",
        "reaper", "shade", "spectre", "axel", "zion", "orion", "atlas", "loki",
    ],
}

# Допустимое слово для словаря: только латиница, 2..12 символов.
_WORD_RE = re.compile(r"^[a-z]{2,12}$")


def load_dictionary(extra_dir: str | Path = "dictionaries") -> dict[str, list[str]]:
    """
    Возвращает словари по категориям: встроенные + пользовательские из `extra_dir`.

    Каждый файл `<категория>.txt` дополняет (или создает) одноименную категорию.
    Дубликаты и некорректные слова отбрасываются.
    """
    result: dict[str, set[str]] = {k: set(v) for k, v in BASE_WORDS.items()}

    folder = Path(extra_dir)
    if folder.is_dir():
        for file in sorted(folder.glob("*.txt")):
            category = file.stem.lower()
            bucket = result.setdefault(category, set())
            for line in file.read_text(encoding="utf-8").splitlines():
                word = line.strip().lower()
                if word and not word.startswith("#") and _WORD_RE.match(word):
                    bucket.add(word)

    # Сортируем, чтобы при одинаковом seed генерация была воспроизводимой.
    return {k: sorted(v) for k, v in result.items() if v}


def flatten(dictionary: dict[str, list[str]]) -> set[str]:
    """Все слова из всех категорий одним множеством (используется скорингом)."""
    words: set[str] = set()
    for items in dictionary.values():
        words.update(items)
    return words
