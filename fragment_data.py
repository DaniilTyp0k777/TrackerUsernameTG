"""
fragment_data.py — исторические данные маркетплейса Fragment (Data Ingestion).

Что умеет модуль:
  * парсить выгрузки Fragment:
      - «копипаст» таблицы с fragment.com (как AlreadySold.txt / OnAuctionNow.txt:
        блоки `@name / name / .t.me / цена / ... / Sold / дата`);
      - CSV/TSV с колонками username, price, status (через pandas);
  * если файлов нет — заполнять базу демо-данными на основе реальных продаж
    (hacker, liar, news, web3, crypto, code, bank, ...);
  * хранить всё в SQLite (таблица fragment_sales, тот же файл, что и кэш чекера);
  * анализировать рынок: get_top_patterns() — какие корни (web, crypt, code, bank)
    и какие длины чаще всего продаются за большие деньги;
  * искать «похожие» проданные ники: для @webdev найдет @web3 (корень web).

Все цены — в TON (так их показывает Fragment).

Быстрая проверка:  python fragment_data.py
"""
from __future__ import annotations

import math
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional

import pandas as pd

from wordlists import load_dictionary

DEFAULT_DATA_DIR = "fragment_data"
PROJECT_ROOT = Path(__file__).resolve().parent

# Статусы в таблице fragment_sales.
SOLD, AUCTION, FOR_SALE = "sold", "auction", "sale"

# Бренды — только для статистики по категориям (генератор их не использует:
# ники с чужими торговыми марками рискованно перепродавать).
BRANDS = {
    "amazon", "nike", "adidas", "gucci", "dior", "chanel", "armani", "fendi",
    "toyota", "volvo", "nissan", "audi", "ford", "sony", "dell", "xbox", "apple",
    "ebay", "facebook", "discord", "tinder", "linkedin", "gmail", "baidu",
    "pepsi", "coke", "nestle", "visa", "sber", "alfa", "qiwi", "ozon", "hsbc",
    "jpmorgan", "forbes", "msnbc", "nasa", "fifa", "playboy", "iqos", "oppo",
    "mclaren", "porsche", "tesla", "google", "youtube", "netflix", "spotify",
}

# Демо-база: реальные продажи Fragment (цены в TON, из AlreadySold.txt).
# Используется, только если нет ни одного файла с данными.
DEMO_SALES: list[tuple[str, float]] = [
    ("hacker", 1_069_420), ("liar", 1_060_000), ("news", 994_000), ("bank", 850_000),
    ("auto", 900_000), ("chat", 700_000), ("king", 675_000), ("game", 500_000),
    ("meta", 404_000), ("casino", 400_000), ("doge", 350_000), ("pizza", 346_000),
    ("coin", 300_000), ("cash", 250_000), ("web3", 224_000), ("trade", 200_000),
    ("fund", 180_000), ("crypto", 153_000), ("server", 150_000), ("hack", 133_000),
    ("data", 126_000), ("swap", 120_000), ("token", 100_000), ("webx", 81_000),
    ("cryptofund", 74_000), ("code", 68_000), ("tech", 60_000), ("cryptodev", 38_000),
]

# Дата в выгрузке Fragment: «8 Dec 2026 at 11:53».
_DATE_RE = re.compile(r"^\d{1,2} [A-Z][a-z]{2} \d{4} at \d{2}:\d{2}$")
# Цена: «1,069,420» или «26,250.5».
_PRICE_RE = re.compile(r"^\d[\d,]*(?:\.\d+)?$")
_USERNAME_RE = re.compile(r"^[a-z][a-z0-9_]{2,31}$")


def parse_price(raw: object) -> Optional[float]:
    """'1,069,420' -> 1069420.0; '224k' -> 224000.0; мусор -> None."""
    if raw is None or (isinstance(raw, float) and math.isnan(raw)):
        return None
    text = str(raw).strip().lower().replace(",", "").replace(" ", "").replace("ton", "")
    mult = 1.0
    if text.endswith("k"):
        mult, text = 1_000.0, text[:-1]
    elif text.endswith("m"):
        mult, text = 1_000_000.0, text[:-1]
    try:
        return float(text) * mult
    except ValueError:
        return None


def format_ton(price: float) -> str:
    """224000 -> '224k', 1069420 -> '1.07M', 85.4 -> '85'."""
    if price >= 1_000_000:
        return f"{price / 1_000_000:.2f}M"
    if price >= 10_000:
        return f"{price / 1_000:.0f}k"
    if price >= 1_000:
        return f"{price / 1_000:.1f}k"
    return f"{price:.0f}"


