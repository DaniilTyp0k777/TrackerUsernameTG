"""
live_view.py — экран проверки для rich Live.

Раньше таблица целиком перерисовывалась «окном» вокруг текущей строки: новые
результаты сдвигали старые, найденные Available/Fragment могли уехать за экран.
Теперь экран фиксированной структуры, высота ограничена (без бесконечной прокрутки):

  1. Статистика (закреплена сверху): проверено, Available, Fragment, Taken, Invalid,
     Reserved, Error, стоп-лист, запросы к Telegram / лимит.
  2. Состояние: текущий ник, пауза/перекур с обратным отсчетом, FloodWait,
     подключение.
  3. Available — ВСЕ найденные за прогон, не исчезают до конца: последние
     FOUND_DETAIL — подробной таблицей, а полный список всегда виден компактной
     строкой «@ник цена · @ник цена · ...». Каждая находка сразу дописывается в
     файл found_<время>.txt (путь — в заголовке блока): его можно открыть в любой
     момент, даже если терминал маленький.
  4. Fragment — ник, состояние лота, ставка/цена, ссылка (так же: таблица + полный список).
  5. Последние проверенные (короткая лента).
"""
from __future__ import annotations

from collections import Counter, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from rich.console import Group
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

RECENT_SIZE = 8
FOUND_DETAIL = 12         # подробных строк в блоке; полный список — компактной строкой ниже
COUNTED = ("Available", "Fragment", "Taken", "Taken (Local)", "Taken (User)", "Taken (Channel)",
           "Invalid", "Reserved", "Error")


@dataclass
class Found:
    username: str
    value: float
    score: int
    link: str
    state: str = ""       # для Fragment: On auction / For sale / ...
    price: str = ""
    detail: str = ""


