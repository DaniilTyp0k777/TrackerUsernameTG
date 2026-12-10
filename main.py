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

from rich.console import Console
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from analyzer import Analyzer, breakdown_text
from config import Config, load_config
from fragment_data import FragmentDB, format_ton
from generator import MIN_LENGTH, Candidate, GenePool, UsernameGenerator
from live_view import RunView, pause_of, requests_of
from learning import (DEFAULT_LENGTH_TARGET, HistoryRecord, NameHistory, QualityConfig,
                      QualityFilter, RootStats, StrategyAllocator, fragment_seeds,
                      prefilter_invalid, weak_strategies)
from model import ModelReport, build_model
from valuation import Valuator
from wordlists import RARE_CATEGORIES

console = Console()

STATUS_STYLE = {
    "Pending": "dim",
    "Checking": "bold cyan",
    "Available": "bold green",
    "Fragment": "bold magenta",
    "Taken": "red",
    "Taken (User)": "red",          # реальный конкурент
    "Taken (Channel)": "yellow",    # висит на канале/группе
    "Taken (Local)": "dim red",     # стоп-лист: запрос к Telegram не тратили
    "Reserved": "dim yellow",       # резерв Telegram
    "Invalid": "dim yellow",
    "Error": "bold yellow",
}
GOLD = "bold gold1"          # ник дороже cfg.gold_threshold (по умолчанию 50 TON)
MAX_LENGTH = 32              # предел Telegram
PENDING_FILE = "pending.txt"  # имя файла для сообщений; путь — cfg.pending_file (от папки проекта)
PENDING_MAX = 2000
POOL_MIN_SCORE = 70          # порог скора для генофонда (вместе с порогом стоимости из вопросов)
CANDIDATE_FACTOR = 5         # кандидатов после фильтров — в 5 раз больше партии
MAX_GEN_ROUNDS = 6           # сколько раз догенерировать, если кандидатов не хватает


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
    max_root_repeats: int = 2      # один корень — не больше N раз в партии
    learning: bool = True          # учитывать историю проверок
    reset_history: bool = False    # стереть историю перед запуском
    length_target: dict[int, float] = field(default_factory=lambda: dict(DEFAULT_LENGTH_TARGET))
    use_model: bool = True         # ранжировать по P(free) x стоимость (модель на истории)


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
    p_free: Optional[float] = None  # P(free) из model.py; None — модель не обучена (мало истории)
    fragment_state: str = ""       # On auction / For sale / ... (checker.FragmentInfo)
    fragment_price: str = ""
    value_breakdown: str = ""      # разбивка оценки TON: база x слова x тема x корни ...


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


def length_target(min_len: int, max_len: int) -> Callable[[str], dict[int, float]]:
    """
    «5:15,6:30,7:30,8:25» -> {5: 0.15, 6: 0.30, 7: 0.30, 8: 0.25}. Сумма — 100,
    одна длина — не больше 40%, длины — в пределах min_len..max_len.
    """
    def parse(raw: str) -> dict[int, float]:
        out: dict[int, float] = {}
        for part in raw.replace(" ", "").split(","):
            m = re.fullmatch(r"(\d+):(\d+(?:\.\d+)?)", part)
            if not m:
                raise ValueError("формат: длина:процент через запятую, например 5:15,6:30,7:30,8:25")
            n, share = int(m.group(1)), float(m.group(2))
            if not min_len <= n <= max_len:
                raise ValueError(f"длина {n} вне диапазона {min_len}-{max_len}")
            if share > 40:
                raise ValueError(f"длина {n}: {share:g}% — больше 40% на одну длину нельзя")
            out[n] = share / 100
        if abs(sum(out.values()) - 1.0) > 0.011:
            raise ValueError(f"сумма процентов {sum(out.values()) * 100:g}, а нужна 100")
        return out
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
    max_root_repeats = ask("Максимум повторов одного корня в партии", "2", int_in(1, 50))
    learning = ask("Режим обучения (учитывать историю проверок)?", "+", yes_no, "+ да / - нет")
    reset_history = ask("Сбросить историю проверок?", "-", yes_no,
                        "+ стереть черный список и статистику / - оставить")
    default_target = {n: v for n, v in DEFAULT_LENGTH_TARGET.items() if min_len <= n <= max_len}
    if abs(sum(default_target.values()) - 1.0) > 0.011:
        # Диапазон длин не совпадает с целевым по умолчанию — делим поровну (но <= 40%).
        lengths = list(range(min_len, max_len + 1))[:8]
        default_target = {n: round(100 / len(lengths)) / 100 for n in lengths}
    default_text = ",".join(f"{n}:{round(v * 100)}" for n, v in default_target.items())
    targets = ask("Распределение длин в партии, %", default_text, length_target(min_len, max_len),
                  "длина:процент, одна длина <= 40%")
    use_model = ask("Ранжировать по модели P(free) и показать ее точность (hold-out)?", "+", yes_no,
                    "+ да / - по скору")
    return RunParams(count, top_check, min_score, min_len, max_len, short_share,
                     seed, check_fragment, dry_run, min_value, max_root_repeats,
                     learning, reset_history, targets, use_model)


