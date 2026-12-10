"""
checker.py — безопасная проверка доступности юзернеймов (режим «1 аккаунт, без прокси»).

Главное правило: аккаунт не должен получать FloodWait, даже ценой скорости.
Тяжелый contacts.ResolveUsernameRequest давал FloodWait на 21 час, поэтому в
массовой проверке используется ТОЛЬКО легкий account.CheckUsernameRequest:
  * True  -> Available (ник можно занять);
  * False -> Taken (занят: юзер, канал, резерв — кто именно, смотрим потом вручную);
  * USERNAME_INVALID -> Invalid, USERNAME_PURCHASE_AVAILABLE -> Fragment.
Один ник = ровно один запрос к Telegram.

Человеческий ритм (SafePacer):
  * пауза 3-6 с между запросами (delay_min / delay_max в config.json);
  * каждые 20 запросов «перекур» 1-2 минуты (break_every / break_min / break_max);
  * не больше 150 проверок за запуск (max_checks_per_run) — остальное main.py
    сохраняет в pending.txt и проверит в следующий раз.

FloodWait: если он меньше часа (flood_max_sleep) — спим и продолжаем; если больше —
FloodWaitStop: main.py сохраняет проверенное в CSV, пишет
«[!] Telegram выдал бан на X часов. Аккаунт в безопасности. Ждем...» и завершается.

Локальный стоп-лист (без запроса): bot / admin / support / moderator в нике или
совпадение с топ-1000 английских слов (stoplists/common_en_top1000.txt) ->
Taken (Local).

Остальное как раньше:

  * Кэш SQLite: ник, проверенный сегодня, повторно не проверяется.
  * Пул SOCKS5-прокси: каждый аккаунт подключается через свой прокси из пула,
    при обрыве соединения прокси помечается плохим и берется следующий.
    ВАЖНО: FloodWait Telegram выдает на АККАУНТ, а не на IP. Прокси скрывают
    IP и распределяют сетевую нагрузку, но реально увеличить скорость можно
    только добавив несколько аккаунтов (sessions в config.json). Прокси для
    одной сессии специально не меняется на каждом запросе — частая смена IP
    у одной сессии выглядит подозрительно и только повышает риск бана.
  * FloodWaitError: скрипт засыпает на нужное время (+ запас), а не падает.
    Если аккаунтов несколько — запрос уходит на свободный аккаунт.
  * Fragment: для занятых ников (и для 4-символьных, которые обычный API
    вообще не принимает) опционально парсится страница fragment.com.
"""
from __future__ import annotations

import asyncio
import random
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import unquote, urlparse

import aiohttp
from aiohttp_socks import ProxyConnector
from telethon import TelegramClient, errors, functions

from config import Config

# Обычные юзернеймы в Telegram — от 5 символов. Короче — только Fragment.
TELEGRAM_MIN_LEN = 5

# Локальный стоп-лист: такие ники почти всегда заняты — запрос не тратим.
STOP_SUBSTRINGS = ("bot", "admin", "support", "moderator")
COMMON_WORDS_FILE = Path(__file__).resolve().parent / "stoplists" / "common_en_top1000.txt"


def load_common_words(path: str | Path = COMMON_WORDS_FILE) -> set[str]:
    file = Path(path)
    if not file.exists():
        return set()
    return {ln.strip().lower() for ln in file.read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.startswith("#")}


def local_stop_reason(username: str, common_words: set[str]) -> Optional[str]:
    """Причина поставить Taken (Local) без запроса к Telegram, или None."""
    name = username.lower()
    for word in STOP_SUBSTRINGS:
        if word in name:
            return f"стоп-слово «{word}»"
    if name in common_words:
        return "слово из топ-1000 английских"
    return None


class FloodWaitStop(Exception):
    """FloodWait дольше flood_max_sleep: проверку надо остановить и сохранить результаты."""

    def __init__(self, seconds: int) -> None:
        super().__init__(f"FloodWait {seconds} с")
        self.seconds = seconds

    @property
    def hours(self) -> float:
        return self.seconds / 3600


class RunLimitReached(Exception):
    """Исчерпан лимит проверок за запуск (max_checks_per_run)."""


class NetworkFailure(Exception):
    """Сеть/прокси не ответили после нескольких попыток переподключения."""


def _is_purchase_available(exc: Exception) -> bool:
    """
    USERNAME_PURCHASE_AVAILABLE — ник продается на Fragment. telethon поднимает
    UsernamePurchaseAvailableError, у которого exc.message = 'BAD_REQUEST', поэтому
    проверка только по тексту никогда не срабатывала и такие ники уходили в Error.
    """
    return (isinstance(exc, getattr(errors, "UsernamePurchaseAvailableError", ()))
            or "PURCHASE_AVAILABLE" in (getattr(exc, "message", "") or ""))


