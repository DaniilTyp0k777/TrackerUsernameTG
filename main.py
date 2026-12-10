"""
main.py — интерактивный CLI: спрашивает параметры в консоли, генерирует ники
(эволюция генофонда + корни дорогих продаж Fragment), оценивает их (analyzer.py,
valuation.py) и проверяет свободные через Telegram API.

Запуск:  python main.py   (аргументы командной строки не нужны)

Статистика Fragment (топ-10 продаж, цены по категориям):  python fragment_stats.py
"""
from __future__ import annotations

import asyncio
import csv
import math
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional, TypeVar

from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from analyzer import Analyzer, breakdown_text
from config import Config, load_config
from fragment_data import FragmentDB, format_ton
from generator import MIN_LENGTH, GenePool, UsernameGenerator
from learning import (HistoryRecord, NameHistory, QualityConfig, QualityFilter, RootStats,
                      StrategyAllocator, prefilter_invalid)
from valuation import Valuator

console = Console()

STATUS_STYLE = {
    "Pending": "dim",
    "Checking": "bold cyan",
    "Available": "bold green",
    "Fragment": "bold magenta",
    "Taken": "red",
    "Taken (User)": "red",          # реальный конкурент
    "Taken (Channel)": "yellow",    # висит на канале/группе
    "Reserved": "dim yellow",       # резерв Telegram
    "Invalid": "dim yellow",
    "Error": "bold yellow",
}
GOLD = "bold gold1"          # ник дороже cfg.gold_threshold (по умолчанию 50 TON)
MAX_LENGTH = 32              # предел Telegram
WORD_SHARE = 0.2             # одиночные словарные слова почти всегда заняты — не больше 20% топа
POOL_MIN_SCORE = 70          # порог скора для генофонда (вместе с порогом стоимости из вопросов)


@dataclass
class RunParams:
    """Ответы пользователя на вопросы при запуске."""

    count: int
    top_check: int
    min_score: Optional[int]       # None = «не важно»
    min_len: int
    max_len: int
    short_share: Optional[float]   # спрашивается, только если min_len < 5
    seed: Optional[int]            # None = случайная генерация
    check_fragment: bool
    dry_run: bool
    min_value: float = 10.0        # порог стоимости (TON) для генофонда
    max_root_repeats: int = 3      # один корень — не больше N раз в партии
    learning: bool = True          # учитывать историю проверок
    reset_history: bool = False    # стереть историю перед запуском


@dataclass
class Row:
    """Строка итоговой таблицы."""

    username: str
    kind: str
    score: int
    value: float
    analysis: str
    hint: str = ""
    status: str = "Pending"
    detail: str = ""
    link: str = ""
    cached: bool = False
    roots: list[str] = field(default_factory=list)
    breakdown: str = ""            # разбивка скора: L15 Lq12 S32 P18 V10 B-25


# ---------------------------------------------------------------------------
# Ввод с валидацией: скрипт не падает на некорректных ответах, а переспрашивает
# ---------------------------------------------------------------------------
T = TypeVar("T")


def ask(question: str, default: str, parse: Callable[[str], T], hint: str = "") -> T:
    """
    Задает вопрос, пустой ответ = default. parse() превращает ответ в значение
    или бросает ValueError с понятным текстом — тогда вопрос повторяется.
    """
    suffix = f" [dim]({hint})[/]" if hint else ""
    while True:
        try:
            raw = console.input(f"[bold cyan]?[/] {question}{suffix} [dim]\\[{default}][/]: ").strip()
        except EOFError:
            raw = ""
        try:
            return parse(raw or default)
        except ValueError as exc:
            console.print(f"  [red]✗ {exc}[/]")


def int_in(lo: int, hi: int) -> Callable[[str], int]:
    def parse(raw: str) -> int:
        if not re.fullmatch(r"-?\d+", raw):
            raise ValueError("нужно целое число")
        value = int(raw)
        if not lo <= value <= hi:
            raise ValueError(f"число должно быть от {lo} до {hi}")
        return value
    return parse