@dataclass(frozen=True)
class Sale:
    """Одна запись: продажа, текущий аукцион или лот «на продаже»."""

    username: str
    price_ton: float
    status: str = SOLD
    date: str = ""         # ISO-дата сделки / окончания аукциона, если известна
    source: str = ""       # имя файла или 'demo'


@dataclass(frozen=True)
class Comparable:
    """Похожий ник из базы Fragment — ориентир цены."""

    username: str
    price_ton: float
    status: str
    relation: str          # «точное совпадение», «корень web», «префикс»...
    relevance: float       # 0..1 — насколько сравнение уместно

    def describe(self) -> str:
        verb = {SOLD: "продан за", AUCTION: "на аукционе от", FOR_SALE: "продается за"}
        return f"похожий @{self.username} {verb.get(self.status, '—')} {format_ton(self.price_ton)} TON"


@dataclass
class TopPatterns:
    """Результат get_top_patterns()."""

    roots: pd.DataFrame     # root, count, median_price, mean_price, max_price, examples, weight
    lengths: pd.DataFrame   # length, count, median_price, mean_price, max_price
    min_price: float        # порог «дорогой продажи», по которому считали

    def root_weights(self, limit: int = 40) -> list[tuple[str, float]]:
        """[(root, вес)] для генератора — чем дороже корень, тем чаще его берем."""
        head = self.roots.head(limit)
        return list(zip(head["root"], head["weight"]))


# ---------------------------------------------------------------------------
# Парсинг файлов
# ---------------------------------------------------------------------------
def parse_fragment_dump(text: str, source: str = "") -> list[Sale]:
    """
    Парсит текст, скопированный со страницы fragment.com (Top Auctions / Sold).

    Якорь записи — строка '.t.me': строка перед ней — ник, первая «ценовая»
    строка после нее — цена. Статус берется из блока (Sold / For sale), а если
    его нет и в заголовке есть 'Auction ends in' / 'Minimum bid' — это аукцион.
    """
    lines = [ln.strip() for ln in text.splitlines()]
    header = " ".join(lines[:5]).lower()
    default_status = AUCTION if ("auction ends" in header or "minimum bid" in header) else SOLD

    anchors = [i for i, ln in enumerate(lines) if ln == ".t.me"]
    sales: list[Sale] = []
    for n, i in enumerate(anchors):
        name = lines[i - 1].lower() if i > 0 else ""
        if not _USERNAME_RE.match(name):
            continue
        end = anchors[n + 1] - 2 if n + 1 < len(anchors) else len(lines)
        block = lines[i + 1:end]

        price = next((parse_price(ln) for ln in block if _PRICE_RE.match(ln)), None)
        if price is None:
            continue

        status = default_status
        lowered = {ln.lower() for ln in block}
        if "sold" in lowered:
            status = SOLD
        elif "for sale" in lowered:
            status = FOR_SALE

        date = ""
        for ln in block:
            if _DATE_RE.match(ln):
                try:
                    date = datetime.strptime(ln, "%d %b %Y at %H:%M").isoformat(timespec="minutes")
                except ValueError:
                    pass
                break
        sales.append(Sale(name, price, status, date, source))
    return sales


def parse_table_file(path: Path) -> list[Sale]:
    """CSV/TSV/TXT-таблица с колонками username, price[, status, date] (pandas)."""
    df = pd.read_csv(path, sep=None, engine="python", dtype=str)
    df.columns = [c.strip().lower() for c in df.columns]
    aliases = {"name": "username", "user": "username", "price_ton": "price", "value": "price"}
    df = df.rename(columns={c: aliases.get(c, c) for c in df.columns})
    if not {"username", "price"} <= set(df.columns):
        raise ValueError(f"{path.name}: нужны колонки username и price, есть {list(df.columns)}")

    sales = []
    for row in df.itertuples(index=False):
        name = str(row.username).strip().lstrip("@").lower()
        price = parse_price(row.price)
        if not _USERNAME_RE.match(name) or price is None:
            continue
        status = str(getattr(row, "status", SOLD) or SOLD).strip().lower()
        status = {"on auction": AUCTION, "for sale": FOR_SALE}.get(status, status)
        if status not in (SOLD, AUCTION, FOR_SALE):
            status = SOLD
        date = str(getattr(row, "date", "") or "")
        sales.append(Sale(name, price, status, "" if date == "nan" else date, path.name))
    return sales