class Status(str, Enum):
    PENDING = "Pending"
    CHECKING = "Checking"
    AVAILABLE = "Available"   # свободен — можно занять прямо сейчас
    TAKEN = "Taken"           # занят (CheckUsername = False): юзер, канал, резерв...
    TAKEN_LOCAL = "Taken (Local)"      # отсеян локальным стоп-листом, запрос не тратили
    TAKEN_USER = "Taken (User)"        # ник у юзера или бота — реальный конкурент
    TAKEN_CHANNEL = "Taken (Channel)"  # ник висит на канале или группе
    FRAGMENT = "Fragment"     # выставлен на Fragment (аукцион / продажа)
    RESERVED = "Reserved"     # зарезервирован Telegram: не назначен, но занять нельзя
    INVALID = "Invalid"       # недопустим по правилам Telegram (синтаксис, запрещенные слова)
    ERROR = "Error"


@dataclass
class CheckResult:
    username: str
    status: Status
    detail: str = ""          # пояснение: цена на Fragment, причина ошибки и т.п.
    cached: bool = False

    @property
    def link(self) -> str:
        """Ссылка для таблицы: Fragment для коллекционных, t.me для обычных."""
        if self.status == Status.FRAGMENT or len(self.username) < TELEGRAM_MIN_LEN:
            return f"https://fragment.com/username/{self.username}"
        return f"https://t.me/{self.username}"