def optional(parse: Callable[[str], T]) -> Callable[[str], Optional[T]]:
    """«-» = значение не задано (None)."""
    return lambda raw: None if raw == "-" else parse(raw)


def yes_no(raw: str) -> bool:
    answers = {"+": True, "да": True, "y": True, "yes": True,
               "-": False, "нет": False, "n": False, "no": False}
    if raw.lower() not in answers:
        raise ValueError("ответь + (да) или - (нет)")
    return answers[raw.lower()]


def float_in(lo: float, hi: float) -> Callable[[str], float]:
    def parse(raw: str) -> float:
        try:
            value = float(raw.replace(",", "."))
        except ValueError:
            raise ValueError("нужно число, например 0.3") from None
        if not lo <= value <= hi:
            raise ValueError(f"число должно быть от {lo} до {hi}")
        return value
    return parse


def ask_params() -> RunParams:
    console.print(Panel.fit("Ответь на вопросы. Enter — значение по умолчанию.",
                            title="TrackerUsernameTG"))
    count = ask("Сколько всего ников сгенерировать?", "1000", int_in(10, 100_000))
    top_check = ask("Сколько лучших отправить на проверку?", str(min(100, count)), int_in(1, count))
    min_score = ask("Минимальный скор (порог отсева мусора)", "40",
                    optional(int_in(0, 100)), "число 0-100 или - если не важно")
    min_len = ask("Минимальная длина", str(MIN_LENGTH), int_in(MIN_LENGTH, MAX_LENGTH),
                  f"не меньше {MIN_LENGTH}: короче Telegram не принимает")
    max_len = ask("Максимальная длина", str(max(10, min_len)), int_in(min_len, MAX_LENGTH))

    short_share = None
    if min_len < 5:
        # С MIN_LENGTH = 5 этот вопрос не задается; оставлен на случай, если минимум снизят.
        short_share = ask("Макс. доля 4-буквенных ников в топе", "0.3", float_in(0, 1))

    seed = ask("Сид для воспроизводимой генерации", "-", optional(int_in(0, 2**31 - 1)),
               "число или - для случайной")
    check_fragment = ask("Проверять Fragment?", "+", yes_no, "+ да / - нет")
    dry_run = ask("Dry-run (не подключаться к Telegram)?", "-", yes_no,
                  "+ только генерация / - проверять через API")
    min_value = ask("Порог стоимости для генофонда, TON", "10", float_in(0, 1_000_000),
                    "свободный ник дешевле этого в генофонд не попадет")
    max_root_repeats = ask("Максимум повторов одного корня в партии", "3", int_in(1, 50))
    learning = ask("Режим обучения (учитывать историю проверок)?", "+", yes_no, "+ да / - нет")
    reset_history = ask("Сбросить историю проверок?", "-", yes_no,
                        "+ стереть черный список и статистику / - оставить")
    return RunParams(count, top_check, min_score, min_len, max_len, short_share,
                     seed, check_fragment, dry_run, min_value, max_root_repeats,
                     learning, reset_history)


