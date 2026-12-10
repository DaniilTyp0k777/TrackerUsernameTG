"""
Тесты второй итерации: выгрузки Fragment и черный список, квоты стратегий,
распределение длин, лимит повторов корня, модель P(free), калибровка TON.
"""
import os
import random

import pytest

from fragment_data import FragmentDB
from generator import GenePool, UsernameGenerator
from learning import (EVOLVED_MIN_SHARE, MIN_STRATEGY_SHARE, RARE_MAX_SHARE, NameHistory,
                      QualityConfig, QualityFilter, RootStats, StrategyAllocator, fragment_seeds,
                      weak_strategies)
from model import Featurizer, FreeModel, Sample

SOLD_DUMP = (
    "Top Auctions\nUsername\tValue\tStatus\n"
    "@anime\nanime\n.t.me\n120,000\nSale price\nSold\n7 Feb 2026 at 19:04\n"
    "@devil\ndevil\n.t.me\n90,500\nSale price\nSold\n8 Feb 2026 at 11:53\n"
    "@paybox\npaybox\n.t.me\n3,100\nSale price\nSold\n9 Feb 2026 at 10:00\n"
)
AUCTION_DUMP = (
    "Top Auctions\nUsername\tMinimum bid\tAuction ends in\n"
    "@stake\nstake\n.t.me\n17,733\n ~ $13,392\n3 days\n14 Dec 2026 at 04:21\n"
    "@mywallet\nResale\nmywallet\n.t.me\n18,900\n ~ $14,273\n3 days\n13 Dec 2026 at 15:38\n"
)


# ---------------------------------------------------------------------------
# Выгрузки Fragment -> fragment_sales -> черный список (до генерации и до проверки)
# ---------------------------------------------------------------------------
def test_all_fragment_files_imported_and_blacklisted(tmp_path):
    folder = tmp_path / "fragment_data"
    folder.mkdir()
    # Копия с fragment.com в Windows: CRLF.
    (folder / "AlreadySold.txt").write_bytes(SOLD_DUMP.replace("\n", "\r\n").encode())
    db = FragmentDB(tmp_path / "c.sqlite3")
    db.ensure_data(folder)
    names = set(db.dataframe()["username"])
    assert {"anime", "devil", "paybox"} <= names
    assert not db.is_demo_only()

    # Новый файл в той же папке подхватывается при следующем запуске.
    (folder / "OnAuctionNow.txt").write_text(AUCTION_DUMP, encoding="utf-8")
    report = db.ensure_data(folder)
    assert "OnAuctionNow.txt" in report
    assert {"stake", "mywallet"} <= set(db.dataframe()["username"])

    # Измененный файл импортируется заново (новая продажа @ether).
    extra = "@ether\nether\n.t.me\n5,000\nSale price\nSold\n1 Mar 2026 at 10:00\n"
    (folder / "AlreadySold.txt").write_bytes((SOLD_DUMP + extra).replace("\n", "\r\n").encode())
    os.utime(folder / "AlreadySold.txt", ns=(1, 10**18))
    db.ensure_data(folder)
    assert "ether" in set(db.dataframe()["username"])

    # Черный список: до проверки ...
    history = NameHistory(tmp_path / "c.sqlite3")
    history.sync_fragment(db.dataframe()["username"])
    for name in ["anime", "devil", "stake", "ether", "mywallet"]:
        assert history.skip_reason(name).startswith("черный список"), name

    # ... и до генерации: генератор не выдает ники из черного списка.
    gen = UsernameGenerator(seed=1, min_length=5, max_length=8)
    statuses = history.statuses()
    gen.exclude = {n for n in statuses if history.skip_reason(n, statuses)}
    gen._pools["word"] = ["anime", "devil", "stake", "ether", "lemon"]
    out = {c.username for c in gen.generate(20, {"word": 1.0})}
    assert out == {"lemon"}