# ---------------------------------------------------------------------------
# Кэш SQLite
# ---------------------------------------------------------------------------
class CheckCache:
    """Локальная база результатов. Ключ — ник, хранится дата последней проверки."""

    def __init__(self, path: str | Path) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path))
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS checks (
                username   TEXT PRIMARY KEY,
                status     TEXT NOT NULL,
                detail     TEXT,
                checked_on TEXT NOT NULL,   -- YYYY-MM-DD, для правила «не чаще раза в день»
                checked_at TEXT NOT NULL    -- полный timestamp для истории
            )
            """
        )
        self.conn.commit()

    def get_today(self, username: str) -> Optional[CheckResult]:
        """Результат, если ник уже проверяли сегодня, иначе None."""
        row = self.conn.execute(
            "SELECT status, detail FROM checks WHERE username = ? AND checked_on = ?",
            (username, date.today().isoformat()),
        ).fetchone()
        if not row:
            return None
        return CheckResult(username, Status(row[0]), row[1] or "", cached=True)

    def save(self, result: CheckResult) -> None:
        # Ошибки не кэшируем — их стоит перепроверить при следующем запуске.
        if result.status in (Status.ERROR, Status.PENDING, Status.CHECKING):
            return
        self.conn.execute(
            "INSERT OR REPLACE INTO checks (username, status, detail, checked_on, checked_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                result.username,
                result.status.value,
                result.detail,
                date.today().isoformat(),
                datetime.now().isoformat(timespec="seconds"),
            ),
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()


# ---------------------------------------------------------------------------
# Прокси
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Proxy:
    host: str
    port: int
    username: Optional[str] = None
    password: Optional[str] = None

    @classmethod
    def parse(cls, raw: str) -> "Proxy":
        """Принимает 'socks5://user:pass@host:port' или 'host:port'."""
        url = urlparse(raw if "://" in raw else f"socks5://{raw}")
        if not url.hostname or not url.port:
            raise ValueError(f"Некорректный прокси: {raw!r}")
        return cls(
            host=url.hostname,
            port=url.port,
            username=unquote(url.username) if url.username else None,
            password=unquote(url.password) if url.password else None,
        )

    def for_telethon(self) -> dict:
        # Формат прокси telethon (нужен пакет python-socks[asyncio]).
        return {
            "proxy_type": "socks5",
            "addr": self.host,
            "port": self.port,
            "username": self.username,
            "password": self.password,
            "rdns": True,
        }

    def url(self) -> str:
        auth = f"{self.username}:{self.password}@" if self.username else ""
        return f"socks5://{auth}{self.host}:{self.port}"

    def __str__(self) -> str:  # без пароля — для логов
        return f"{self.host}:{self.port}"


class ProxyPool:
    """Круговая ротация прокси с временным исключением «плохих»."""

    BAD_COOLDOWN = 300  # секунд, на которые плохой прокси исключается из ротации

    def __init__(self, raw_proxies: list[str]) -> None:
        self.items = [Proxy.parse(p) for p in raw_proxies]
        self._bad_until: dict[Proxy, float] = {}
        self._index = 0

    def __len__(self) -> int:
        return len(self.items)

    def next(self) -> Optional[Proxy]:
        """Следующий рабочий прокси или None, если пул пуст (работа напрямую)."""
        if not self.items:
            return None
        now = time.monotonic()
        for _ in range(len(self.items)):
            proxy = self.items[self._index % len(self.items)]
            self._index += 1
            if self._bad_until.get(proxy, 0) <= now:
                return proxy
        # Все прокси «плохие» — сбрасываем отметки и пробуем заново.
        self._bad_until.clear()
        proxy = self.items[self._index % len(self.items)]
        self._index += 1
        return proxy

    def mark_bad(self, proxy: Optional[Proxy]) -> None:
        if proxy is not None:
            self._bad_until[proxy] = time.monotonic() + self.BAD_COOLDOWN


# ---------------------------------------------------------------------------
# Аккаунты Telegram
# ---------------------------------------------------------------------------
class AccountSlot:
    """Один аккаунт (файл сессии) + его прокси + его собственные таймеры."""

    def __init__(self, session: str, cfg: Config, pool: ProxyPool) -> None:
        self.session = session
        self.name = Path(session).name
        self.cfg = cfg
        self.pool = pool
        self.client: Optional[TelegramClient] = None
        self.proxy: Optional[Proxy] = None
        self.next_allowed = 0.0   # monotonic-время, раньше которого запрос слать нельзя
        self.requests = 0

    async def connect(self) -> None:
        """
        Подключается через очередной прокси. При первом запуске telethon
        спросит номер телефона и код в консоли (поэтому вызывается ДО rich Live).
        """
        Path(self.session).parent.mkdir(parents=True, exist_ok=True)
        attempts = max(1, len(self.pool)) + 1
        last_error: Exception | None = None
        for _ in range(attempts):
            self.proxy = self.pool.next()
            client = TelegramClient(
                self.session,
                self.cfg.api_id,
                self.cfg.api_hash,
                proxy=self.proxy.for_telethon() if self.proxy else None,
                # 0 = telethon НЕ спит сам, а сразу бросает FloodWaitError —
                # обрабатываем его сами и показываем таймер в интерфейсе.
                flood_sleep_threshold=0,
                connection_retries=2,
                timeout=20,
            )
            try:
                await client.connect()
                if not await client.is_user_authorized():
                    await client.start()  # интерактивный вход: телефон + код (+ 2FA)
                self.client = client
                return
            except (OSError, ConnectionError, asyncio.TimeoutError) as exc:
                last_error = exc
                self.pool.mark_bad(self.proxy)
                await client.disconnect()
        raise RuntimeError(f"[{self.name}] не удалось подключиться: {last_error}")

    async def reconnect(self) -> None:
        """Переподключение через следующий прокси (после сетевой ошибки)."""
        self.pool.mark_bad(self.proxy)
        if self.client:
            await self.client.disconnect()
        await self.connect()

    async def disconnect(self) -> None:
        if self.client:
            await self.client.disconnect()


# ---------------------------------------------------------------------------
# Fragment
# ---------------------------------------------------------------------------
@dataclass
class FragmentInfo:
    state: str            # auction | sale | available | sold | taken | not_listed | unknown
    price_ton: str = ""

    @property
    def is_buyable(self) -> bool:
        """Можно ли этот ник купить/выиграть на Fragment прямо сейчас."""
        return self.state in ("auction", "sale", "available")

    def describe(self) -> str:
        names = {
            "auction": "аукцион", "sale": "продажа", "available": "можно начать аукцион",
            "sold": "продан", "taken": "занят", "not_listed": "нет на Fragment",
            "unknown": "статус не распознан",
        }
        text = names.get(self.state, self.state)
        return f"{text}, {self.price_ton} TON" if self.price_ton else text


class FragmentClient:
    """Парсер публичной страницы https://fragment.com/username/<name>."""

    BASE_URL = "https://fragment.com/username/"
    HEADERS = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
        ),
        "Accept-Language": "en-US,en;q=0.9",
    }
    # <span class="tm-section-header-status tm-status-avail">On auction</span>
    STATUS_RE = re.compile(r'tm-section-header-status[^"]*"[^>]*>\s*([^<]+?)\s*<', re.I)
    # Первая цена в TON на странице: <div class="table-cell-value tm-value icon-before icon-ton">1,234</div>
    PRICE_RE = re.compile(r'icon-ton"[^>]*>\s*([\d][\d,\.]*)\s*<', re.I)
    STATE_MAP = {
        "on auction": "auction",
        "for sale": "sale",
        "available": "available",
        "sold": "sold",
        "taken": "taken",
    }

    def __init__(self, pool: ProxyPool, cfg: Config) -> None:
        self.pool = pool
        self.cfg = cfg

    async def lookup(self, username: str) -> FragmentInfo:
        await asyncio.sleep(random.uniform(self.cfg.fragment_delay_min, self.cfg.fragment_delay_max))

        proxy = self.pool.next() if self.cfg.fragment_proxy else None
        connector = ProxyConnector.from_url(proxy.url()) if proxy else None
        timeout = aiohttp.ClientTimeout(total=20)
        try:
            async with aiohttp.ClientSession(
                connector=connector, timeout=timeout, headers=self.HEADERS
            ) as session:
                async with session.get(self.BASE_URL + username, allow_redirects=True) as resp:
                    html = await resp.text()
                    final_path = resp.url.path
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
            self.pool.mark_bad(proxy)
            raise

        # Если ника нет на Fragment, сайт перенаправляет на поиск (/?query=...).
        if not final_path.startswith("/username/"):
            return FragmentInfo("not_listed")

        match = self.STATUS_RE.search(html)
        if not match:
            return FragmentInfo("unknown")
        state = self.STATE_MAP.get(match.group(1).strip().lower(), "unknown")
        price = self.PRICE_RE.search(html)
        return FragmentInfo(state, price.group(1) if price and state in ("auction", "sale") else "")