# ---------------------------------------------------------------------------
# Генерация, анализ, отбор
# ---------------------------------------------------------------------------
def build_rows(params: RunParams, cfg: Config, db: FragmentDB, analyzer: Analyzer,
               pool: GenePool, history: NameHistory) -> tuple[list[Row], Counter]:
    """
    Генерация -> отсев до Telegram (черный список, предфильтр Invalid, фильтр качества,
    порог скора) -> ранжирование -> выбор партии с ограничениями. Возвращает
    (партия на проверку, счетчик отсева по причинам).
    """
    stats = RootStats.from_history(history.checked()) if params.learning else None
    qfilter = QualityFilter(
        segment=analyzer.segment,
        category=lambda r: analyzer.category.get(r, "other"),
        sold_names=db.sold()["username"],
        config=QualityConfig(max_root_repeats=params.max_root_repeats,
                             max_suffix_repeats=params.max_root_repeats),
    )

    gen = UsernameGenerator(
        dictionary_dir=cfg.dictionary_dir,
        seed=params.seed,
        min_length=params.min_len,
        max_length=params.max_len,
        patterns=db.get_top_patterns().root_weights(),
    )
    parents = pool.top(60)
    # Пустой генофонд -> эволюция стартует с корней дорогих продаж + редких словарей.
    gen.set_gene_pool(parents,
                      segmenter=lambda n: analyzer.segment(re.sub(r"[^a-z]", "", n))[0])
    analyzer.set_corpus([name for name, _ in parents])
    gen.set_banality(analyzer.is_banal_root)
    cfgq = qfilter.cfg
    gen.set_feedback(
        root_weight=stats.root_weight if stats else None,
        suffix_weight=(lambda s: stats.template_weight(f"suf:{s}")) if stats else None,
        banned_prefixes=tuple(p for p in cfgq.banal_prefixes if f"pre:{p}" not in qfilter.allowed_templates),
        banned_suffixes=tuple(s for s in cfgq.banal_suffixes if f"suf:{s}" not in qfilter.allowed_templates),
    )
    mix = StrategyAllocator(UsernameGenerator.LEARNING_MIX).mix(stats)

    with console.status(f"Генерирую {params.count} ников (генофонд: {pool.count()} особей)..."):
        candidates = gen.generate(params.count, mix)

    # Частота корней с учетом свежей пачки: если генератор 30 раз выдал meta+X,
    # корень meta заезжен и такие ники получают штраф.
    analyzer.set_corpus([name for name, _ in parents] + [c.username for c in candidates])

    statuses = history.statuses()
    dropped: Counter = Counter()
    rows: list[Row] = []
    with console.status(f"Анализирую {len(candidates)} ников..."):
        for c in candidates:
            reason = (history.skip_reason(c.username, statuses)
                      or (f"предфильтр Invalid: {r}" if (r := prefilter_invalid(c.username)) else None)
                      or (f"качество: {q}" if (q := qfilter.reject_reason(c.username)) else None))
            if reason:
                dropped[reason.split(" (")[0]] += 1
                continue
            a = analyzer.analyze(c.username)
            if params.min_score is not None and a.score < params.min_score:
                dropped["ниже порога скора"] += 1
                continue
            roots = qfilter.roots(c.username)
            rows.append(Row(c.username, c.kind, a.score, a.value_ton, a.report, a.hint,
                            roots=roots, breakdown=breakdown_text(a.parts)))

    # Ранжирование: скор + бонус/штраф за то, как часто такие корни и шаблоны
    # оказывались свободными (log2 множителя: x2 -> +10, x0.5 -> -10).
    def priority(r: Row) -> float:
        bonus = 10 * math.log2(stats.name_weight(r.roots)) if stats else 0.0
        return r.score + bonus
    rows.sort(key=lambda r: (-priority(r), -r.value, r.username))

    # Одиночные словарные слова почти всегда заняты — не больше WORD_SHARE партии.
    max_words = int(params.top_check * WORD_SHARE)
    words = [r for r in rows if r.kind == "word"]
    rows = [r for r in rows if r.kind != "word" or r in words[:max_words]]
    dropped["лимит одиночных слов"] += len(words) - min(len(words), max_words)

    top, skipped = qfilter.select(rows, params.top_check, roots_of=lambda r: r.roots,
                                  name_of=lambda r: r.username)
    dropped.update(skipped)
    dropped = +dropped   # без нулевых счетчиков

    console.print(Panel.fit(
        f"Сгенерировано: [bold]{len(candidates)}[/]  ·  "
        f"отсеяно до Telegram: [bold]{sum(dropped.values())}[/]  ·  "
        f"в проверку: [bold green]{len(top)}[/]  ·  "
        f"[{GOLD}]дороже {cfg.gold_threshold:g} TON: {sum(r.value > cfg.gold_threshold for r in top)}[/]\n"
        f"Стратегии: " + ", ".join(f"{k} {v:.0%}" for k, v in mix.items())
        + ("" if stats else "  [dim](обучение выключено)[/]"),
        title="Результат генерации",
    ))
    return top, dropped