def test_relative_data_dir_found_from_project_root(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)               # запуск не из папки проекта
    db = FragmentDB(tmp_path / "c.sqlite3")
    db.ensure_data("fragment_data")
    assert not db.is_demo_only()
    assert {"anime", "devil", "money", "stake", "ether"} <= set(db.dataframe()["username"])


def test_demo_only_is_reported(tmp_path):
    db = FragmentDB(tmp_path / "c.sqlite3")
    msg = db.ensure_data(tmp_path / "nothing_here")
    assert "демо" in msg and db.is_demo_only()


# ---------------------------------------------------------------------------
# Фильтр качества: примеры из отчета
# ---------------------------------------------------------------------------
def test_quality_rejects_reported_garbage(quality):
    for name in ["sethtea", "rapttop", "styxred", "slyopus", "betymir", "llmdog", "apicars",
                 "apicats", "techrapt", "pizzame"]:
        assert quality.reject_reason(name) is not None, name


def test_quality_accepts_brand_compounds(analyzer):
    q = QualityFilter(analyzer.segment, lambda r: analyzer.category.get(r, "other"),
                      sold_names=["paybox", "payme", "checkup", "neobank", "mancity"],
                      split2=analyzer.split2)
    for name in ["paybox", "checkup", "neobank", "sunares", "payme", "mancity", "cashup", "neoswap"]:
        assert q.reject_reason(name) is None, name


def test_seeds_from_fragment_sales(analyzer):
    sold = ["payme", "paybox", "checkup", "neobank", "mancity", "news", "openai", "danbao", "mango"]
    seeds = fragment_seeds(sold, analyzer.parts_of)
    assert set(seeds) == {"payme", "paybox", "checkup", "neobank", "mancity"}


def test_gene_pool_seeds_only_while_small(tmp_path):
    pool = GenePool(tmp_path / "c.sqlite3")
    assert pool.add_seeds([("paybox", 3100), ("neobank", 5000)]) == 2
    assert pool.count() == 2 and pool.prune() == 0        # сиды не вычищаются
    own = [(f"name{i}x", 80, 20, "Available") for i in range(25)]
    pool.add_many(own)
    pool.add_seeds([("payme", 1000)])                     # своих >= 20 -> сиды убираются
    assert pool.seed_count() == 0


# ---------------------------------------------------------------------------
# Партия: лимит повторов корня/окончания, распределение длин, квоты стратегий
# ---------------------------------------------------------------------------
class Item:
    def __init__(self, name, kind, roots):
        self.name, self.kind, self.roots = name, kind, roots


def _pool(seed=0, n=600):
    """Синтетические кандидаты: разные длины, корни и стратегии."""
    rng = random.Random(seed)
    kinds = ["evolved"] * 5 + ["themed", "market", "rare", "word"]
    items = []
    for i in range(n):
        length = rng.choice([5, 6, 6, 7, 7, 8, 8, 9, 10])
        name = (f"n{i:04d}" + "z" * 20)[:length]          # уникальное имя нужной длины
        roots = [f"h{rng.randrange(120)}", f"t{rng.randrange(60)}"]
        items.append(Item(name, rng.choice(kinds), roots))
    return items


def _select(q, items, top, quotas, target=None):
    return q.select_batch(items, top, quotas, roots_of=lambda x: x.roots, name_of=lambda x: x.name,
                          kind_of=lambda x: x.kind, length_target=target)


@pytest.fixture
def plain_quality():
    return QualityFilter(lambda s: ([s], 1.0), lambda r: "rare" if r.startswith("h1") else "english",
                         config=QualityConfig())


def test_root_repeat_limit_is_two_by_default(plain_quality):
    assert QualityConfig().max_root_repeats == 2
    items = [Item(f"crypto{s}", "evolved", ["crypto", s]) for s in
             ("lord", "wave", "gold", "king", "star")] + [Item("aetherlord", "evolved", ["aether", "lord"])]
    chosen, skipped = _select(plain_quality, items, 10, {"evolved": 1.0})
    assert sum(x.roots[0] == "crypto" for x in chosen) == 2
    assert skipped["повтор корня"] == 3