# ---------------------------------------------------------------------------
# Генерация, анализ, отбор
# ---------------------------------------------------------------------------
def load_pending(path: str) -> list[Candidate]:
    """Кандидаты, которые не успели проверить в прошлый раз (username,kind)."""
    file = Path(path)
    if not file.exists():
        return []
    out = []
    for line in file.read_text(encoding="utf-8").splitlines():
        name, _, kind = line.strip().partition(",")
        if name and not name.startswith("#"):
            out.append(Candidate(name.lower(), kind or "pending"))
    return out


def save_pending(rows: list[Row], path: str) -> int:
    """Сохраняет непроверенные ники (лучшие первыми); файл перезаписывается каждый запуск."""
    seen: set[str] = set()
    lines = []
    for r in rows:
        if r.username not in seen:
            seen.add(r.username)
            lines.append(f"{r.username},{r.kind}")
    lines = lines[:PENDING_MAX]
    Path(path).write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    return len(lines)


def rank_key(r: Row) -> tuple:
    """
    Ранжирование: ожидаемая стоимость P(free) x оценка в TON; без модели (P(free)
    не рассчитан) — по скору ликвидности и стоимости.
    """
    if r.p_free is None:
        return (0, -r.score, -r.value, r.username)
    return (0, -r.p_free * r.value, -r.score, r.username)


