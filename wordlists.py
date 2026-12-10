"""
wordlists.py — базовые словари для генератора и скоринга.

Словари разбиты по категориям (английские слова, IT, крипта, игры, сленг, ники).
Можно расширять их без правки кода: положи файл `dictionaries/<категория>.txt`
(одно слово в строке, строки с `#` игнорируются) — он будет подхвачен автоматически.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Iterable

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
        # Слова-аффиксы генератора: без них aether+born или pay+guru не разбирались бы на слова.
        "born", "smith", "gate", "real", "fall", "guru", "lore", "deals", "wing",
        "verse", "mark", "get", "base", "craft", "check", "deep", "free", "new", "big",
        # Короткие слова для ников 5-6 букв (3+3, 4+2): sun+way, eco+kit, jet+pal.
        "way", "fit", "kit", "pad", "pal", "bay", "den", "gym", "job", "bar", "cup", "map",
        "mix", "pen", "pin", "set", "zip", "dot", "ink", "log", "jet", "air", "fun", "joy",
        "hot", "eco", "bio", "geo", "owl", "bee", "oak", "day", "spot", "nest", "hive", "deck",
        "yard", "fly", "hill", "peak", "path", "road", "wise", "keen", "sure", "glow",
    ],
    "it": [
        "code", "dev", "hack", "hacker", "byte", "bit", "data", "stack", "node",
        "root", "admin", "sudo", "kernel", "linux", "shell", "bash", "script",
        "python", "rust", "java", "debug", "bug", "pixel", "logic", "cyber", "tech",
        "net", "web", "api", "git", "cache", "proxy", "server", "neural", "quantum",
        "robot", "bot", "matrix", "binary", "syntax", "lambda", "vector", "crypt",
        "cipher", "token", "algo", "array", "loop", "async", "cloud", "docker",
        "ai", "gpt", "llm", "model", "prompt", "agent", "dataset", "host",
        "hosting", "domain", "domains", "email", "mail", "digital", "digit",
        "online", "system", "network", "software", "startup", "studio", "devops",
        "backend", "frontend", "browser", "app", "apps", "mobile", "smart",
        "gadget", "chip", "laptop", "console", "terminal", "compiler", "github",
        "gitlab", "security", "secure", "firewall", "vpn", "wifi", "core", "saas",
        "bots", "chatbot", "openai", "chatgpt",
    ],
    "crypto": [
        "crypto", "coin", "chain", "block", "ledger", "wallet", "hodl", "pump",
        "whale", "bull", "bear", "satoshi", "ether", "defi", "nft", "stake", "mint",
        "swap", "yield", "miner", "hash", "ton", "gem", "degen", "ape", "lambo",
        "fomo", "based", "rekt", "airdrop", "vault", "trader", "rich", "cash",
        "money", "bank", "fund", "profit", "flip", "bitcoin", "solana",
        "web", "dao", "dex", "dapp", "nfts", "meme", "memecoin", "shitcoin",
        "altcoin", "tokens", "staking", "farm", "pool", "bridge", "oracle",
        "layer", "onchain", "usdt", "usdc", "busd", "eth", "btc", "sol", "doge",
        "dogecoin", "pepe", "shib", "tron", "gram", "toncoin", "jetton",
        "metaverse", "meta", "mining", "holder", "moon", "rocket", "dump", "gems",
        "presale", "launch", "signal", "signals", "trade", "trading", "exchange",
        "escrow", "coinbase", "zcash", "huobi", "okex",
    ],
    # Реальные английские существительные: на Fragment дороже всего продаются
    # именно настоящие слова (news, bank, game, pizza, hotels, ...).
    "nouns": [
        "news", "game", "chat", "home", "life", "love", "city", "world", "land",
        "house", "store", "shop", "market", "trade", "deal", "offer", "price",
        "sale", "sales", "club", "team", "crew", "army", "camp", "school", "media",
        "music", "radio", "video", "videos", "photo", "film", "movie", "story",
        "book", "art", "design", "style", "fashion", "beauty", "food", "pizza",
        "coffee", "cafe", "chef", "travel", "travels", "trip", "tour", "hotel",
        "hotels", "beach", "island", "airport", "plane", "car", "cars", "bike",
        "sport", "sports", "golf", "chess", "poker", "dice", "slot", "slots",
        "lottery", "jackpot", "casino", "bet", "bets", "betting", "goal", "score",
        "scores", "match", "ticket", "tickets", "event", "events", "party",
        "dance", "gift", "gifts", "box", "card", "message", "link", "point",
        "plus", "start", "first", "best", "top", "fast", "easy", "free", "open",
        "secret", "mystery", "hope", "faith", "soul", "mind", "idea", "genius",
        "karma", "luck", "fortune", "empire", "kingdom", "castle", "tower",
        "port", "harbor", "garden", "forest", "river", "ocean", "sea", "planet",
        "mars", "earth", "space", "galaxy", "time", "clock", "date", "family",
        "kids", "baby", "girl", "boy", "woman", "man", "human", "people", "friend",
        "doctor", "lawyer", "police", "court", "union", "health", "care",
        "fitness", "yoga", "diet", "drink", "beer", "wine", "watch", "phone",
        "tool", "tools", "fish", "fishing", "cat", "cats", "dog", "dogs", "pets",
        "horse", "bird", "panda", "monkey", "frog", "rose", "flower", "fruit",
        "apple", "mango", "lemon", "honey", "sugar", "candy", "cake", "pasta",
        "burger", "sushi", "tea", "liar", "devil", "satan", "angel", "president",
        "chief", "boss", "agent", "partner", "expert", "adviser", "promo", "sale",
        "listing", "order", "delivery", "property", "realestate", "interior",
        "decor", "insurance", "school", "lessons", "english", "calendar",
        "feedback", "file", "logo", "name", "nickname", "list", "plate", "mall",
        "lady", "queen", "prince", "trust", "honest", "pride", "desire", "dawn",
        "north", "south", "island", "gulf", "drop", "seven", "sevens", "anime",
        "waifu", "funny", "viral", "weird", "awesome", "superb", "superior",
        "chart", "board", "panel", "studio", "hub", "lab", "labs", "zone",
    ],
    "finance": [
        "pay", "payment", "payments", "bank", "banker", "banking", "fund",
        "funds", "capital", "invest", "investor", "asset", "assets", "credit",
        "loan", "debt", "tax", "cash", "money", "wealth", "rich", "profit",
        "income", "budget", "price", "deposit", "exchange", "broker", "trade",
        "trades", "trader", "trading", "stock", "stocks", "bond", "bonds", "forex",
        "gold", "silver", "dollar", "euro", "coin", "coins", "currency",
        "finance", "invoice", "wallet", "insurance", "balance", "account",
        "escrow", "checkout", "billing", "salary", "bonus", "earn", "gain",
        "fintech", "neobank", "ebank", "paybox", "cashback", "rate", "middleman",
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

# Тематики, которые на Fragment стоят дороже остальных (IT / крипта / финансы).
PREMIUM_CATEGORIES = ("it", "crypto", "finance")

# Редкие тематики из dictionaries/*.txt: сквоттеры их почти не перебирают,
# поэтому шанс найти свободный красивый ник (aetherlord, voidpunk) выше.
RARE_CATEGORIES = ("mythology", "adjectives", "latin", "scifi")

# «Банальные» суффиксы: X + bot / box / ai / pay / dev сквоттеры давно перебрали.
BANAL_SUFFIXES = ("bot", "box", "ai", "pay", "dev")
# Корень, который встречается в корпусе чаще этого числа раз, считается заезженным.
BANAL_ROOT_LIMIT = 10

# Роли слов в составном нике. Осмысленная пара — «определение + слово»
# (neo+bank, sun+ares, dark+pilot) или «слово + типичное окончание» (pay+box,
# check+up, man+city). Пары вне этих ролей (bet+ymir, styx+red, seth+tea) — склейки
# без смысла. Список дополняется ролями из реальных продаж Fragment
# (см. learning.QualityFilter): первый корень проданного ника — «голова», последний — «хвост».
HEAD_WORDS = {
    "neo", "sun", "moon", "star", "dark", "night", "iron", "gold", "red", "blue", "black",
    "white", "true", "real", "pure", "prime", "smart", "fast", "easy", "open", "super", "mega",
    "meta", "hyper", "ultra", "nano", "micro", "deep", "big", "new", "free", "wild", "cool",
    "ice", "fire", "cyber", "crypto", "pay", "cash", "coin", "token", "block", "chain", "data",
    "code", "game", "play", "lucky", "magic", "royal", "alpha", "omega", "void", "solar",
    "lunar", "sky", "sea", "storm", "shadow", "silver", "steel", "frost", "neon", "nova", "zen",
    "swift", "bold", "calm", "cold", "silent", "rapid", "light", "cloud", "dream", "money",
    "bank", "trade", "check", "man", "mind", "soul", "art", "net", "tech", "bit", "ton", "gem",
    "bull", "bear", "whale", "degen", "first", "plus", "gift", "rain", "space", "time", "love",
    "home", "city", "world", "music", "film", "photo", "travel", "food", "sport", "dragon",
    "ghost", "wolf", "fox", "hawk", "raven", "lion", "tiger", "fortune", "secret", "elite",
    "air", "fun", "joy", "hot", "eco", "bio", "geo", "owl", "oak", "day", "jet", "zip", "mix",
    "ink", "fly", "peak", "wise", "keen", "sure", "glow", "bee", "hill",
}
TAIL_WORDS = {
    "lord", "punk", "forge", "core", "born", "rune", "wing", "fall", "gate", "craft", "shade",
    "flux", "verse", "wave", "rift", "lore", "mark", "smith", "fund", "bank", "pay", "hub",
    "lab", "labs", "dao", "club", "pro", "king", "zone", "max", "app", "bot", "team",
    "capital", "market", "swap", "world", "city", "base", "land", "news", "chat", "shop",
    "store", "trade", "cash", "coin", "wallet", "house", "life", "guru", "star", "boss",
    "deal", "deals", "link", "card", "box", "dev", "code", "studio", "up", "me", "blade",
    "hunter", "rider", "pilot", "knight", "slayer", "port", "point", "space", "vault", "mint",
    "pool", "net", "man", "girl", "boy", "fox", "wolf", "hawk", "crew", "army", "camp",
    "tower", "castle", "empire", "kingdom", "garden", "game", "games", "play", "quest", "chain",
    "block", "money", "trust", "union", "media", "music", "radio", "gram", "drop", "gift",
    "gifts", "pass", "ton", "coins", "tokens", "bet", "bets", "zen", "flow", "spark",
    "light", "fire", "storm", "moon", "sun", "sky", "soul", "mind", "dream", "lion", "tiger",
    "way", "fit", "kit", "pad", "pal", "bay", "den", "gym", "job", "bar", "cup", "map", "mix",
    "pen", "pin", "set", "dot", "ink", "log", "jet", "spot", "nest", "hive", "deck", "yard",
    "owl", "bee", "cat", "dog", "kid", "car", "fly", "hill", "peak", "path", "road", "glow",
}
# Аббревиатуры и сокращения: внутри склейки читаются как мусор (apicars, llmdog, gptcat).
ACRONYMS = {
    "api", "sdk", "gpu", "cpu", "cli", "llm", "gpt", "nft", "nfts", "dex", "dapp", "vpn",
    "usdt", "usdc", "busd", "eth", "btc", "mvp", "saas", "hq", "io", "ai", "wifi", "sol",
    "okex", "shib", "hodl", "fomo", "rekt",
}


def root_frequency(roots: Iterable[str], corpus: Iterable[str]) -> dict[str, int]:
    """
    Сколько раз каждый корень встречается в корпусе (словари + продажи Fragment +
    генофонд) в начале или в конце слова: crypto -> cryptofund, cryptodev, ...
    Частые корни (> BANAL_ROOT_LIMIT) — предсказуемые, их перебирают сквоттеры.
    """
    words = list(corpus)
    counts: dict[str, int] = {}
    for root in set(roots):
        if len(root) < 3:
            continue
        counts[root] = sum(1 for w in words if w.startswith(root) or w.endswith(root))
    return counts


def words_by_category(dictionary: dict[str, list[str]], categories: tuple[str, ...]) -> set[str]:
    """Слова из выбранных категорий одним множеством."""
    words: set[str] = set()
    for name in categories:
        words.update(dictionary.get(name, []))
    return words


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