# ---------------------------------------------------------------------------
# Человеческий ритм запросов
# ---------------------------------------------------------------------------
class SafePacer:
    """
    Паузы между запросами: 3-6 с перед каждым, «перекур» 1-2 мин каждые 20 запросов,
    не больше max_checks запросов за запуск. sleep подменяется в тестах.
    """

    def __init__(self, cfg: Config, on_status: Callable[[str], None],
                 sleep: Callable[[float], "asyncio.Future"] = asyncio.sleep,
                 rng: Optional[random.Random] = None) -> None:
        self.cfg = cfg
        self.on_status = on_status
        self.sleep = sleep
        self.rng = rng or random.Random()
        self.sent = 0                 # запросов к Telegram за этот запуск
        self.slept = 0.0              # для отчета и тестов

    async def _wait(self, seconds: float, label: str) -> None:
        self.slept += seconds
        if self.sleep is not asyncio.sleep:          # тесты: без реального ожидания
            await self.sleep(seconds)
            return
        end = time.monotonic() + seconds
        while (remaining := end - time.monotonic()) > 0:
            self.on_status(f"{label}: {remaining:4.0f} с")   # обратный отсчет в таблице
            await asyncio.sleep(min(1.0, remaining))

    async def before_request(self) -> None:
        if self.sent >= self.cfg.max_checks_per_run:
            raise RunLimitReached(f"лимит {self.cfg.max_checks_per_run} проверок за запуск")
        if self.sent and self.cfg.break_every and self.sent % self.cfg.break_every == 0:
            await self._wait(self.rng.uniform(self.cfg.break_min, self.cfg.break_max), "перекур")
        elif self.sent:
            await self._wait(self.rng.uniform(self.cfg.delay_min, self.cfg.delay_max), "пауза")
        self.sent += 1