@dataclass
class RunView:
    """Состояние экрана. Обновляется после каждого результата, рисуется render()."""

    total: int
    limit: int
    threshold: float = 50.0
    current: str = ""
    status_line: str = ""
    connection: str = ""
    flood: str = ""
    requests: Callable[[], int] = lambda: 0
    pause: Callable[[], tuple[str, float]] = lambda: ("", 0.0)
    counts: Counter = field(default_factory=Counter)
    available: list[Found] = field(default_factory=list)
    fragment: list[Found] = field(default_factory=list)
    recent: deque = field(default_factory=lambda: deque(maxlen=RECENT_SIZE))
    found_path: Optional[Path] = None   # файл со ВСЕМИ находками (дописывается сразу)

    def _log_found(self, status: str, item: "Found") -> None:
        if self.found_path is None:
            return
        line = f"{status}\t@{item.username}\t{item.value:g} TON\t{item.state}\t{item.price}\t{item.link}\n"
        with self.found_path.open("a", encoding="utf-8") as fh:
            fh.write(line)

    def add(self, username: str, status: str, value: float, score: int, link: str,
            detail: str = "", fragment_state: str = "", fragment_price: str = "",
            cached: bool = False) -> None:
        self.counts[status] += 1
        item = Found(username, value, score, link, fragment_state, fragment_price, detail)
        if status == "Available":
            self.available.append(item)
            self._log_found(status, item)
        elif status == "Fragment":
            self.fragment.append(item)
            self._log_found(status, item)
        self.recent.appendleft((username, status + (" [кэш]" if cached else ""), detail))

    @property
    def done(self) -> int:
        return sum(self.counts.values())

    # ------------------------------------------------------------------
    def render(self) -> Group:
        return Group(self._stats(), self._state(), self._available(), self._fragment(), self._recent())

    def _stats(self) -> Panel:
        c = self.counts
        taken = c["Taken"] + c["Taken (User)"] + c["Taken (Channel)"]
        text = Text.assemble(
            (f"Проверено {self.done}/{self.total}   ", "bold"),
            (f"Available {c['Available']}   ", "bold green"),
            (f"Fragment {c['Fragment']}   ", "bold magenta"),
            (f"Taken {taken}   ", "red"),
            (f"стоп-лист {c['Taken (Local)']}   ", "dim red"),
            (f"Invalid {c['Invalid']}   Reserved {c['Reserved']}   ", "yellow"),
            (f"Error {c['Error']}   ", "bold yellow"),
            (f"запросов к Telegram {self.requests()}/{self.limit}", "cyan"),
        )
        return Panel(text, title="Статистика", border_style="blue")

    def _state(self) -> Panel:
        label, remaining = self.pause()
        lines = [Text.assemble(("Сейчас: ", "bold"), (f"@{self.current}" if self.current else "—", "cyan"))]
        if label and remaining > 0:
            lines.append(Text(f"{label}: осталось {remaining:4.0f} с", style="yellow"))
        if self.flood:
            lines.append(Text(f"FloodWait: {self.flood}", style="bold red"))
        lines.append(Text(f"Telegram: {self.connection or '—'}", style="dim"))
        if self.status_line:
            lines.append(Text(self.status_line, style="dim"))
        return Panel(Group(*lines), title="Состояние", border_style="blue")

    def _available(self) -> Panel:
        table = Table(expand=True, show_edge=False, header_style="bold green")
        table.add_column("Username", no_wrap=True)
        table.add_column("Value (TON)", justify="right")
        table.add_column("Score", justify="right")
        table.add_column("Ссылка", overflow="fold")
        shown = self.available[-FOUND_DETAIL:]
        for f in shown:
            gold = f.value > self.threshold
            table.add_row(Text(f"@{f.username}" + (" ★" if gold else ""), style="bold gold1" if gold else "bold green"),
                          f"{f.value:g}", str(f.score), f.link)
        if not self.available:
            body = Text("пока нет", style="dim")
        elif len(self.available) > len(shown):
            body = Group(table, self._all_names(self.available, "green"))
        else:
            body = table
        return Panel(body, title=self._title("Available", self.available), border_style="green")

    def _fragment(self) -> Panel:
        table = Table(expand=True, show_edge=False, header_style="bold magenta")
        table.add_column("Username", no_wrap=True)
        table.add_column("Состояние")
        table.add_column("Ставка / цена, TON", justify="right")
        table.add_column("Ссылка", overflow="fold")
        shown = self.fragment[-FOUND_DETAIL:]
        for f in shown:
            table.add_row(f"@{f.username}", _fragment_label(f.state), f.price or "—",
                          f"https://fragment.com/username/{f.username}")
        if not self.fragment:
            body = Text("пока нет", style="dim")
        elif len(self.fragment) > len(shown):
            body = Group(table, self._all_names(self.fragment, "magenta"))
        else:
            body = table
        return Panel(body, title=self._title("Fragment (не бесплатно)", self.fragment), border_style="magenta")

    def _title(self, name: str, items: list) -> str:
        title = f"{name} — {len(items)}"
        if self.found_path is not None:
            title += f" · полный список: {self.found_path}"
        return title

    @staticmethod
    def _all_names(items: list, style: str) -> Text:
        """Все находки одной строкой с переносом: ничего не скрывается."""
        text = Text(f"Все {len(items)}: ", style="bold")
        text.append(" · ".join(f"@{f.username} {f.price or f'{f.value:g}'}" for f in items), style=style)
        return text

    def _recent(self) -> Panel:
        table = Table(expand=True, show_edge=False, show_header=False)
        table.add_column("Username", no_wrap=True)
        table.add_column("Статус", no_wrap=True)
        table.add_column("Детали", overflow="ellipsis", no_wrap=True)
        for name, status, detail in self.recent:
            table.add_row(f"@{name}", status, detail)
        return Panel(table, title=f"Последние {RECENT_SIZE}", border_style="dim")


def _fragment_label(state: str) -> str:
    labels = {"auction": "On auction", "sale": "For sale", "available": "Available (аукцион можно начать)",
              "sold": "Sold", "taken": "Taken", "not_listed": "Not listed"}
    return labels.get(state, "Unknown")


def pause_of(checker) -> Callable[[], tuple[str, float]]:
    """Функция для RunView.pause: текущая пауза SafePacer и остаток в секундах."""
    def get() -> tuple[str, float]:
        pacer = getattr(checker, "pacer", None)
        return (pacer.waiting, pacer.remaining()) if pacer else ("", 0.0)
    return get


def requests_of(checker) -> Callable[[], int]:
    def get() -> int:
        pacer = getattr(checker, "pacer", None)
        return pacer.sent if pacer else 0
    return get


def optional_float(value: Optional[float]) -> str:
    return "" if value is None else f"{value:g}"
