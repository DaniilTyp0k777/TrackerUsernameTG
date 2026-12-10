"""Тесты обучающегося цикла: черный список, фильтр качества, повторы корней, веса."""
from learning import (HistoryRecord, NameHistory, QualityConfig, RootStats, StrategyAllocator,
                      prefilter_invalid)


# ---------------------------------------------------------------------------
# Черный список
# ---------------------------------------------------------------------------
def test_blacklist_taken_invalid_and_fragment(tmp_path):
    h = NameHistory(tmp_path / "h.sqlite3")
    for name, status in [("cryptolord", "Taken (User)"), ("voidpunk", "Taken (Channel)"),
                         ("badname", "Invalid"), ("someres", "Reserved"), ("lotname", "Fragment")]:
        h.record(HistoryRecord(name, "rare", ["x"], status))
    for name in ["cryptolord", "voidpunk", "badname", "someres", "lotname"]:
        assert h.skip_reason(name).startswith("черный список")


def test_fragment_sales_are_blacklisted(tmp_path):
    h = NameHistory(tmp_path / "h.sqlite3")
    assert h.sync_fragment(["Hacker", "news"]) == 2
    assert h.sync_fragment(["news"]) == 0          # повторно не добавляет
    assert h.skip_reason("hacker").startswith("черный список")


def test_error_is_retried_and_available_not_rechecked(tmp_path):
    h = NameHistory(tmp_path / "h.sqlite3")
    h.record(HistoryRecord("flakyname", "rare", [], "Error"))
    h.record(HistoryRecord("aetherlord", "rare", ["aether", "lord"], "Available", 80, 60))
    assert h.skip_reason("flakyname") is None
    assert h.skip_reason("aetherlord") == "уже найден ранее"
    assert h.skip_reason("neverseen") is None


def test_reset_clears_history(tmp_path):
    h = NameHistory(tmp_path / "h.sqlite3")
    h.record(HistoryRecord("cryptolord", "market", [], "Taken (User)"))
    h.reset()
    assert h.skip_reason("cryptolord") is None


# ---------------------------------------------------------------------------
# Предфильтр Invalid
# ---------------------------------------------------------------------------
def test_prefilter_invalid():
    assert prefilter_invalid("abcd") is not None              # короче 5
    assert prefilter_invalid("1crypto") is not None           # начинается с цифры
    assert prefilter_invalid("meta__x") is not None           # двойное _
    assert "bot" in prefilter_invalid("metabot")              # только для ботов
    assert "admin" in prefilter_invalid("adminpay")
    assert prefilter_invalid("aetherlord") is None


# ---------------------------------------------------------------------------
# Фильтр качества
# ---------------------------------------------------------------------------
def test_quality_rejects_garbage(quality):
    for name in ["xkrtzab", "h4ckme", "lexymir", "noxymir"]:
        assert quality.reject_reason(name) is not None, name


def test_quality_rejects_short_rare_roots(quality):
    assert quality.reject_reason("noxdoge") == "короткий редкий корень"


def test_quality_accepts_meaningful(quality):
    for name in ["aetherlord", "voidpunk", "wallet", "neobank", "tokenbank"]:
        assert quality.reject_reason(name) is None, name


def test_quality_banal_templates(quality):
    assert "банальный шаблон" in quality.reject_reason("mybank")
    assert "банальный шаблон" in quality.reject_reason("gamehub")
    # X+box разрешен: в продажах Fragment есть paybox.
    assert quality.reject_reason("cashbox") is None


def test_quality_more_than_two_words(quality):
    assert quality.reject_reason("darkmoonwolf") == "больше 2 слов"


# ---------------------------------------------------------------------------
# Ограничение повторов корня, окончания и длины
# ---------------------------------------------------------------------------
def _select(quality, names, top, **cfg):
    quality.cfg = QualityConfig(**cfg)
    return quality.select(names, top, roots_of=quality.roots, name_of=lambda n: n)


def test_root_repeat_limit(quality):
    names = ["cryptolord", "cryptowave", "cryptogold", "cryptoking", "cryptostar", "aetherlord"]
    chosen, skipped = _select(quality, names, 10, max_root_repeats=3, max_suffix_repeats=10,
                              max_length_share=1.0)
    assert sum(n.startswith("crypto") for n in chosen) == 3
    assert "aetherlord" in chosen
    assert skipped["повтор корня"] == 2


def test_suffix_repeat_limit(quality):
    names = ["aetherlord", "voidlord", "neonlord", "ironlord"]
    chosen, skipped = _select(quality, names, 10, max_root_repeats=10, max_suffix_repeats=2,
                              max_length_share=1.0)
    assert len(chosen) == 2 and skipped["повтор окончания"] == 2


def test_length_share_limit(quality):
    names = ["walleta", "storyxx", "tokenxy", "aetherlord", "voidpunk"]  # трое длиной 7
    chosen, skipped = _select(quality, names, 5, max_root_repeats=10, max_suffix_repeats=10,
                              max_length_share=0.4)
    assert sum(len(n) == 7 for n in chosen) == 2
    assert skipped["перебор одной длины"] == 1


# ---------------------------------------------------------------------------
# Веса корней и стратегий
# ---------------------------------------------------------------------------
def _rows():
    rows = []
    # crypto почти всегда занят, aether — часто свободен.
    rows += [("market", "crypto+lord", "Taken (User)")] * 30
    rows += [("rare", "aether+wave", "Available")] * 8 + [("rare", "aether+wave", "Taken (User)")] * 2
    rows += [("word", "wallet", "Taken (Channel)")] * 10
    rows += [("evolved", "neo+bank", "Error")] * 5        # Error не учитывается
    return rows


def test_root_weights_update():
    stats = RootStats.from_history(_rows())
    assert stats.root_weight("crypto") < 1.0
    assert stats.root_weight("aether") > 1.0
    assert stats.root_weight("unseen") == 1.0
    assert "neo" not in stats.roots
    assert stats.template_weight("suf:wave") > stats.template_weight("suf:lord")
    assert stats.name_weight(["aether", "wave"]) > stats.name_weight(["crypto", "lord"])


def test_strategy_allocator_prefers_available_but_explores():
    stats = RootStats.from_history(_rows())
    base = {"evolved": 0.3, "rare": 0.25, "themed": 0.2, "market": 0.15, "word": 0.1}
    mix = StrategyAllocator(base).mix(stats)
    assert abs(sum(mix.values()) - 1.0) < 1e-3
    assert all(v >= 0.1 - 1e-9 for v in mix.values())
    assert mix["rare"] > mix["market"] and mix["rare"] > mix["word"]


def test_strategy_allocator_without_history_keeps_base_order():
    base = {"evolved": 0.3, "rare": 0.25, "themed": 0.2, "market": 0.15, "word": 0.1}
    mix = StrategyAllocator(base).mix(None)
    assert mix["evolved"] > mix["word"]
    assert all(v >= 0.1 - 1e-9 for v in mix.values())
