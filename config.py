"""
config.py — загрузка настроек из config.json (+ переопределение через переменные окружения).

Пример — в config.example.json. Секреты (api_id, api_hash, прокси с паролями)
храни только в config.json — он добавлен в .gitignore.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Config:
    # Ключи приложения Telegram: https://my.telegram.org -> API development tools
    api_id: int = 0
    api_hash: str = ""

    # Файлы сессий telethon. Несколько аккаунтов = нагрузка делится между ними.
    sessions: list[str] = field(default_factory=lambda: ["sessions/main"])

    # Пул SOCKS5-прокси: "socks5://user:pass@host:port" или "host:port".
    proxies: list[str] = field(default_factory=list)

    # Случайная пауза между запросами к Telegram (секунды). Проверка идет только
    # легким CheckUsername, поэтому 3-6 с достаточно; «перекуры» ниже добавляют запас.
    delay_min: float = 3.0
    delay_max: float = 6.0
    # Каждые break_every запросов — «перекур» break_min..break_max секунд.
    break_every: int = 20
    break_min: float = 60.0
    break_max: float = 120.0
    # Жесткий лимит запросов к Telegram за один запуск (остальное — в pending.txt).
    max_checks_per_run: int = 150

    # Запас сверх FloodWait, чтобы не попасть в повторный флуд сразу после паузы.
    flood_extra_sleep: int = 10
    # Устарело: теперь ЛЮБОЙ FloodWait останавливает проверку (поле оставлено для совместимости config.json).
    flood_max_sleep: int = 3600

    # Проверять ли Fragment для занятых/коротких ников.
    fragment_check: bool = True
    fragment_delay_min: float = 1.0
    fragment_delay_max: float = 3.0
    fragment_proxy: bool = True   # ходить на fragment.com через тот же пул прокси

    db_path: str = "data/cache.sqlite3"      # кэш проверок + таблица fragment_sales
    results_dir: str = "results"
    dictionary_dir: str = "dictionaries"

    # Исторические данные Fragment (*.txt выгрузки с fragment.com или CSV
    # username,price,status). Импортируются автоматически, если база пуста.
    fragment_data_dir: str = "fragment_data"
    # Ники дороже этого порога (TON) подсвечиваются золотым.
    gold_threshold: float = 50.0
    # Непроверенные кандидаты (проверятся в следующий запуск). Путь — от папки проекта.
    pending_file: str = "pending.txt"
    # Откуда загружен конфиг (заполняет load_config; для диагностики).
    config_source: str = ""

    def validate(self) -> None:
        if not self.api_id or not self.api_hash:
            raise ValueError(
                "Не заданы api_id/api_hash. Заполни config.json "
                "или переменные окружения TG_API_ID и TG_API_HASH."
            )
        if not self.sessions:
            raise ValueError("Список sessions пуст — нужен хотя бы один аккаунт.")
        if self.delay_min < 0 or self.delay_max < self.delay_min:
            raise ValueError("Некорректные delay_min/delay_max.")
        if self.break_min < 0 or self.break_max < self.break_min:
            raise ValueError("Некорректные break_min/break_max.")
        if self.max_checks_per_run < 1:
            raise ValueError("max_checks_per_run должен быть >= 1.")


PROJECT_ROOT = Path(__file__).resolve().parent


def _anchor(value: str, base: Path) -> str:
    p = Path(value)
    return str(p if p.is_absolute() else (base / p))


def load_config(path: str | Path = "config.json") -> Config:
    """Читает JSON-конфиг (если есть) и применяет переменные окружения."""
    data: dict = {}
    file = Path(path)
    if not file.is_absolute() and not file.exists() and (PROJECT_ROOT / file).exists():
        file = PROJECT_ROOT / file        # запуск не из папки проекта
    if file.exists():
        data = json.loads(file.read_text(encoding="utf-8"))

    known = Config.__dataclass_fields__.keys()
    cfg = Config(**{k: v for k, v in data.items() if k in known})

    # Относительные пути считаем от папки config.json (или проекта), а не от текущей
    # папки: иначе запуск из другой папки молча создавал НОВУЮ базу data/cache.sqlite3
    # (пустая история, «0 проверок») и новую сессию Telegram.
    base = file.resolve().parent if file.exists() else PROJECT_ROOT
    cfg.config_source = str(file.resolve()) if file.exists() else "(нет config.json — значения по умолчанию)"
    for name in ("db_path", "results_dir", "dictionary_dir", "fragment_data_dir", "pending_file"):
        setattr(cfg, name, _anchor(getattr(cfg, name), base))
    cfg.sessions = [_anchor(s, base) for s in cfg.sessions]

    # Переменные окружения важнее файла — удобно, чтобы не хранить ключи на диске.
    if os.getenv("TG_API_ID"):
        cfg.api_id = int(os.environ["TG_API_ID"])
    if os.getenv("TG_API_HASH"):
        cfg.api_hash = os.environ["TG_API_HASH"]
    if os.getenv("TG_PROXIES"):
        cfg.proxies = [p.strip() for p in os.environ["TG_PROXIES"].split(",") if p.strip()]

    cfg.api_id = int(cfg.api_id or 0)
    return cfg