# ---------------------------------------------------------------------------
# Вывод
# ---------------------------------------------------------------------------
def name_cell(r: Row, threshold: float) -> Text:
    gold = r.value > threshold
    return Text(f"@{r.username}" + (" ★" if gold else ""), style=GOLD if gold else "")


def value_cell(r: Row, threshold: float) -> Text:
    return Text(format_ton(r.value), style=GOLD if r.value > threshold else "")


def analysis_text(r: Row) -> str:
    """Краткий отчет; для свободных ников — еще и похожая продажа на Fragment."""
    text = r.analysis
    if r.status == "Available" and r.detail.startswith("свободен, "):
        text = f"{text} · {r.detail[len('свободен, '):]}"
    elif r.status in ("Invalid", "Reserved") and r.detail:
        text = f"{text} · {r.detail}"          # причина Invalid / резерва
    # Разбивка скора по компонентам — для отладки калибровки.
    return f"{text} [dim]\\[{r.breakdown}][/]" if r.breakdown else text


def show_dry_run(rows: list[Row], threshold: float) -> None:
    table = Table(title=f"Топ-{len(rows)} без проверки (dry-run)", header_style="bold")
    table.add_column("Username", no_wrap=True)
    table.add_column("Score", justify="right")
    table.add_column("Value (TON)", justify="right")
    table.add_column("Analysis", overflow="fold")
    for r in rows:
        table.add_row(name_cell(r, threshold), str(r.score), value_cell(r, threshold),
                      Text.from_markup(analysis_text(r)))
    console.print(table)


def render_table(rows: list[Row], current: int, status_line: str, threshold: float) -> Group:
    table = Table(title=f"Проверка {len(rows)} ников", expand=True, header_style="bold")
    table.add_column("Username", no_wrap=True)
    table.add_column("Score", justify="right")
    table.add_column("Value (TON)", justify="right")
    table.add_column("Status", no_wrap=True)
    table.add_column("Analysis", overflow="fold")

    # Все найденные + «окно» вокруг текущей строки, чтобы таблица влезала в экран.
    max_rows = max(10, console.size.height - 12)
    found = {i for i, r in enumerate(rows) if r.status in ("Available", "Fragment")}
    window = set(range(max(0, current - max_rows), min(len(rows), current + 4)))
    for i in sorted(found | window)[-max_rows:]:
        r = rows[i]
        status = r.status + (" [кэш]" if r.cached else "")
        if r.status == "Fragment" and r.detail:
            status += f" ({r.detail})"
        table.add_row(name_cell(r, threshold), str(r.score), value_cell(r, threshold),
                      status, Text.from_markup(analysis_text(r)), style=STATUS_STYLE.get(r.status, ""))

    done = sum(r.status not in ("Pending", "Checking") for r in rows)
    counts = {s: sum(r.status == s for r in rows)
              for s in ("Available", "Fragment", "Taken", "Taken (User)", "Taken (Channel)",
                        "Reserved", "Invalid")}
    footer = Text.assemble(
        (f"Проверено {done}/{len(rows)}  ", "bold"),
        (f"свободно {counts['Available']}  ", "green"),
        (f"Fragment {counts['Fragment']}  ", "magenta"),
        (f"юзеры {counts['Taken (User)']}  ", "red"),
        (f"каналы {counts['Taken (Channel)']}  ", "yellow"),
        (f"резерв {counts['Reserved']}  invalid {counts['Invalid']}  ", "yellow"),
        (f"прочее {counts['Taken']}   ", "red"),
        (status_line, "cyan"),
    )
    return Group(table, footer)


