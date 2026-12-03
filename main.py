"""
main.py — CLI на rich: генерация -> скоринг -> топ -> безопасная проверка.

Примеры:
    python main.py                      # 1000 ников, топ-100, проверка
    python main.py --dry-run            # только генерация и скоринг, без Telegram
    python main.py --count 2000 --top 150 --min-length 5 --no-fragment
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from config import load_config
from generator import UsernameGenerator
from scorer import UsernameScorer
from wordlists import flatten

console = Console()

# Цвет строки в таблице для каждого статуса.
STATUS_STYLE = {
    "Pending": "dim",
    "Checking": "bold cyan",
    "Available": "bold green",
    "Fragment": "bold magenta",
    "Taken": "red",
    "Invalid": "dim yellow",
    "Error": "bold yellow",
}


@dataclass
class Row:
    """Строка итоговой таблицы."""

    username: str
    score: int
    kind: str
    status: str = "Pending"
    detail: str = ""
    link: str = ""
    cached: bool = False


# ---------------------------------------------------------------------------
# Звуковой сигнал
# ---------------------------------------------------------------------------
def beep() -> None:
    """Сигнал о свободном нике: winsound на Windows, системный bell на других ОС."""
    try:
        if sys.platform == "win32":
            import winsound

            winsound.Beep(1200, 200)
            winsound.Beep(1600, 300)
        else:
            sys.stdout.write("\a")
            sys.stdout.flush()
    except Exception:  # noqa: BLE001 — звук не должен ронять скрипт
        pass


# ---------------------------------------------------------------------------
# Генерация + скоринг
# ---------------------------------------------------------------------------
def build_candidates(args: argparse.Namespace, dictionary_dir: str) -> list[Row]:
    gen = UsernameGenerator(
        dictionary_dir=dictionary_dir,
        seed=args.seed,
        min_length=args.min_length,
        max_length=args.max_length,
    )
    scorer = UsernameScorer(flatten(gen.dictionary))

    with console.status(f"Генерирую {args.count} ников..."):
        candidates = gen.generate(args.count)

    rows = [Row(c.username, scorer.score(c.username), c.kind) for c in candidates]
    rows = [r for r in rows if r.score >= args.min_score]          # отсев мусора
    rows.sort(key=lambda r: (-r.score, len(r.username), r.username))

    # Ограничиваем долю 4-буквенных (они только на Fragment), чтобы топ был разнообразным.
    max_short = int(args.top * args.short_share)
    top: list[Row] = []
    short_taken = 0
    for row in rows:
        if len(row.username) < 5:
            if short_taken >= max_short:
                continue
            short_taken += 1
        top.append(row)
        if len(top) >= args.top:
            break

    console.print(
        Panel.fit(
            f"Сгенерировано: [bold]{len(candidates)}[/]  ·  "
            f"после отсева (score ≥ {args.min_score}): [bold]{len(rows)}[/]  ·  "
            f"в проверку: [bold green]{len(top)}[/]",
            title="TrackerUsernameTG",
        )
    )
    return top


# ---------------------------------------------------------------------------
# Отрисовка таблицы
# ---------------------------------------------------------------------------
def render_table(rows: list[Row], current: int, status_line: str, title: str) -> Group:
    table = Table(title=title, expand=True, header_style="bold")
    table.add_column("Username", no_wrap=True)
    table.add_column("Score", justify="right")
    table.add_column("Status", no_wrap=True)
    table.add_column("Link", overflow="fold")

    # Показываем все найденные (Available/Fragment) + «окно» вокруг текущей строки,
    # чтобы таблица помещалась в экран даже на 100+ ников.
    max_rows = max(10, console.size.height - 12)
    highlighted = {i for i, r in enumerate(rows) if r.status in ("Available", "Fragment")}
    window = set(range(max(0, current - max_rows), min(len(rows), current + 4)))
    visible = sorted(highlighted | window)[-max_rows:]

    for i in visible:
        r = rows[i]
        status = r.status + (f" ({r.detail})" if r.detail and r.status != "Available" else "")
        if r.cached:
            status += " [кэш]"
        link = Text(r.link, style=f"link {r.link}") if r.link else Text("")
        table.add_row(f"@{r.username}", str(r.score), status, link, style=STATUS_STYLE.get(r.status, ""))

    done = sum(r.status not in ("Pending", "Checking") for r in rows)
    counts = {s: sum(r.status == s for r in rows) for s in ("Available", "Fragment", "Taken", "Invalid", "Error")}
    footer = Text.assemble(
        (f"Проверено {done}/{len(rows)}  ", "bold"),
        (f"свободно {counts['Available']}  ", "green"),
        (f"Fragment {counts['Fragment']}  ", "magenta"),
        (f"занято {counts['Taken']}  ", "red"),
        (f"invalid {counts['Invalid']}  ", "yellow"),
        (f"ошибок {counts['Error']}   ", "yellow"),
        (status_line, "cyan"),
    )
    return Group(table, footer)


def show_dry_run(rows: list[Row]) -> None:
    table = Table(title="Топ по скорингу (без проверки)", header_style="bold")
    table.add_column("Username")
    table.add_column("Score", justify="right")
    table.add_column("Тип")
    for r in rows:
        table.add_row(f"@{r.username}", str(r.score), r.kind)
    console.print(table)


def save_results(rows: list[Row], results_dir: str) -> Path:
    folder = Path(results_dir)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"results_{datetime.now():%Y-%m-%d_%H%M}.csv"
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["username", "score", "kind", "status", "detail", "link"])
        for r in rows:
            writer.writerow([r.username, r.score, r.kind, r.status, r.detail, r.link])
    return path


# ---------------------------------------------------------------------------
# Проверка
# ---------------------------------------------------------------------------
async def run_checks(rows: list[Row], args: argparse.Namespace) -> None:
    # Импорт здесь, чтобы --dry-run работал даже без установленного telethon.
    from checker import CheckCache, UsernameChecker

    cfg = load_config(args.config)
    cfg.validate()

    state = {"status": "", "current": 0}
    checker = UsernameChecker(
        cfg,
        CheckCache(cfg.db_path),
        on_status=lambda text: state.__setitem__("status", text),
        fragment=False if args.no_fragment else None,
    )

    # Подключение (и первый вход по номеру телефона) — ДО Live, чтобы
    # интерактивный ввод кода не конфликтовал с перерисовкой таблицы.
    console.print("Подключаюсь к Telegram...")
    await checker.start()
    console.print(f"[green]Аккаунтов: {len(checker.slots)}, прокси в пуле: {len(checker.pool)}[/]")

    title = f"Проверка {len(rows)} ников"
    try:
        with Live(
            get_renderable=lambda: render_table(rows, state["current"], state["status"], title),
            console=console,
            refresh_per_second=4,
        ):
            for i, row in enumerate(rows):
                state["current"] = i
                row.status = "Checking"
                result = await checker.check(row.username)
                row.status = result.status.value
                row.detail = result.detail
                row.link = result.link
                row.cached = result.cached
                if result.status.value == "Available":
                    # Свободный ник: зеленая строка + звук (в отдельном потоке,
                    # чтобы winsound не блокировал event loop).
                    asyncio.get_running_loop().run_in_executor(None, beep)
            state["status"] = "Готово"
    except (KeyboardInterrupt, asyncio.CancelledError):
        console.print("[yellow]Остановлено пользователем — сохраняю то, что успели проверить.[/]")
    finally:
        await checker.close()
        path = save_results(rows, cfg.results_dir)
        found = [r for r in rows if r.status in ("Available", "Fragment")]
        if found:
            summary = Table(title="Найдено", header_style="bold")
            summary.add_column("Username")
            summary.add_column("Score", justify="right")
            summary.add_column("Status")
            summary.add_column("Link")
            for r in sorted(found, key=lambda x: -x.score):
                summary.add_row(f"@{r.username}", str(r.score), f"{r.status} {r.detail}".strip(), r.link,
                                style=STATUS_STYLE[r.status])
            console.print(summary)
        console.print(f"Результаты сохранены: [bold]{path}[/]")


# ---------------------------------------------------------------------------
def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Генератор и безопасный чекер юзернеймов Telegram")
    p.add_argument("--count", type=int, default=1000, help="сколько ников сгенерировать")
    p.add_argument("--top", type=int, default=100, help="сколько лучших отправить на проверку")
    p.add_argument("--min-score", type=int, default=40, help="порог отсева мусора")
    p.add_argument("--min-length", type=int, default=4, help="мин. длина (4 = включая Fragment-only)")
    p.add_argument("--max-length", type=int, default=14, help="макс. длина ника")
    p.add_argument("--short-share", type=float, default=0.3, help="макс. доля 4-буквенных в топе")
    p.add_argument("--seed", type=int, default=None, help="seed для воспроизводимой генерации")
    p.add_argument("--config", default="config.json", help="путь к конфигу")
    p.add_argument("--no-fragment", action="store_true", help="не проверять Fragment")
    p.add_argument("--dry-run", action="store_true", help="только генерация и скоринг")
    return p.parse_args()


def main() -> None:
    args = parse_args()
    cfg = load_config(args.config)
    rows = build_candidates(args, cfg.dictionary_dir)
    if not rows:
        console.print("[red]После отсева ничего не осталось — снизь --min-score.[/]")
        return
    if args.dry_run:
        show_dry_run(rows)
        return
    try:
        asyncio.run(run_checks(rows, args))
    except KeyboardInterrupt:
        pass
    except ValueError as exc:  # ошибки конфига
        console.print(f"[red]{exc}[/]")


if __name__ == "__main__":
    main()