def test_suffix_repeat_limit_three(plain_quality):
    items = [Item(f"name{i}lord", "evolved", [f"r{i}", "lord"]) for i in range(6)]
    plain_quality.cfg = QualityConfig(max_root_repeats=10, max_suffix_repeats=3)
    chosen, _ = _select(plain_quality, items, 10, {"evolved": 1.0})
    assert len(chosen) == 3


def test_length_distribution_matches_target(plain_quality):
    target = {5: 0.15, 6: 0.30, 7: 0.30, 8: 0.25}
    chosen, _ = _select(plain_quality, _pool(), 100,
                        {"evolved": 0.5, "themed": 0.15, "market": 0.15, "rare": 0.1, "word": 0.1},
                        target)
    assert len(chosen) == 100
    lengths = {n: sum(len(x.name) == n for x in chosen) for n in (5, 6, 7, 8)}
    assert lengths == {5: 15, 6: 30, 7: 30, 8: 25}
    assert max(lengths.values()) <= 40


def test_no_length_above_forty_percent_when_supply_is_skewed(plain_quality):
    items = [Item(f"n{i:04d}zz", "evolved", [f"a{i}", f"b{i}"]) for i in range(300)]       # все длины 7
    items += [Item(f"m{i:03d}zzzz", "evolved", [f"c{i}", f"d{i}"]) for i in range(300)]    # все длины 8
    chosen, _ = _select(plain_quality, items, 50, {"evolved": 1.0}, {7: 0.5, 8: 0.5})
    assert max(sum(len(x.name) == n for x in chosen) for n in (7, 8)) <= 20


def test_strategy_quotas_in_batch(plain_quality):
    quotas = StrategyAllocator({"evolved": .45, "themed": .15, "market": .15, "rare": .12,
                                "word": .13}).mix(None, pool_size=10)
    chosen, _ = _select(plain_quality, _pool(1), 100, quotas, {5: .15, 6: .3, 7: .3, 8: .25})
    kinds = {k: sum(x.kind == k for x in chosen) for k in quotas}
    assert kinds["evolved"] >= 40
    assert all(kinds[k] >= 10 for k in ("themed", "market", "rare", "word"))
    rare_names = sum(plain_quality.has_rare_root(x.roots) for x in chosen)
    assert rare_names <= 15


def test_allocator_floors_and_caps():
    base = {"evolved": 0.45, "themed": 0.15, "market": 0.15, "rare": 0.12, "word": 0.13}
    # rare очень успешна по истории — все равно не больше 15%.
    rows = [("rare", "void+lord", "Available")] * 40 + [("word", "wallet", "Taken (User)")] * 120
    rows += [("evolved", "pay+box", "Taken (User)")] * 30
    stats = RootStats.from_history(rows)
    mix = StrategyAllocator(base).mix(stats, pool_size=5, weak=weak_strategies(stats))
    assert abs(sum(mix.values()) - 1) < 1e-3
    assert mix["evolved"] >= EVOLVED_MIN_SHARE - 1e-9
    assert mix["rare"] <= RARE_MAX_SHARE + 1e-9
    assert all(v >= MIN_STRATEGY_SHARE - 1e-9 for v in mix.values())
    assert mix["word"] == pytest.approx(MIN_STRATEGY_SHARE)       # word урезана до минимума


def test_weak_word_strategy_detected_only_after_100_checks():
    few = RootStats.from_history([("word", "wallet", "Taken (User)")] * 99)
    assert weak_strategies(few) == set()
    many = RootStats.from_history([("word", "wallet", "Taken (User)")] * 150
                                  + [("word", "lemon", "Available")] * 3)
    assert weak_strategies(many) == {"word"}                    # 3/153 < 3%
    ok = RootStats.from_history([("word", "wallet", "Taken (User)")] * 95
                                + [("word", "lemon", "Available")] * 5)
    assert weak_strategies(ok) == set()                         # 5% — не урезаем