# ---------------------------------------------------------------------------
# Основной чекер
# ---------------------------------------------------------------------------
class UsernameChecker:
    """Объединяет кэш, аккаунты, прокси, задержки и Fragment."""

    def __init__(
        self,
        cfg: Config,
        cache: CheckCache,
        on_status: Callable[[str], None] | None = None,
        fragment: bool | None = None,
    ) -> None:
        self.cfg = cfg
        self.cache = cache
        self.pool = ProxyPool(cfg.proxies)
        self.slots = [AccountSlot(s, cfg, self.pool) for s in cfg.sessions]
        self.fragment_enabled = cfg.fragment_check if fragment is None else fragment
        self.fragment = FragmentClient(self.pool, cfg)
        self.on_status = on_status or (lambda _text: None)
        self.pacer = SafePacer(cfg, self.on_status)
        self.common_words = load_common_words()

    # --- жизненный цикл ----------------------------------------------
    async def start(self) -> None:
        for slot in self.slots:
            await slot.connect()

    async def close(self) -> None:
        for slot in self.slots:
            await slot.disconnect()
        self.cache.close()

    # --- публичный метод ---------------------------------------------
    async def check(self, username: str) -> CheckResult:
        username = username.lower()

        cached = self.cache.get_today(username)
        if cached:
            return cached

        reason = local_stop_reason(username, self.common_words)
        if reason:
            # Стоп-лист: запрос не тратим и в кэш не пишем (это не ответ Telegram).
            return CheckResult(username, Status.TAKEN_LOCAL, reason)

        if len(username) < TELEGRAM_MIN_LEN:
            result = await self._check_short(username)
        else:
            result = await self._check_telegram(username)

        self.cache.save(result)
        return result

    # --- Telegram ----------------------------------------------------
    async def _rpc(self, username: str, request):
        """
        Один запрос к Telegram в человеческом ритме (SafePacer). FloodWait:
        до flood_max_sleep — спим и повторяем, дольше — FloodWaitStop (main.py
        сохраняет результаты и завершает прогон). Сетевые ошибки — переподключение,
        после 3 попыток NetworkFailure. Ошибки RPC пробрасываются вызывающему.
        """
        slot = self.slots[0]          # режим одного аккаунта: без ротации
        network_errors = 0
        while True:
            await self.pacer.before_request()
            self.on_status(f"[{slot.name}] проверяю @{username} ({self.pacer.sent}/"
                           f"{self.cfg.max_checks_per_run})")
            try:
                slot.requests += 1
                return await slot.client(request)
            except errors.FloodWaitError as exc:
                if exc.seconds > self.cfg.flood_max_sleep:
                    raise FloodWaitStop(exc.seconds) from exc
                wait = exc.seconds + self.cfg.flood_extra_sleep
                await self.pacer._wait(wait, f"FloodWait {exc.seconds} с, жду")
                continue
            except errors.RPCError:
                raise
            except (OSError, ConnectionError, asyncio.TimeoutError) as exc:
                network_errors += 1
                if network_errors > 3:
                    raise NetworkFailure(f"сеть: {exc}") from exc
                self.on_status(f"[{slot.name}] ошибка сети, переподключаюсь")
                try:
                    await slot.reconnect()
                except RuntimeError as rexc:
                    raise NetworkFailure(str(rexc)) from rexc

    async def _check_telegram(self, username: str) -> CheckResult:
        """
        Только account.CheckUsernameRequest (легкий запрос):
          True  -> Available, False -> Taken;
          USERNAME_INVALID -> Invalid; USERNAME_PURCHASE_AVAILABLE -> Fragment.
        Кто держит занятый ник (юзер или канал), в массовой проверке не выясняем.
        """
        try:
            free = await self._rpc(username, functions.account.CheckUsernameRequest(username=username))
        except errors.UsernameInvalidError:
            return CheckResult(username, Status.INVALID, "недопустим правилами Telegram")
        except errors.RPCError as exc:
            if _is_purchase_available(exc):
                return await self._fragment_result(username, default_taken=False)
            return CheckResult(username, Status.ERROR, exc.message or type(exc).__name__)
        except NetworkFailure as exc:
            return CheckResult(username, Status.ERROR, str(exc))
        if free:
            return CheckResult(username, Status.AVAILABLE, "свободен")
        if self.fragment_enabled:
            # fragment.com — веб-страница, не запрос к Telegram: аккаунт не нагружает.
            return await self._fragment_result(username, default_taken=True)
        return CheckResult(username, Status.TAKEN, "занят")

    # --- Fragment ----------------------------------------------------
    async def _check_short(self, username: str) -> CheckResult:
        """4-символьные ники обычный API не принимает — смотрим только Fragment."""
        if not self.fragment_enabled:
            return CheckResult(username, Status.INVALID, "короче 5 символов: только через Fragment")
        return await self._fragment_result(username, default_taken=True)

    async def _fragment_result(self, username: str, default_taken: bool,
                               taken_status: Status = Status.TAKEN, owner: str = "") -> CheckResult:
        prefix = f"{owner}, " if owner else ""
        if not self.fragment_enabled:
            status = taken_status if default_taken else Status.FRAGMENT
            return CheckResult(username, status, owner or ("продается на Fragment" if not default_taken else ""))
        self.on_status(f"Fragment: @{username}")
        try:
            info = await self.fragment.lookup(username)
        except Exception as exc:  # noqa: BLE001 — Fragment опционален, не роняем проверку
            status = taken_status if default_taken else Status.FRAGMENT
            return CheckResult(username, status, f"{prefix}Fragment недоступен: {type(exc).__name__}")
        if info.is_buyable:
            return CheckResult(username, Status.FRAGMENT, prefix + info.describe())
        return CheckResult(username, taken_status, f"{prefix}Fragment: {info.describe()}")