def read_text_any(path: Path) -> str:
    """
    Читает выгрузку в любой типичной для Windows кодировке: UTF-8 (с BOM и без),
    UTF-16 (Блокнот «Юникод»), cp1251. Переводы строк CRLF/LF не важны.
    """
    raw = path.read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    for enc in ("utf-8-sig", "cp1251"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def parse_file(path: str | Path) -> list[Sale]:
    """Автоопределение формата: выгрузка fragment.com или таблица."""
    path = Path(path)
    text = read_text_any(path)
    if "\n.t.me" in text.replace("\r\n", "\n"):
        return parse_fragment_dump(text, path.name)
    return parse_table_file(path)


# ---------------------------------------------------------------------------
# База
# ---------------------------------------------------------------------------
class FragmentDB:
    """Таблица fragment_sales в SQLite + аналитика на pandas."""

    def __init__(self, db_path: str | Path = "data/cache.sqlite3",
                 dictionary_dir: str | Path = "dictionaries") -> None:
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(db_path))
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS fragment_sales (
                username    TEXT NOT NULL,
                status      TEXT NOT NULL,          -- sold | auction | sale
                price_ton   REAL NOT NULL,
                deal_date   TEXT,                   -- ISO, если известна
                length      INTEGER NOT NULL,
                category    TEXT NOT NULL,
                source      TEXT,
                imported_at TEXT NOT NULL,
                PRIMARY KEY (username, status)
            )
            """
        )
        self.conn.commit()

        self.dictionary = load_dictionary(dictionary_dir)
        self.vocab = {w for words in self.dictionary.values() for w in words if len(w) >= 3}
        self._df: Optional[pd.DataFrame] = None

    # --- корни и категории -------------------------------------------
    def roots_of(self, name: str) -> list[str]:
        """
        Корни ника — словарные слова в начале или в конце ника (web3 -> web,
        cryptofund -> crypto + fund). Вложенные корни отбрасываются: в «start»
        не будет «art», в «cryptofund» — «crypt».
        """
        core = re.sub(r"[^a-z]", "", name)
        found = set()
        for w in self.vocab:
            if core.startswith(w):
                rest = core[len(w):]
            elif core.endswith(w):
                rest = core[:-len(w)]
            else:
                continue
            if self._is_real_split(w, rest):
                found.add(w)
        return sorted(w for w in found if not any(w != o and w in o for o in found))

    def _is_real_split(self, root: str, rest: str) -> bool:
        """
        Отсекает случайные совпадения: «bet» в «beta», «art» в «chart».
        Чем короче корень, тем строже требования к остатку ника.
        """
        if not rest or rest in self.vocab or rest in ("ai", "io", "hq", "x", "z"):
            return True
        if len(root) >= 5:
            return True
        return len(root) == 4 and len(rest) <= 3

    def category_of(self, name: str) -> str:
        """Категория для статистики: brands / it / crypto / finance / nouns / ... / other."""
        core = re.sub(r"[^a-z]", "", name)
        if core in BRANDS or any(core.startswith(b) for b in BRANDS if len(b) >= 4):
            return "brands"
        roots = self.roots_of(name)
        # finance раньше crypto: bank/coin/cash — это скорее финансы.
        for cat in ("finance", "it", "crypto", "nouns", "games", "english", "slang", "nicks"):
            words = set(self.dictionary.get(cat, []))
            if any(r in words for r in roots):
                return cat
        return "other"

    # --- запись ------------------------------------------------------
    def upsert(self, sales: Iterable[Sale]) -> int:
        now = datetime.now().isoformat(timespec="seconds")
        rows = [
            (s.username, s.status, s.price_ton, s.date, len(s.username),
             self.category_of(s.username), s.source, now)
            for s in sales
        ]
        self.conn.executemany(
            "INSERT OR REPLACE INTO fragment_sales "
            "(username, status, price_ton, deal_date, length, category, source, imported_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        self.conn.commit()
        self._df = None  # сбрасываем кэш DataFrame
        return len(rows)

    def import_path(self, path: str | Path) -> dict[str, int]:
        """Импорт файла или всех *.txt / *.csv / *.tsv из папки. {файл: записей}."""
        path = Path(path)
        files = (sorted(p for p in path.iterdir() if p.suffix.lower() in (".txt", ".csv", ".tsv"))
                 if path.is_dir() else [path])
        report: dict[str, int] = {}
        for file in files:
            try:
                report[file.name] = self.upsert(parse_file(file))
            except (OSError, ValueError, pd.errors.ParserError) as exc:
                report[file.name] = 0
                print(f"[fragment_data] пропускаю {file.name}: {exc}")
        return report

    def seed_demo(self) -> int:
        """Демо-база из реальных продаж — когда своих файлов нет."""
        return self.upsert(Sale(n, p, SOLD, "", "demo") for n, p in DEMO_SALES)

    @staticmethod
    def resolve_dir(data_dir: str | Path) -> Path:
        """
        Папка с выгрузками. Относительный путь ищется сначала от текущей папки,
        потом от папки проекта: запуск из IDE с другой рабочей папкой не должен
        молча переключать программу на демо-базу.
        """
        folder = Path(data_dir)
        if folder.is_absolute() or folder.is_dir():
            return folder
        return PROJECT_ROOT / folder

    def ensure_data(self, data_dir: str | Path = DEFAULT_DATA_DIR) -> str:
        """
        Импортирует из data_dir ВСЕ выгрузки (*.txt / *.csv / *.tsv): новые файлы и
        файлы, которые изменились с прошлого импорта (размер или время изменения).
        Если реальных данных нет — загружается демо-база (см. is_demo_only).
        """
        folder = self.resolve_dir(data_dir)
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS fragment_files ("
            "name TEXT PRIMARY KEY, size INTEGER, mtime_ns INTEGER, rows INTEGER, imported_at TEXT)"
        )
        known = {name: (size, mtime) for name, size, mtime in
                 self.conn.execute("SELECT name, size, mtime_ns FROM fragment_files")}
        report: dict[str, int] = {}
        if folder.is_dir():
            for file in sorted(folder.iterdir()):
                if file.suffix.lower() not in (".txt", ".csv", ".tsv"):
                    continue
                stat = file.stat()
                if known.get(file.name) == (stat.st_size, stat.st_mtime_ns):
                    continue
                rows = self.import_path(file).get(file.name, 0)
                report[file.name] = rows
                self.conn.execute(
                    "INSERT OR REPLACE INTO fragment_files VALUES (?, ?, ?, ?, ?)",
                    (file.name, stat.st_size, stat.st_mtime_ns, rows,
                     datetime.now().isoformat(timespec="seconds")),
                )
            self.conn.commit()
        if not self.count():
            return f"выгрузок нет в {folder} — загружена демо-база ({self.seed_demo()} продаж)"
        sold, auction = self.status_counts()
        files = ", ".join(f"{k} ({v})" for k, v in report.items())
        head = f"импортировано: {files}; " if report else ""
        return f"{head}в базе {sold} продаж и {auction} аукционов Fragment"

    def status_counts(self) -> tuple[int, int]:
        rows = dict(self.conn.execute("SELECT status, COUNT(*) FROM fragment_sales GROUP BY status"))
        return rows.get(SOLD, 0), rows.get(AUCTION, 0) + rows.get(FOR_SALE, 0)

    def is_demo_only(self) -> bool:
        """True, если в базе нет ни одной реальной выгрузки (только DEMO_SALES)."""
        row = self.conn.execute(
            "SELECT COUNT(*) FROM fragment_sales WHERE source != 'demo'").fetchone()
        return row[0] == 0

    # --- чтение ------------------------------------------------------
    def count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM fragment_sales").fetchone()[0]

    def dataframe(self) -> pd.DataFrame:
        if self._df is None:
            df = pd.read_sql_query("SELECT * FROM fragment_sales", self.conn)
            df["roots"] = df["username"].map(self.roots_of)
            self._df = df
        return self._df

    def sold(self) -> pd.DataFrame:
        df = self.dataframe()
        return df[df["status"] == SOLD]

    def lookup(self, username: str) -> Optional[Comparable]:
        """Точное совпадение в базе (приоритет — продажа)."""
        df = self.dataframe()
        hit = df[df["username"] == username.lower()]
        if hit.empty:
            return None
        row = hit.sort_values("status", key=lambda s: s != SOLD).iloc[0]
        return Comparable(row.username, float(row.price_ton), row.status, "точное совпадение", 1.0)

    def top_sales(self, n: int = 10) -> pd.DataFrame:
        return self.sold().nlargest(n, "price_ton")[["username", "price_ton", "category", "deal_date"]]

    def category_stats(self) -> pd.DataFrame:
        sold = self.sold()
        if sold.empty:
            return pd.DataFrame(columns=["category", "count", "mean_price", "median_price", "max_price"])
        stats = (sold.groupby("category")["price_ton"]
                 .agg(count="count", mean_price="mean", median_price="median", max_price="max")
                 .reset_index().sort_values("median_price", ascending=False))
        return stats

    def length_stats(self) -> pd.DataFrame:
        sold = self.sold()
        return (sold.groupby("length")["price_ton"]
                .agg(count="count", median_price="median", mean_price="mean", max_price="max")
                .reset_index())

    def get_top_patterns(self, min_price: Optional[float] = None, top_n: int = 30) -> TopPatterns:
        """
        Какие корни и длины чаще всего продаются за большие деньги.

        min_price — порог «дорогой» продажи; по умолчанию медиана всех продаж.
        Вес корня = log10(медианная цена) * (1 + ln(число продаж)): учитываем
        и дороговизну, и то, что корень продается регулярно (ликвидность).
        """
        sold = self.sold()
        if sold.empty:
            empty = pd.DataFrame(columns=["root", "count", "median_price", "mean_price",
                                          "max_price", "examples", "weight"])
            return TopPatterns(empty, pd.DataFrame(), 0.0)

        threshold = float(sold["price_ton"].median()) if min_price is None else float(min_price)
        rich = sold[sold["price_ton"] >= threshold]

        exploded = rich.explode("roots").dropna(subset=["roots"])
        if exploded.empty:
            roots = pd.DataFrame(columns=["root", "count", "median_price", "mean_price",
                                          "max_price", "examples", "weight"])
        else:
            roots = (exploded.groupby("roots")
                     .agg(count=("username", "count"),
                          median_price=("price_ton", "median"),
                          mean_price=("price_ton", "mean"),
                          max_price=("price_ton", "max"),
                          examples=("username", lambda s: ", ".join(s.head(3))))
                     .reset_index().rename(columns={"roots": "root"}))
            roots["weight"] = (roots["median_price"].clip(lower=10).map(math.log10)
                               * (1 + roots["count"].map(math.log)))
            roots = roots.sort_values(["weight", "max_price"], ascending=False).head(top_n)

        lengths = (rich.groupby("length")["price_ton"]
                   .agg(count="count", median_price="median", mean_price="mean", max_price="max")
                   .reset_index().sort_values("count", ascending=False))
        return TopPatterns(roots.reset_index(drop=True), lengths.reset_index(drop=True), threshold)

    def find_similar(self, username: str, limit: int = 3) -> list[Comparable]:
        """
        Похожие ники из базы: точное совпадение, ник-префикс/суффикс
        (@web в @webdev) или общий корень (@web3 и @webdev -> web).
        """
        name = username.lower()
        my_roots = set(self.roots_of(name))
        found: dict[str, Comparable] = {}
        for row in self.dataframe().itertuples(index=False):
            other = row.username
            if other == name:
                comp = Comparable(other, row.price_ton, row.status, "точное совпадение", 1.0)
            elif len(other) >= 3 and (name.startswith(other) or name.endswith(other)):
                comp = Comparable(other, row.price_ton, row.status, "часть ника",
                                  len(other) / len(name))
            else:
                shared = my_roots & set(row.roots)
                if not shared:
                    continue
                root = max(shared, key=len)
                comp = Comparable(other, row.price_ton, row.status, f"корень {root}",
                                  0.5 * len(root) / max(len(name), len(other)))
            prev = found.get(other)
            if prev is None or comp.relevance > prev.relevance or (
                    comp.relevance == prev.relevance and comp.status == SOLD):
                found[other] = comp
        ranked = sorted(found.values(),
                        key=lambda c: (c.relevance * math.log10(max(c.price_ton, 10)), c.status == SOLD),
                        reverse=True)
        return ranked[:limit]

    def similar_hint(self, username: str) -> str:
        """Короткая подсказка для таблицы: «похожий @web3 продан за 224k TON»."""
        similar = [c for c in self.find_similar(username, 1) if c.relation != "точное совпадение"]
        return similar[0].describe() if similar else ""

    def close(self) -> None:
        self.conn.close()


if __name__ == "__main__":
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        db = FragmentDB(Path(tmp) / "demo.sqlite3")
        print(db.ensure_data())
        patterns = db.get_top_patterns()
        print(patterns.roots.head(10).to_string())
        print(patterns.lengths.to_string())
        for probe in ("webdev", "cryptolord", "bankpay"):
            print(probe, "->", db.similar_hint(probe) or "-")
        db.close()