def test_evolved_floor_ignored_without_gene_pool():
    mix = StrategyAllocator({"evolved": 0.2, "themed": 0.4, "market": 0.4}).mix(None, pool_size=0)
    assert mix["evolved"] < EVOLVED_MIN_SHARE


# ---------------------------------------------------------------------------
# Модель P(free)
# ---------------------------------------------------------------------------
def _synthetic_samples(n=400, seed=3):
    """Корни free* почти всегда свободны, taken* — почти всегда заняты."""
    rng = random.Random(seed)
    samples = []
    for i in range(n):
        free = rng.random() < 0.3
        root = f"free{rng.randrange(15)}" if free else f"taken{rng.randrange(15)}"
        label = int(free) if rng.random() < 0.9 else int(not free)
        tail = rng.choice(["lord", "wave", "bank", "up"])
        samples.append(Sample(f"{root}{tail}{i}", "evolved", [root, tail], label))
    return samples


def _featurizer():
    return Featurizer(freq=lambda r: 3, segment=lambda n: [n])


def test_free_model_beats_baseline_on_holdout():
    model = FreeModel(_featurizer())
    report = model.fit(_synthetic_samples())
    assert report.ready
    assert report.n_test >= 90
    assert report.auc > 0.8
    assert report.accuracy > report.baseline
    assert model.predict("free3lordx", "evolved", ["free3", "lord"]) > \
        model.predict("taken3lordx", "evolved", ["taken3", "lord"])
    assert "hold-out" in report.text()


def test_free_model_falls_back_without_data():
    model = FreeModel(_featurizer(), fallback=lambda n, k, r: 0.42)
    report = model.fit(_synthetic_samples(n=20))
    assert not report.ready and "мало данных" in report.note
    assert model.predict("anyname", "evolved", ["any"]) == 0.42


# ---------------------------------------------------------------------------
# Оценка TON: калибровка по квантилям, значения разбегаются
# ---------------------------------------------------------------------------
def test_ton_values_spread_and_breakdown(tmp_path):
    from valuation import Valuator

    db = FragmentDB(tmp_path / "c.sqlite3")
    db.ensure_data("fragment_data")
    val = Valuator(db)
    names = ["cashkit", "goldway", "seafund", "newsbay", "artlabs", "codemix", "techowl", "gamebay",
             "coinjet", "bankink", "moonzen", "datapen", "playfit", "zenpool", "giftmap", "icecore",
             "hotlogs", "sunpath"]
    values = [val.estimate(n).value_ton for n in names]
    assert len(set(values)) >= 14                 # раньше 14 из 18 стоили ровно 24 TON
    assert max(values) / min(values) >= 3
    br = val.estimate("cashkit").breakdown()
    assert "база" in br and "корни" in br


def test_length_target_question_validation():
    from main import length_target

    parse = length_target(5, 10)
    assert parse("5:15,6:30,7:30,8:25") == {5: 0.15, 6: 0.30, 7: 0.30, 8: 0.25}
    for bad in ["5:50,6:50", "5:15,6:30", "4:15,6:30,7:30,8:25", "5-15"]:
        with pytest.raises(ValueError):
            parse(bad)


def test_rare_cap_holds_when_all_bounds_bind():
    from learning import constrained_shares

    raw = {"evolved": 0.1, "themed": 0.01, "market": 0.01, "rare": 50.0, "word": 0.01}
    floors = {"evolved": 0.4, "themed": 0.1, "market": 0.1, "rare": 0.1, "word": 0.1}
    caps = {"rare": 0.15}
    mix = constrained_shares(raw, floors, caps)
    assert abs(sum(mix.values()) - 1) < 1e-3
    assert mix["rare"] <= 0.15 + 1e-9
    assert all(mix[k] >= floors[k] - 1e-9 for k in floors)