def build_rows(params: RunParams, cfg: Config, db: FragmentDB, analyzer: Analyzer,
               pool: GenePool, history: NameHistory) -> tuple[list[Row], Counter, ModelReport, list[Row]]:
    """
    Генерация (x5 от партии) -> отсев до Telegram (черный список, предфильтр Invalid,
    фильтр качества, порог скора) -> ранжирование по P(free) x стоимость -> партия
    с квотами стратегий и длин. Возвращает (партия, отсев по причинам, отчет модели).
    """
    stats = RootStats.from_history(history.checked()) if params.learning else None
    weak = weak_strategies(stats)
    qfilter = QualityFilter(
        segment=analyzer.segment,
        category=lambda r: analyzer.category.get(r, "other"),
        sold_names=db.sold()["username"],
        config=QualityConfig(max_root_repeats=params.max_root_repeats),
        split2=analyzer.split2,
    )

    gen = UsernameGenerator(
        dictionary_dir=cfg.dictionary_dir,
        seed=params.seed,
        min_length=params.min_len,
        max_length=max(params.length_target or {params.max_len: 1}),   # длиннее целевых — не нужны
        patterns=db.get_top_patterns().root_weights(),
    )
    parents = pool.top(60)
    gen.set_gene_pool(parents, segmenter=lambda n: analyzer.parts_of(re.sub(r"[^a-z]", "", n)))
    analyzer.set_corpus([name for name, _ in parents])
    gen.set_banality(analyzer.is_banal_root)
    cfgq = qfilter.cfg
    gen.set_feedback(
        root_weight=stats.root_weight if stats else None,
        suffix_weight=(lambda s: stats.template_weight(f"suf:{s}")) if stats else None,
        banned_prefixes=tuple(p for p in cfgq.banal_prefixes if f"pre:{p}" not in qfilter.allowed_templates),
        banned_suffixes=tuple(s for s in cfgq.banal_suffixes if f"suf:{s}" not in qfilter.allowed_templates),
    )
    # Черный список (проданные и аукционные на Fragment, занятые, Invalid) — генератор
    # их даже не выдает; skip_reason ниже — вторая линия защиты.
    statuses = history.statuses()
    gen.exclude = {n for n in statuses if history.skip_reason(n, statuses)}
    gen.length_target = params.length_target
    mix = StrategyAllocator(UsernameGenerator.LEARNING_MIX).mix(stats, pool_size=len(parents), weak=weak)

    dropped: Counter = Counter()
    rows: list[Row] = []
    seen: set[str] = set()
    candidates_total = 0

    def consume(candidates) -> None:
        nonlocal candidates_total
        candidates_total += len(candidates)
        for c in candidates:
            if c.username in seen:
                continue
            seen.add(c.username)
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
            rows.append(Row(c.username, c.kind, a.score, a.value_ton, a.report, a.hint,
                            roots=qfilter.roots(c.username), breakdown=breakdown_text(a.parts),
                            value_breakdown=a.value_breakdown))

    # Модель P(free): обучается на name_history + Fragment. Мало истории -> P(free)
    # не рассчитывается (None), а не подставляется одно и то же число всем никам.
    if params.use_model:
        with console.status("Обучаю модель P(free) на истории проверок..."):
            model = build_model(history, db, analyzer, qfilter)
        report = model.report
        predict = model.predict if report.ready else None
    else:
        report = ModelReport(False, note="выключена в настройках")
        predict = None

    def select() -> tuple[list[Row], Counter]:
        if predict is not None:
            for r in rows:
                if r.p_free is None:
                    r.p_free = round(predict(r.username, r.kind, r.roots), 4)
        rows.sort(key=rank_key)
        return qfilter.select_batch(rows, params.top_check, mix, roots_of=lambda r: r.roots,
                                    name_of=lambda r: r.username, kind_of=lambda r: r.kind,
                                    length_target=params.length_target)

    # Непроверенные с прошлого запуска участвуют в ранжировании наравне с новыми.
    pending = load_pending(cfg.pending_file)
    if pending:
        consume(pending)
        console.print(f"[dim]{cfg.pending_file}: {len(pending)} ников с прошлого запуска[/]")

    need = CANDIDATE_FACTOR * params.top_check
    with console.status(f"Генерирую ников (генофонд: {pool.count()} особей)..."):
        consume(gen.generate(params.count, mix))
        # Догенерация: кандидатов после фильтров — в 5 раз больше партии, у каждой
        # стратегии — в 5 раз больше ее квоты, и партия должна заполниться целиком
        # (лимиты повторов корня и длин съедают часть кандидатов).
        for _ in range(MAX_GEN_ROUNDS):
            have = Counter(r.kind for r in rows)
            short = {k: CANDIDATE_FACTOR * math.ceil(v * params.top_check) - have[k] for k, v in mix.items()}
            short = {k: n for k, n in short.items() if n > 0}
            # Длины, которых в партии меньше цели (обычно 5-6 букв): короткие корни
            # быстро упираются в лимит повторов, нужны новые кандидаты именно этой длины.
            batch = select()[0] if len(rows) >= need and not short else []
            lens = Counter(len(r.username) for r in batch)
            off = [n for n, share in params.length_target.items()
                   if lens[n] < round(share * params.top_check) - 1]
            if len(batch) >= params.top_check and not off:
                break
            for kind, n in short.items():
                consume(gen.generate(n * 4, {kind: 1.0}))
            for n in off:
                gen.length_target = {n: 1.0}
                consume(gen.generate(params.count // 2, mix))
            gen.length_target = params.length_target
            if len(rows) < need or len(batch) < params.top_check:
                consume(gen.generate(params.count, mix))
        top, skipped = select()
    dropped.update(skipped)
    dropped = +dropped   # без нулевых счетчиков

    kinds = Counter(r.kind for r in top)
    lengths = Counter(len(r.username) for r in top)
    weak_note = f"  [yellow](урезаны до минимума: {', '.join(sorted(weak))})[/]" if weak else ""
    console.print(Panel.fit(
        f"Сгенерировано: [bold]{candidates_total}[/]  ·  кандидатов после фильтров: [bold]{len(rows)}[/] "
        f"(x{len(rows) / max(1, params.top_check):.1f} от партии)  ·  "
        f"в проверку: [bold green]{len(top)}[/]  ·  "
        f"[{GOLD}]дороже {cfg.gold_threshold:g} TON: {sum(r.value > cfg.gold_threshold for r in top)}[/]\n"
        "Квоты стратегий: " + ", ".join(f"{k} {v:.0%}" for k, v in mix.items()) + weak_note + "\n"
        "В партии: " + ", ".join(f"{k} {kinds[k]}" for k in mix) + "  ·  длины: "
        + ", ".join(f"{n}: {lengths[n] / max(1, len(top)):.0%}" for n in sorted(lengths)) + "\n"
        + report.text() + ("" if stats else "  [dim](обучение выключено)[/]"),
        title="Результат генерации",
    ))
    chosen = {id(r) for r in top}
    rest = [r for r in rows if id(r) not in chosen]     # уже отсортированы: лучшие первыми
    return top, dropped, report, rest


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
    if r.p_free is not None:
        text = f"{text} · P(free) {r.p_free:.0%}"
    if r.value_breakdown:
        text = f"{text} · TON: {r.value_breakdown}"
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


CSV_HEADER = ["username", "score", "value_ton", "status", "analysis", "fragment_hint", "kind",
              "link", "detail", "roots", "breakdown", "p_free", "value_breakdown"]


def csv_row(r: Row) -> list:
    return [r.username, r.score, r.value, r.status, r.analysis, r.hint, r.kind, r.link,
            r.detail, "+".join(r.roots), r.breakdown, "" if r.p_free is None else r.p_free,
            r.value_breakdown]


class ResultWriter:
    """
    Пишет CSV построчно — сразу после каждой проверки (flush), поэтому при
    FloodWait, обрыве сети, Ctrl+C или закрытом окне проверенное не теряется.
    Pending (непроверенные) в CSV не пишутся — они уходят в pending.txt.
    """

    def __init__(self, results_dir: str) -> None:
        folder = Path(results_dir)
        folder.mkdir(parents=True, exist_ok=True)
        self.path = folder / f"results_{datetime.now():%Y-%m-%d_%H%M%S}.csv"
        self._fh = self.path.open("w", newline="", encoding="utf-8")
        self._writer = csv.writer(self._fh)
        # Прежние колонки на прежних местах; новые (detail, roots, breakdown) — в конце.
        self._writer.writerow(CSV_HEADER)
        self._fh.flush()
        self.count = 0

    def add(self, r: Row) -> None:
        if r.status in ("Pending", "Checking"):
            return
        self._writer.writerow(csv_row(r))
        self._fh.flush()
        self.count += 1

    def close(self) -> None:
        if not self._fh.closed:
            self._fh.close()


def save_results(rows: list[Row], results_dir: str) -> Path:
    writer = ResultWriter(results_dir)
    for r in rows:
        writer.add(r)
    writer.close()
    return writer.path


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
async def run_checks(rows: list[Row], params: RunParams, cfg: Config, db: FragmentDB,
                     history: NameHistory, writer: ResultWriter) -> Optional[str]:
    """
    Последовательная проверка партии. Каждый результат СРАЗУ пишется в name_history
    и CSV. Возвращает причину остановки (FloodWait / сеть / лимит / Ctrl+C) или None.
    Запросы к Telegram — только в checker.py (один аккаунт, CheckUsername, SafePacer).
    """
    # Импорт здесь, чтобы dry-run работал даже без telethon.
    from checker import CheckCache, ConnectionLost, FloodWaitStop, RunLimitReached
    from smart_checker import SmartChecker

    cfg.validate()
    view = RunView(total=len(rows), limit=cfg.max_checks_per_run, threshold=cfg.gold_threshold,
                   found_path=writer.path.with_name(writer.path.name.replace("results_", "found_")
                                                    .replace(".csv", ".txt")))
    checker = SmartChecker(
        cfg,
        CheckCache(cfg.db_path),
        on_status=lambda text: setattr(view, "status_line", text),
        fragment=params.check_fragment,
        fragment_db=db,
    )
    view.pause, view.requests = pause_of(checker), requests_of(checker)
    stop: Optional[str] = None
    try:
        # Вход по номеру телефона (первый запуск) — до Live, чтобы ввод кода не мешал экрану.
        console.print("Подключаюсь к Telegram...")
        await checker.start()
        console.print(f"[green]Аккаунт: {checker.slot.name}, прокси в пуле: {len(checker.pool)}[/]")
        with Live(get_renderable=lambda: (_sync_view(view, checker), view.render())[1],
                  console=console, refresh_per_second=4, vertical_overflow="crop"):
            for row in rows:
                view.current = row.username
                row.status = "Checking"
                result = await checker.check(row.username)
                row.status, row.detail = result.status.value, result.detail
                row.link, row.cached = result.link, result.cached
                row.fragment_state = getattr(result, "fragment_state", "")
                row.fragment_price = getattr(result, "fragment_price", "")
                history.record(HistoryRecord(row.username, row.kind, row.roots, row.status,
                                             row.score, row.value, row.detail))
                writer.add(row)
                view.add(row.username, row.status, row.value, row.score, row.link, row.detail,
                         row.fragment_state, row.fragment_price, row.cached)
                if row.status == "Available":
                    asyncio.get_running_loop().run_in_executor(None, beep)
            view.current = ""
    except FloodWaitStop as exc:
        stop = (f"[!] Telegram выдал FloodWait: {exc.text()}. Проверка остановлена, новых запросов "
                "до этого времени не будет (повторный запуск тоже подождет). Это снижает риск "
                "более долгого ограничения, но не гарантирует его отсутствие.")
    except ConnectionLost as exc:
        stop = f"[!] Проверка остановлена: потеряна связь с Telegram ({exc})."
    except RunLimitReached as exc:
        stop = f"{exc} — остальное в {PENDING_FILE}."
    except (KeyboardInterrupt, asyncio.CancelledError):
        stop = "Остановлено вручную — проверенное уже сохранено."
    finally:
        for row in rows:
            if row.status == "Checking":
                row.status = "Pending"      # прерванный ник не считается проверенным
        await checker.close()
    if stop:
        console.print(f"[bold red]{stop}[/]" if stop.startswith("[!]") else f"[yellow]{stop}[/]")
    return stop


def _sync_view(view: RunView, checker) -> None:
    """Состояние подключения и FloodWait — из чекера на каждый кадр."""
    view.connection = checker.connection
    stopped = checker.stopped
    view.flood = stopped.text() if stopped is not None and hasattr(stopped, "text") else ""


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
        status = r.status
        if r.status == "Fragment":
            status = f"Fragment: {r.detail or 'Unknown'}\n{r.link}"
        table.add_row(name_cell(r, threshold), str(r.score), value_cell(r, threshold),
                      status, Text.from_markup(analysis_text(r)), style=STATUS_STYLE[r.status])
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


def show_report(rows: list[Row], dropped: Counter, threshold: float, dry_run: bool,
                model: Optional[ModelReport] = None) -> None:
    """Итог прогона: доля Available по стратегиям, отсев до проверки, точность модели, топ-10."""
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

    if model is not None:
        console.print(f"[bold]Модель[/] {model.text()}")
        checked = [r for r in rows if r.status not in ("Pending", "Checking", "Error")]
        predicted = [r for r in checked if r.p_free is not None]
        if predicted and not dry_run:
            hits = [r for r in predicted if r.status == "Available"]
            avg_p = sum(r.p_free for r in predicted) / len(predicted)
            console.print(f"[dim]В этой партии: предсказано в среднем {avg_p:.0%} свободных, "
                          f"на деле {len(hits) / len(predicted):.0%}[/]")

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
        # Диагностика: какая база и сколько в ней истории (раньше запуск из другой
        # папки молча создавал новую пустую базу -> «0 проверок»).
        rows_hist = history.training_rows()
        free_hist = sum(1 for *_x, st in rows_hist if st == "Available")
        console.print(f"[dim]Конфиг: {cfg.config_source}\nБаза: {Path(cfg.db_path).resolve()} · "
                      f"история: {len(rows_hist)} проверок ({free_hist} свободных)[/]")
        console.print(f"[dim]Fragment: {db.ensure_data(cfg.fragment_data_dir)}[/]")
        if db.is_demo_only():
            console.print(f"[bold red]Нет выгрузок Fragment в папке {db.resolve_dir(cfg.fragment_data_dir)} — "
                          "работаю на демо-базе. Проданные и аукционные ники НЕ попадут в черный список. "
                          "Положи туда AlreadySold.txt / OnAuctionNow.txt (копия страницы fragment.com).[/]")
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
        # Пустой или маленький генофонд -> сиды из реальных продаж Fragment (payme, neobank).
        sold = db.sold()
        prices = dict(zip(sold["username"], sold["price_ton"]))
        seeds = fragment_seeds(prices, analyzer.parts_of,
                               is_rare=lambda r: analyzer.category.get(r, "other") in RARE_CATEGORIES)
        seeded = pool.add_seeds([(n, prices[n]) for n in seeds])
        if seeded:
            console.print(f"[dim]Генофонд: +{seeded} сидов с Fragment ({', '.join(seeds[:6])}...)[/]")

        rows, dropped, model_report, rest = build_rows(params, cfg, db, analyzer, pool, history)
        if not rows:
            console.print("[red]После отсева ничего не осталось — снизь минимальный скор "
                          "или увеличь количество генераций.[/]")
            show_report(rows, dropped, cfg.gold_threshold, True, model_report)
            return

        if params.dry_run:
            show_dry_run(rows, cfg.gold_threshold)
        else:
            # Жесткий лимит за запуск: лучшие по P(free) x стоимость — в проверку,
            # остальные — в pending.txt на следующий раз.
            limit = cfg.max_checks_per_run
            rows.sort(key=rank_key)
            if len(rows) > limit:
                rest = rows[limit:] + rest
                rows = rows[:limit]
                console.print(f"[yellow]Лимит {limit} проверок за запуск: проверю топ-{limit}, "
                              f"остальные — в {PENDING_FILE}.[/]")
            # Сначала pending.txt со ВСЕМИ кандидатами: даже при аварии ничего не потеряется
            # (уже проверенные при следующем запуске отсеет черный список истории).
            save_pending(rows + rest, cfg.pending_file)
            writer = ResultWriter(cfg.results_dir)
            try:
                asyncio.run(run_checks(rows, params, cfg, db, history, writer))
            except ValueError as exc:           # не заполнен api_id / api_hash
                console.print(f"[red]{exc}[/]")
            except KeyboardInterrupt:
                console.print("[yellow]Остановлено вручную — проверенное уже сохранено.[/]")
            except Exception as exc:  # noqa: BLE001 — сохранить состояние важнее, чем упасть
                console.print(f"[red]Ошибка проверки: {type(exc).__name__}: {exc}[/]")
            finally:
                writer.close()
                for row in rows:
                    if row.status == "Checking":
                        row.status = "Pending"
                unchecked = [r for r in rows if r.status == "Pending"]
                saved = save_pending(unchecked + rest, cfg.pending_file)
                console.print(f"[dim]{cfg.pending_file}: {saved} ников на следующий запуск[/]")
            show_summary(rows, cfg.gold_threshold)
            rows = [r for r in rows if r.status != "Pending"]

        # В живом прогоне история и CSV уже записаны построчно во время проверки.
        recorded = 0 if params.dry_run else writer.count
        added = update_gene_pool(pool, rows, params.dry_run, params.min_value)
        path = save_results(rows, cfg.results_dir) if params.dry_run else writer.path
        show_report(rows, dropped, cfg.gold_threshold, params.dry_run, model_report)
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
