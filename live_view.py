"""
live_view.py — экран проверки для rich Live.

Раньше таблица целиком перерисовывалась «окном» вокруг текущей строки: новые
результаты сдвигали старые, найденные Available/Fragment могли уехать за экран.
Теперь экран фиксированной структуры, высота ограничена (без бесконечной прокрутки):

  1. Статистика (закреплена сверху): проверено, Available, Fragment, Taken, Invalid,
     Reserved, Error, стоп-лист, запросы к Telegram / лимит.
  2. Состояние: текущий ник, пауза/перекур с обратным отсчетом, FloodWait,
     подключение.
  3. Available — ВСЕ найденные за прогон, не исчезают до конца.
  4. Fragment — ник, состояние лота, ставка/цена, ссылка.
  5. Последние проверенные (короткая лента).
"""
from __future__ import annotations

from collections import Counter, deque
from dataclasses import dataclass, field
from typing import Callable, Optional

from rich.console import Group
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

RECENT_SIZE = 8
FOUND_LIMIT = 30          # строк в блоке; остальное — счетчик «+N» (все будут в итоговой таблице)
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

    def add(self, username: str, status: str, value: float, score: int, link: str,
            detail: str = "", fragment_state: str = "", fragment_price: str = "",
            cached: bool = False) -> None:
        self.counts[status] += 1
        item = Found(username, value, score, link, fragment_state, fragment_price, detail)
        if status == "Available":
            self.available.append(item)
        elif status == "Fragment":
            self.fragment.append(item)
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
        shown = self.available[-FOUND_LIMIT:]
        for f in shown:
            gold = f.value > self.threshold
            table.add_row(Text(f"@{f.username}" + (" ★" if gold else ""), style="bold gold1" if gold else "bold green"),
                          f"{f.value:g}", str(f.score), f.link)
        hidden = len(self.available) - len(shown)
        title = f"Available — {len(self.available)}" + (f" (показаны последние {len(shown)})" if hidden else "")
        body = table if self.available else Text("пока нет", style="dim")
        return Panel(body, title=title, border_style="green")

    def _fragment(self) -> Panel:
        table = Table(expand=True, show_edge=False, header_style="bold magenta")
        table.add_column("Username", no_wrap=True)
        table.add_column("Состояние")
        table.add_column("Ставка / цена, TON", justify="right")
        table.add_column("Ссылка", overflow="fold")
        shown = self.fragment[-FOUND_LIMIT:]
        for f in shown:
            table.add_row(f"@{f.username}", _fragment_label(f.state), f.price or "—",
                          f"https://fragment.com/username/{f.username}")
        title = f"Fragment (не бесплатно) — {len(self.fragment)}"
        body = table if self.fragment else Text("пока нет", style="dim")
        return Panel(body, title=title, border_style="magenta")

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
