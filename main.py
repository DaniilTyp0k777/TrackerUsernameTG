"""
main.py — CLI на rich: меню Smart Generate / Fragment Stats + классический режим.

Примеры:
    python main.py                          # интерактивное меню
    python main.py smart                    # ликвидные ники: генерация -> оценка в TON -> проверка
    python main.py smart --dry-run          # то же без Telegram (только генерация и оценка)
    python main.py stats                    # топ-10 продаж Fragment и цены по категориям
    python main.py import путь/к/файлу.txt  # импорт выгрузки Fragment (txt/csv) в SQLite
    python main.py classic --count 2000     # старый режим (скоринг 0-100)
    python main.py --dry-run                # флаги без команды = классический режим, как раньше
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
from rich.prompt import Confirm, IntPrompt, Prompt
from rich.table import Table
from rich.text import Text

from config import Config, load_config
from fragment_data import FragmentDB, format_ton
from generator import UsernameGenerator
from scorer import UsernameScorer
from valuation import Valuator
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
GOLD = "bold gold1"   # ник дороже cfg.gold_threshold


@dataclass
class Row:
    """Строка итоговой таблицы."""

    username: str
    score: int
    kind: str
    value: float = 0.0        # оценка в TON (valuation.py)
    hint: str = ""            # похожий ник из базы Fragment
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
# База Fragment
# ---------------------------------------------------------------------------
def open_fragment_db(cfg: Config) -> FragmentDB:
    """Открывает fragment_sales; если таблица пуста — импорт из fragment_data/ или демо."""
    db = FragmentDB(cfg.db_path, cfg.dictionary_dir)
    note = db.ensure_data(cfg.fragment_data_dir)
    console.print(f"[dim]Fragment: {note}[/]")
    return db


def username_cell(row: Row, threshold: float) -> Text:
    """@ник — золотым, если оценка выше порога."""
    style = GOLD if row.value > threshold else ""
    return Text(f"@{row.username}" + (" ★" if row.value > threshold else ""), style=style)


def value_cell(row: Row, threshold: float) -> Text:
    return Text(format_ton(row.value), style=GOLD if row.value > threshold else "")


# ---------------------------------------------------------------------------
# Генерация + скоринг
# ---------------------------------------------------------------------------
def pick_top(rows: list[Row], top: int, short_share: float) -> list[Row]:
    """Берет первые `top` строк, ограничивая долю 4-буквенных (они только на Fragment)."""
    max_short = int(top * short_share)
    result: list[Row] = []
    short_taken = 0
    for row in rows:
        if len(row.username) < 5:
            if short_taken >= max_short:
                continue
            short_taken += 1
        result.append(row)
        if len(result) >= top:
            break
    return result


def build_candidates(args: argparse.Namespace, cfg: Config, db: FragmentDB | None) -> list[Row]:
    """Классический режим: скоринг 0-100 (как раньше) + оценка в TON для информации."""
    gen = UsernameGenerator(
        dictionary_dir=cfg.dictionary_dir,
        seed=args.seed,
        min_length=args.min_length,
        max_length=args.max_length,
    )
    scorer = UsernameScorer(flatten(gen.dictionary))
    valuator = Valuator(db, gen.dictionary)

    with console.status(f"Генерирую {args.count} ников..."):
        candidates = gen.generate(args.count)

    rows = [Row(c.username, scorer.score(c.username), c.kind) for c in candidates]
    rows = [r for r in rows if r.score >= args.min_score]          # отсев мусора
    rows.sort(key=lambda r: (-r.score, len(r.username), r.username))
    top = pick_top(rows, args.top, args.short_share)
    for r in top:
        v = valuator.estimate(r.username)
        r.value, r.hint = v.value_ton, (v.comparable.describe() if v.comparable else "")

    console.print(
        Panel.fit(
            f"Сгенерировано: [bold]{len(candidates)}[/]  ·  "
            f"после отсева (score ≥ {args.min_score}): [bold]{len(rows)}[/]  ·  "
            f"в проверку: [bold green]{len(top)}[/]",
            title="TrackerUsernameTG · classic",
        )
    )
    return top


def build_smart_candidates(args: argparse.Namespace, cfg: Config, db: FragmentDB) -> list[Row]:
    """
    Smart Generate: корни дорогих продаж Fragment -> генерация ликвидных ников ->
    оценка в TON -> сортировка по цене (дорогие наверху).
    """
    patterns = db.get_top_patterns()
    gen = UsernameGenerator(
        dictionary_dir=cfg.dictionary_dir,
        seed=args.seed,
        min_length=max(5, args.min_length),   # 4-символьные свободными не бывают
        max_length=args.max_length,
        patterns=patterns.root_weights(),
    )
    scorer = UsernameScorer(flatten(gen.dictionary))
    valuator = Valuator(db, gen.dictionary)

    with console.status(f"Генерирую {args.count} ликвидных ников..."):
        candidates = gen.generate(args.count, UsernameGenerator.SMART_MIX)

    # Ники, которые уже есть в базе Fragment (проданы / на аукционе), свободными не будут.
    known = set(db.dataframe()["username"])
    rows: list[Row] = []
    with console.status(f"Оцениваю {len(candidates)} ников по базе Fragment..."):
        for c in candidates:
            if c.username in known:
                continue
            v = valuator.estimate(c.username)
            if v.value_ton < args.min_value:
                continue
            hint = v.comparable.describe() if v.comparable else ""
            rows.append(Row(c.username, scorer.score(c.username), c.kind, v.value_ton, hint))

    rows.sort(key=lambda r: (-r.value, -r.score, r.username))
    # Одиночные реальные слова стоят дороже всего, но почти всегда заняты —
    # ограничиваем их долю, чтобы не тратить лимит запросов Telegram впустую.
    max_words = int(args.top * args.word_share)
    top: list[Row] = []
    words_taken = 0
    for row in rows:
        if row.kind == "word":
            if words_taken >= max_words:
                continue
            words_taken += 1
        top.append(row)
        if len(top) >= args.top:
            break
    gold = sum(r.value > cfg.gold_threshold for r in top)
    roots = ", ".join(patterns.roots["root"].head(8)) if not patterns.roots.empty else "—"
    console.print(
        Panel.fit(
            f"Корни дорогих продаж: [bold]{roots}[/]\n"
            f"Сгенерировано: [bold]{len(candidates)}[/]  ·  "
            f"оценка ≥ {args.min_value:g} TON: [bold]{len(rows)}[/]  ·  "
            f"в проверку: [bold green]{len(top)}[/]  ·  "
            f"[{GOLD}]дороже {cfg.gold_threshold:g} TON: {gold}[/]",
            title="TrackerUsernameTG · Smart Generate",
        )
    )
    return top


# ---------------------------------------------------------------------------
# Отрисовка таблицы
# ---------------------------------------------------------------------------
def render_table(rows: list[Row], current: int, status_line: str, title: str, threshold: float) -> Group:
    table = Table(title=title, expand=True, header_style="bold")
    table.add_column("Username", no_wrap=True)
    table.add_column("TON", justify="right")
    table.add_column("Score", justify="right")
    table.add_column("Status")
    table.add_column("Link", overflow="fold")

    # Показываем все найденные (Available/Fragment) + «окно» вокруг текущей строки,
    # чтобы таблица помещалась в экран даже на 100+ ников.
    max_rows = max(10, console.size.height - 12)
    highlighted = {i for i, r in enumerate(rows) if r.status in ("Available", "Fragment")}
    window = set(range(max(0, current - max_rows), min(len(rows), current + 4)))
    visible = sorted(highlighted | window)[-max_rows:]

    for i in visible:
        r = rows[i]
        status = r.status + (f" ({r.detail})" if r.detail and r.detail != "свободен" else "")
        if r.cached:
            status += " [кэш]"
        link = Text(r.link, style=f"link {r.link}") if r.link else Text("")
        table.add_row(username_cell(r, threshold), value_cell(r, threshold), str(r.score),
                      status, link, style=STATUS_STYLE.get(r.status, ""))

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


def show_dry_run(rows: list[Row], threshold: float, title: str) -> None:
    table = Table(title=title, header_style="bold")
    table.add_column("Username")
    table.add_column("TON", justify="right")
    table.add_column("Score", justify="right")
    table.add_column("Тип")
    table.add_column("Аналог на Fragment")
    for r in rows:
        table.add_row(username_cell(r, threshold), value_cell(r, threshold), str(r.score), r.kind, r.hint)
    console.print(table)


def save_results(rows: list[Row], results_dir: str) -> Path:
    folder = Path(results_dir)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"results_{datetime.now():%Y-%m-%d_%H%M%S}.csv"
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["username", "value_ton", "score", "kind", "status", "detail", "fragment_hint", "link"])
        for r in rows:
            writer.writerow([r.username, r.value, r.score, r.kind, r.status, r.detail, r.hint, r.link])
    return path


# ---------------------------------------------------------------------------
# Проверка
# ---------------------------------------------------------------------------
async def run_checks(rows: list[Row], args: argparse.Namespace, cfg: Config,
                     db: FragmentDB | None, title: str) -> None:
    # Импорт здесь, чтобы --dry-run работал даже без установленного telethon.
    from checker import CheckCache
    from smart_checker import SmartChecker

    cfg.validate()
    threshold = cfg.gold_threshold

    state = {"status": "", "current": 0}
    checker = SmartChecker(
        cfg,
        CheckCache(cfg.db_path),
        on_status=lambda text: state.__setitem__("status", text),
        fragment=False if args.no_fragment else None,
        fragment_db=db,
    )

    # Подключение (и первый вход по номеру телефона) — ДО Live, чтобы
    # интерактивный ввод кода не конфликтовал с перерисовкой таблицы.
    console.print("Подключаюсь к Telegram...")
    await checker.start()
    console.print(f"[green]Аккаунтов: {len(checker.slots)}, прокси в пуле: {len(checker.pool)}[/]")

    try:
        with Live(
            get_renderable=lambda: render_table(rows, state["current"], state["status"], title, threshold),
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
            summary = Table(title="Найдено (дорогие сверху)", header_style="bold")
            summary.add_column("Username")
            summary.add_column("TON", justify="right")
            summary.add_column("Status")
            summary.add_column("Link")
            for r in sorted(found, key=lambda x: (-x.value, -x.score)):
                summary.add_row(username_cell(r, threshold), value_cell(r, threshold),
                                f"{r.status} {r.detail}".strip(), r.link, style=STATUS_STYLE[r.status])
            console.print(summary)
        console.print(f"Результаты сохранены: [bold]{path}[/]")


def check_or_show(rows: list[Row], args: argparse.Namespace, cfg: Config,
                  db: FragmentDB | None, title: str) -> None:
    if not rows:
        console.print("[red]После отсева ничего не осталось — снизь --min-score / --min-value.[/]")
        return
    if args.dry_run:
        show_dry_run(rows, cfg.gold_threshold, f"{title} (без проверки)")
        return
    try:
        asyncio.run(run_checks(rows, args, cfg, db, f"{title}: проверка {len(rows)} ников"))
    except KeyboardInterrupt:
        pass
    except ValueError as exc:  # ошибки конфига
        console.print(f"[red]{exc}[/]")


# ---------------------------------------------------------------------------
# Команды
# ---------------------------------------------------------------------------
def cmd_smart(args: argparse.Namespace, cfg: Config) -> None:
    db = open_fragment_db(cfg)
    try:
        rows = build_smart_candidates(args, cfg, db)
        check_or_show(rows, args, cfg, db, "Smart Generate")
    finally:
        db.close()


def cmd_classic(args: argparse.Namespace, cfg: Config) -> None:
    db = open_fragment_db(cfg)
    try:
        rows = build_candidates(args, cfg, db)
        check_or_show(rows, args, cfg, db, "Топ по скорингу")
    finally:
        db.close()


def cmd_stats(args: argparse.Namespace, cfg: Config) -> None:
    """Fragment Stats: топ-10 продаж, цены по категориям, дорогие корни и длины."""
    db = open_fragment_db(cfg)
    try:
        df = db.dataframe()
        sold = db.sold()
        auction = df[df["status"] == "auction"]
        console.print(Panel.fit(
            f"Продаж в базе: [bold]{len(sold)}[/]  ·  на аукционе: [bold]{len(auction)}[/]  ·  "
            f"медиана продажи: [bold]{format_ton(sold['price_ton'].median()) if len(sold) else '—'} TON[/]",
            title="Fragment Stats",
        ))

        top = Table(title=f"Топ-{args.top_n} проданных ников", header_style="bold")
        for col, just in (("#", "right"), ("Username", "left"), ("TON", "right"),
                          ("Категория", "left"), ("Дата", "left")):
            top.add_column(col, justify=just)
        for i, row in enumerate(db.top_sales(args.top_n).itertuples(index=False), 1):
            top.add_row(str(i), Text(f"@{row.username}", style=GOLD), format_ton(row.price_ton),
                        row.category, (row.deal_date or "")[:10])
        console.print(top)

        cats = Table(title="Цены по категориям (продажи)", header_style="bold")
        for col in ("Категория", "Продаж", "Средняя", "Медиана", "Максимум"):
            cats.add_column(col, justify="left" if col == "Категория" else "right")
        for row in db.category_stats().itertuples(index=False):
            cats.add_row(row.category, str(row.count), format_ton(row.mean_price),
                         format_ton(row.median_price), format_ton(row.max_price))
        console.print(cats)

        patterns = db.get_top_patterns()
        roots = Table(title=f"Дорогие корни (продажи ≥ {format_ton(patterns.min_price)} TON)",
                      header_style="bold")
        for col in ("Корень", "Продаж", "Медиана", "Максимум", "Примеры"):
            roots.add_column(col, justify="right" if col in ("Продаж", "Медиана", "Максимум") else "left")
        for row in patterns.roots.head(15).itertuples(index=False):
            roots.add_row(row.root, str(row.count), format_ton(row.median_price),
                          format_ton(row.max_price), row.examples)
        console.print(roots)

        lengths = Table(title="Длина ника и цена (все продажи)", header_style="bold")
        for col in ("Длина", "Продаж", "Медиана", "Средняя"):
            lengths.add_column(col, justify="right")
        for row in db.length_stats().itertuples(index=False):
            lengths.add_row(str(row.length), str(row.count), format_ton(row.median_price),
                            format_ton(row.mean_price))
        console.print(lengths)
    finally:
        db.close()


def cmd_import(args: argparse.Namespace, cfg: Config) -> None:
    db = FragmentDB(cfg.db_path, cfg.dictionary_dir)
    try:
        report = db.import_path(args.path)
        for name, n in report.items():
            console.print(f"{name}: [bold]{n}[/] записей")
        console.print(f"[green]Всего в fragment_sales: {db.count()}[/]")
    except FileNotFoundError as exc:
        console.print(f"[red]Файл не найден: {exc}[/]")
    finally:
        db.close()


def interactive_menu(args: argparse.Namespace, cfg: Config) -> None:
    """Меню, если скрипт запущен без команды."""
    while True:
        console.print(Panel.fit(
            "[bold]1[/] Smart Generate — ликвидные ники: генерация, оценка в TON, проверка\n"
            "[bold]2[/] Fragment Stats — топ-10 продаж и цены по категориям\n"
            "[bold]3[/] Импорт данных Fragment (txt/csv)\n"
            "[bold]4[/] Классический режим (скоринг 0-100)\n"
            "[bold]0[/] Выход",
            title="TrackerUsernameTG",
        ))
        choice = Prompt.ask("Выбор", choices=["1", "2", "3", "4", "0"], default="1")
        try:
            if choice == "0":
                return
            if choice in ("1", "4"):
                args.count = IntPrompt.ask("Сколько сгенерировать", default=args.count)
                args.top = IntPrompt.ask("Сколько лучших проверить", default=args.top)
                args.dry_run = not Confirm.ask("Проверять в Telegram?", default=not args.dry_run)
                (cmd_smart if choice == "1" else cmd_classic)(args, cfg)
            elif choice == "2":
                cmd_stats(args, cfg)
            elif choice == "3":
                args.path = Prompt.ask("Путь к файлу или папке", default=cfg.fragment_data_dir)
                cmd_import(args, cfg)
        except KeyboardInterrupt:
            console.print("[yellow]Прервано.[/]")


# ---------------------------------------------------------------------------
def parse_args() -> argparse.Namespace:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--count", type=int, default=1000, help="сколько ников сгенерировать")
    common.add_argument("--top", type=int, default=100, help="сколько лучших отправить на проверку")
    common.add_argument("--min-score", type=int, default=40, help="порог отсева мусора (classic)")
    common.add_argument("--min-value", type=float, default=5.0, help="мин. оценка в TON (smart)")
    common.add_argument("--min-length", type=int, default=4, help="мин. длина (4 = включая Fragment-only)")
    common.add_argument("--max-length", type=int, default=14, help="макс. длина ника")
    common.add_argument("--short-share", type=float, default=0.3, help="макс. доля 4-буквенных в топе")
    common.add_argument("--word-share", type=float, default=0.2,
                        help="макс. доля одиночных словарных слов в топе (smart)")
    common.add_argument("--seed", type=int, default=None, help="seed для воспроизводимой генерации")
    common.add_argument("--config", default="config.json", help="путь к конфигу")
    common.add_argument("--no-fragment", action="store_true", help="не проверять fragment.com")
    common.add_argument("--dry-run", action="store_true", help="без Telegram: только генерация и оценка")
    common.add_argument("--top-n", type=int, default=10, help="сколько продаж показать в stats")

    p = argparse.ArgumentParser(description="Генератор ликвидных юзернеймов Telegram + аналитика Fragment",
                                parents=[common])
    sub = p.add_subparsers(dest="command")
    sub.add_parser("smart", parents=[common], help="Smart Generate: ликвидные ники с оценкой в TON")
    sub.add_parser("stats", parents=[common], help="Fragment Stats: топ продаж и цены по категориям")
    sub.add_parser("classic", parents=[common], help="старый режим со скорингом 0-100")
    imp = sub.add_parser("import", parents=[common], help="импорт выгрузки Fragment в SQLite")
    imp.add_argument("path", help="файл .txt/.csv или папка")
    return p.parse_args()


def main() -> None:
    args = parse_args()
    try:
        cfg = load_config(args.config)
    except (ValueError, OSError) as exc:
        console.print(f"[red]Ошибка конфига: {exc}[/]")
        return

    commands = {"smart": cmd_smart, "stats": cmd_stats, "classic": cmd_classic, "import": cmd_import}
    if args.command:
        commands[args.command](args, cfg)
    elif len(sys.argv) > 1:
        cmd_classic(args, cfg)          # обратная совместимость: python main.py --dry-run
    else:
        interactive_menu(args, cfg)


if __name__ == "__main__":
    main()