def save_results(rows: list[Row], results_dir: str) -> Path:
    folder = Path(results_dir)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"results_{datetime.now():%Y-%m-%d_%H%M%S}.csv"
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        # Прежние колонки на прежних местах; новые (detail, roots, breakdown) — в конце.
        writer.writerow(["username", "score", "value_ton", "status", "analysis", "fragment_hint", "kind",
                         "link", "detail", "roots", "breakdown"])
        for r in rows:
            writer.writerow([r.username, r.score, r.value, r.status, r.analysis, r.hint, r.kind, r.link,
                             r.detail, "+".join(r.roots), r.breakdown])
    return path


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
# Проверка в Telegram (кэш, прокси, FloodWait и паузы — в checker.py, без изменений)
# ---------------------------------------------------------------------------
async def run_checks(rows: list[Row], params: RunParams, cfg: Config, db: FragmentDB) -> None:
    # Импорт здесь, чтобы dry-run работал даже без telethon.
    from checker import CheckCache
    from smart_checker import SmartChecker

    cfg.validate()
    state = {"status": "", "current": 0}
    checker = SmartChecker(
        cfg,
        CheckCache(cfg.db_path),
        on_status=lambda text: state.__setitem__("status", text),
        fragment=params.check_fragment,
        fragment_db=db,
    )
    # Вход по номеру телефона (первый запуск) — до Live, чтобы ввод кода не мешал таблице.
    console.print("Подключаюсь к Telegram...")
    await checker.start()
    console.print(f"[green]Аккаунтов: {len(checker.slots)}, прокси в пуле: {len(checker.pool)}[/]")

    try:
        with Live(get_renderable=lambda: render_table(rows, state["current"], state["status"],
                                                      cfg.gold_threshold),
                  console=console, refresh_per_second=4):
            for i, row in enumerate(rows):
                state["current"] = i
                row.status = "Checking"
                result = await checker.check(row.username)
                row.status, row.detail = result.status.value, result.detail
                row.link, row.cached = result.link, result.cached
                if row.status == "Available":
                    asyncio.get_running_loop().run_in_executor(None, beep)
            state["status"] = "Готово"
    except (KeyboardInterrupt, asyncio.CancelledError):
        console.print("[yellow]Остановлено — сохраняю то, что успели проверить.[/]")
    finally:
        await checker.close()


def show_summary(rows: list[Row], threshold: float) -> None:
    found = sorted((r for r in rows if r.status in ("Available", "Fragment")),
                   key=lambda r: (-r.value, -r.score))
    if not found:
        console.print("[yellow]Свободных ников в этой пачке нет.[/]")
        return
    table = Table(title="Найдено (дорогие сверху)", header_style="bold")
    table.add_column("Username", no_wrap=True)
    table.add_column("Score", justify="right")
    table.add_column("Value (TON)", justify="right")
    table.add_column("Status")
    table.add_column("Analysis", overflow="fold")
    for r in found:
        table.add_row(name_cell(r, threshold), str(r.score), value_cell(r, threshold),
                      r.status, Text.from_markup(analysis_text(r)), style=STATUS_STYLE[r.status])
    console.print(table)


def update_gene_pool(pool: GenePool, rows: list[Row], dry_run: bool, min_value: float) -> int:
    """
    Пополняет генофонд: только свободные ники (Available) со скором >= POOL_MIN_SCORE
    и оценкой >= min_value TON. В dry-run статусов нет — пул не меняется.
    """
    if dry_run:
        return 0
    keep = [(r.username, r.score, r.value, r.status) for r in rows
            if r.status == "Available" and r.score >= POOL_MIN_SCORE and r.value >= min_value]
    return pool.add_many(keep)


def record_history(history: NameHistory, rows: list[Row]) -> int:
    """Пишет результат каждой реальной проверки в name_history (основа обучения)."""
    done = 0
    for r in rows:
        if r.status in ("Pending", "Checking"):
            continue
        history.record(HistoryRecord(r.username, r.kind, r.roots, r.status, r.score, r.value, r.detail))
        done += 1
    return done


