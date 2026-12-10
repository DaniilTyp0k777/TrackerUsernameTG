"""
fragment_stats.py — Fragment Stats: топ-10 проданных ников, цены по категориям,
дорогие корни и зависимость цены от длины.

Запуск:  python fragment_stats.py
Новые выгрузки (*.txt / *.csv) из папки fragment_data/ импортируются автоматически.
"""
from __future__ import annotations

from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from config import load_config
from fragment_data import FragmentDB, format_ton

console = Console()
GOLD = "bold gold1"


def show_stats(top_n: int = 10) -> None:
    cfg = load_config("config.json")
    db = FragmentDB(cfg.db_path, cfg.dictionary_dir)
    try:
        console.print(f"[dim]Fragment: {db.ensure_data(cfg.fragment_data_dir)}[/]")
        df = db.dataframe()
        sold = db.sold()
        auction = df[df["status"] == "auction"]
        console.print(Panel.fit(
            f"Продаж в базе: [bold]{len(sold)}[/]  ·  на аукционе: [bold]{len(auction)}[/]  ·  "
            f"медиана продажи: [bold]{format_ton(sold['price_ton'].median()) if len(sold) else '—'} TON[/]",
            title="Fragment Stats",
        ))

        top = Table(title=f"Топ-{top_n} проданных ников", header_style="bold")
        for col, just in (("#", "right"), ("Username", "left"), ("TON", "right"),
                          ("Категория", "left"), ("Дата", "left")):
            top.add_column(col, justify=just)
        for i, row in enumerate(db.top_sales(top_n).itertuples(index=False), 1):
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


if __name__ == "__main__":
    show_stats()