def show_report(rows: list[Row], dropped: Counter, threshold: float, dry_run: bool) -> None:
    """Итог прогона: доля Available по стратегиям, отсев до проверки, топ-10 находок."""
    table = Table(title="Отчет прогона", header_style="bold")
    table.add_column("Стратегия")
    table.add_column("Проверено", justify="right")
    table.add_column("Свободно", justify="right")
    table.add_column("Доля", justify="right")
    checked = [r for r in rows if r.status not in ("Pending", "Checking")]
    for kind in sorted({r.kind for r in rows}):
        group = [r for r in checked if r.kind == kind]
        free = sum(r.status == "Available" for r in group)
        share = f"{free / len(group):.0%}" if group else "—"
        table.add_row(kind, str(len(group)), str(free), share)
    if not dry_run:
        console.print(table)

    if dropped:
        lines = ", ".join(f"{reason}: {n}" for reason, n in dropped.most_common())
        console.print(Panel.fit(f"Отсеяно до проверки: [bold]{sum(dropped.values())}[/]\n{lines}",
                                title="Сэкономлено запросов к Telegram"))

    found = sorted((r for r in rows if r.status == "Available"), key=lambda r: -r.value)[:10]
    if found:
        top = Table(title="Топ-10 свободных по стоимости", header_style="bold")
        top.add_column("Username", no_wrap=True)
        top.add_column("Value (TON)", justify="right")
        top.add_column("Score", justify="right")
        top.add_column("Стратегия")
        for r in found:
            top.add_row(name_cell(r, threshold), value_cell(r, threshold), str(r.score), r.kind)
        console.print(top)


# ---------------------------------------------------------------------------
def main() -> None:
    try:
        params = ask_params()
    except KeyboardInterrupt:
        console.print("\n[yellow]Отменено.[/]")
        return

    try:
        cfg = load_config("config.json")
    except (ValueError, OSError) as exc:
        console.print(f"[red]Ошибка config.json: {exc}[/]")
        return

    db = FragmentDB(cfg.db_path, cfg.dictionary_dir)
    pool = GenePool(cfg.db_path)
    history = NameHistory(cfg.db_path)
    try:
        console.print(f"[dim]Fragment: {db.ensure_data(cfg.fragment_data_dir)}[/]")
        if params.reset_history:
            history.reset()
            console.print("[yellow]История проверок сброшена.[/]")
        # Проданные и выставленные на Fragment ники — сразу в черный список.
        synced = history.sync_fragment(db.dataframe()["username"])
        if synced:
            console.print(f"[dim]Черный список: +{synced} ников с Fragment[/]")
        valuator = Valuator(db)
        analyzer = Analyzer(db, valuator)
        removed = pool.prune()     # записи старых версий (непроверенные, занятые)
        if removed:
            console.print(f"[dim]Генофонд: убрано {removed} непроверенных/занятых ников[/]")

        rows, dropped = build_rows(params, cfg, db, analyzer, pool, history)
        if not rows:
            console.print("[red]После отсева ничего не осталось — снизь минимальный скор "
                          "или увеличь количество генераций.[/]")
            show_report(rows, dropped, cfg.gold_threshold, True)
            return

        if params.dry_run:
            show_dry_run(rows, cfg.gold_threshold)
        else:
            try:
                asyncio.run(run_checks(rows, params, cfg, db))
            except ValueError as exc:           # не заполнен api_id / api_hash
                console.print(f"[red]{exc}[/]")
                return
            except KeyboardInterrupt:
                pass
            show_summary(rows, cfg.gold_threshold)

        recorded = 0 if params.dry_run else record_history(history, rows)
        added = update_gene_pool(pool, rows, params.dry_run, params.min_value)
        path = save_results(rows, cfg.results_dir)
        show_report(rows, dropped, cfg.gold_threshold, params.dry_run)
        pool_note = "dry-run, без изменений" if params.dry_run else f"+{added}"
        console.print(f"Генофонд: {pool_note} (всего {pool.count()})  ·  история: +{recorded}  ·  "
                      f"результаты: [bold]{path}[/]")
    except KeyboardInterrupt:
        console.print("\n[yellow]Прервано.[/]")
    finally:
        history.close()
        pool.close()
        db.close()


if __name__ == "__main__":
    main()
