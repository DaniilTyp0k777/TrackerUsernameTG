"""
Аудит: сетевые ошибки без повторных запросов, Fragment, экран Live, построчное
сохранение CSV/истории, pending.txt, пути конфига, P(free) без истории.
Реальных запросов к Telegram нет.
"""
import asyncio
import csv

import pytest
from rich.console import Console
from telethon import errors
from telethon.tl import functions

from checker import (CheckCache, ConnectionLost, FragmentClient, Status, UsernameChecker)
from config import Config, load_config
from live_view import RunView


# ---------------------------------------------------------------------------
# Сеть
# ---------------------------------------------------------------------------
class FlakyClient:
    def __init__(self, fail_times):
        self.fail_times = fail_times
        self.calls = []

    async def __call__(self, req):
        assert isinstance(req, functions.account.CheckUsernameRequest)
        self.calls.append(req.username)
        if self.fail_times > 0:
            self.fail_times -= 1
            raise ConnectionError("reset")
        return False


def _checker(tmp_path, client, **kw):
    cfg = Config(api_id=1, api_hash="x", db_path=str(tmp_path / "c.sqlite3"), fragment_check=False, **kw)
    ch = UsernameChecker(cfg, CheckCache(cfg.db_path))

    async def no_sleep(_s):
        return None

    async def reconnect():
        return None

    ch.pacer.sleep = no_sleep
    ch.slot.client = client
    ch.slot.reconnect = reconnect
    return ch


def test_network_error_is_not_retried(tmp_path):
    client = FlakyClient(fail_times=1)
    ch = _checker(tmp_path, client)
    res = asyncio.run(ch.check("takenone"))
    assert res.status == Status.ERROR                 # ник перепроверится в следующий раз
    assert client.calls == ["takenone"]               # ровно один запрос, без повтора
    assert asyncio.run(ch.check("takentwo")).status == Status.TAKEN


def test_three_network_errors_stop_the_run(tmp_path):
    client = FlakyClient(fail_times=10)
    ch = _checker(tmp_path, client)
    asyncio.run(ch.check("namea1"))
    asyncio.run(ch.check("namea2"))
    with pytest.raises(ConnectionLost):
        asyncio.run(ch.check("namea3"))
    with pytest.raises(ConnectionLost):
        asyncio.run(ch.check("namea4"))
    assert len(client.calls) == 3


# ---------------------------------------------------------------------------
# Fragment
# ---------------------------------------------------------------------------
PAGES = {
    "auction": '<span class="tm-section-header-status tm-status-avail">On auction</span>'
               '<div class="table-cell-value tm-value icon-before icon-ton">16,888</div>',
    "sale": '<span class="tm-section-header-status tm-status-avail">For sale</span>'
            '<div class="table-cell-value tm-value icon-before icon-ton">900</div>',
    "available": '<span class="tm-section-header-status tm-status-avail">Available</span>',
    "sold": '<span class="tm-section-header-status tm-status-unavail">Sold</span>'
            '<div class="table-cell-value tm-value icon-before icon-ton">1,069,420</div>',
    "taken": '<span class="tm-section-header-status tm-status-taken">Taken</span>'
             '<div class="table-cell-value tm-value icon-before icon-ton">3</div>',
    "weird": '<span class="tm-section-header-status">Something new</span>',
    "nomarkup": '<html>redesign</html>',
}


def test_fragment_states_parsed_without_guessing():
    parse = FragmentClient.parse_page
    assert (parse(PAGES["auction"], "/username/x").state, parse(PAGES["auction"], "/username/x").price_ton) \
        == ("auction", "16,888")
    assert parse(PAGES["sale"], "/username/x").price_ton == "900"
    assert parse(PAGES["available"], "/username/x").state == "available"
    sold = parse(PAGES["sold"], "/username/x")
    assert sold.state == "sold" and sold.price_ton == "1,069,420" and not sold.is_buyable
    taken = parse(PAGES["taken"], "/username/x")
    assert taken.state == "taken" and taken.price_ton == ""
    assert parse(PAGES["weird"], "/username/x").state == "unknown"
    assert parse(PAGES["nomarkup"], "/username/x").label == "Unknown"
    assert parse(PAGES["auction"], "/").state == "not_listed"     # редирект на поиск


class PurchasableClient:
    async def __call__(self, req):
        raise errors.UsernamePurchaseAvailableError(request=req)


def test_purchasable_is_fragment_never_taken_or_available(tmp_path):
    ch = _checker(tmp_path, PurchasableClient())
    ch.fragment_enabled = True

    class FakeFragment:
        async def lookup(self, _name):
            return FragmentClient.parse_page(PAGES["weird"], "/username/x")

    ch.fragment = FakeFragment()
    res = asyncio.run(ch.check("lotname"))
    assert res.status == Status.FRAGMENT                   # не Taken, хотя страница не распознана
    assert res.fragment_state == "unknown" and "Unknown" in res.detail
    assert res.link == "https://fragment.com/username/lotname"


# ---------------------------------------------------------------------------
# Экран Live
# ---------------------------------------------------------------------------
def _render(view):
    console = Console(record=True, width=140, height=60)
    console.print(view.render())
    return console.export_text()


def test_live_view_keeps_found_names_visible():
    view = RunView(total=150, limit=150)
    view.add("goldfind", "Available", 120.0, 85, "https://t.me/goldfind")
    view.add("lotfind", "Fragment", 30.0, 70, "https://fragment.com/username/lotfind",
             "On auction, ставка от 900 TON", "auction", "900")
    for i in range(140):                                    # много результатов после находок
        view.add(f"taken{i:03d}", "Taken", 5.0, 50, f"https://t.me/taken{i:03d}")
    view.current = "nextone"
    view.pause = lambda: ("перекур", 75.0)
    view.connection = "подключено (main)"
    text = _render(view)
    assert "@goldfind" in text and "@lotfind" in text      # найденные не уехали
    assert "On auction" in text and "900" in text and "fragment.com/username/lotfind" in text
    assert "@nextone" in text and "перекур" in text and "75" in text
    assert "Проверено 142/150" in text
    assert text.count("@taken") <= 8                        # лента ограничена — без прокрутки


def test_live_view_shows_floodwait():
    view = RunView(total=10, limit=150)
    view.flood = "21 ч 0 мин 0 с, до 11.12 12:00:00"
    assert "FloodWait: 21 ч" in _render(view)


# ---------------------------------------------------------------------------
# Сохранение: CSV построчно, pending.txt, история
# ---------------------------------------------------------------------------
def _row(name, status="Pending", p=None):
    from main import Row
    r = Row(name, "evolved", 70, 12.0, "a+b", roots=["a", "b"])
    r.status, r.p_free = status, p
    return r


def test_result_writer_is_incremental_and_skips_pending(tmp_path):
    from main import CSV_HEADER, ResultWriter
    w = ResultWriter(str(tmp_path))
    w.add(_row("firstok", "Available", 0.4))
    # Файл читается ДО закрытия (как после аварии): строка уже на диске.
    lines = list(csv.reader(w.path.open(encoding="utf-8")))
    assert lines[0] == CSV_HEADER and lines[1][0] == "firstok" and lines[1][11] == "0.4"
    w.add(_row("notyet", "Pending"))
    w.add(_row("nomodel", "Taken", None))
    w.close()
    rows = list(csv.reader(w.path.open(encoding="utf-8")))
    assert [r[0] for r in rows[1:]] == ["firstok", "nomodel"]
    assert rows[2][11] == ""                                 # P(free) не выдуман


def test_pending_roundtrip(tmp_path):
    from main import load_pending, save_pending
    path = str(tmp_path / "pending.txt")
    assert save_pending([_row("alphaone"), _row("betatwo"), _row("alphaone")], path) == 2
    assert [c.username for c in load_pending(path)] == ["alphaone", "betatwo"]


# ---------------------------------------------------------------------------
# Доработки по ревью PR #6
# ---------------------------------------------------------------------------
class AuthFloodClient:
    """Имитация TelegramClient: FloodWait на шаге авторизации (connect/is_user_authorized/start)."""

    def __init__(self):
        self.disconnected = False

    async def connect(self):
        return None

    async def is_user_authorized(self):
        raise errors.FloodWaitError(request=None, capture=7200)

    async def disconnect(self):
        self.disconnected = True


def test_floodwait_during_connect_is_saved_and_blocks_next_run(tmp_path, monkeypatch):
    import checker as chk
    client = AuthFloodClient()
    monkeypatch.setattr(chk, "TelegramClient", lambda *a, **k: client)
    cfg = Config(api_id=1, api_hash="x", db_path=str(tmp_path / "c.sqlite3"),
                 sessions=[str(tmp_path / "s")], fragment_check=False)
    ch = UsernameChecker(cfg, CheckCache(cfg.db_path))
    with pytest.raises(chk.FloodWaitStop) as info:
        asyncio.run(ch.start())
    assert info.value.seconds == 7200
    assert client.disconnected                              # соединение закрыто
    with pytest.raises(chk.FloodWaitStop):                  # и этот чекер больше не работает
        asyncio.run(ch.check("anyname"))
    # Следующий запуск: ограничение из SQLite, к Telegram не подключаемся вовсе.
    calls = []
    monkeypatch.setattr(chk, "TelegramClient", lambda *a, **k: calls.append(1))
    ch2 = UsernameChecker(cfg, CheckCache(cfg.db_path))
    with pytest.raises(chk.FloodWaitStop) as again:
        asyncio.run(ch2.start())
    assert 7100 < again.value.seconds <= 7201 and calls == []


def test_floodwait_during_reconnect_is_saved(tmp_path):
    class Fails:
        async def __call__(self, req):
            raise ConnectionError("reset")

    ch = _checker(tmp_path, Fails())

    async def reconnect_flood():
        raise errors.FloodWaitError(request=None, capture=600)

    ch.slot.reconnect = reconnect_flood
    import checker as chk
    with pytest.raises(chk.FloodWaitStop):
        asyncio.run(ch.check("somename"))
    assert ch.cache.flood_remaining() > 590


def test_pending_file_anchored_to_project(tmp_path, monkeypatch):
    from config import PROJECT_ROOT
    from main import load_pending, save_pending
    monkeypatch.chdir(tmp_path)                              # запуск из чужой папки
    cfg = load_config("config.json")
    assert cfg.pending_file == str(PROJECT_ROOT / "pending.txt")
    monkeypatch.setattr(cfg, "pending_file", str(tmp_path / "proj" / "pending.txt"))
    (tmp_path / "proj").mkdir()
    save_pending([_row("gammaone")], cfg.pending_file)
    assert not (tmp_path / "pending.txt").exists()          # не в текущей папке
    assert [c.username for c in load_pending(cfg.pending_file)] == ["gammaone"]


def test_all_found_names_stay_visible_and_logged(tmp_path):
    found = tmp_path / "found.txt"
    view = RunView(total=150, limit=150, found_path=found)
    names = [f"find{i:03d}" for i in range(60)]
    for n in names:
        view.add(n, "Available", 20.0, 70, f"https://t.me/{n}")
    for i in range(20):
        view.add(f"lot{i:02d}x", "Fragment", 9.0, 60, "", "On auction", "auction", f"{100 + i}")
    text = _render(view)
    assert all(f"@{n}" in text for n in names)               # ни одна находка не скрыта
    assert all(f"@lot{i:02d}x" in text for i in range(20))
    assert str(found) in text                                # путь к полному списку на экране
    lines = found.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 80 and lines[0].startswith("Available\t@find000")


def test_final_summary_lists_every_find(capsys):
    import main
    rows = [_row(f"sum{i:03d}", "Available") for i in range(45)] + [_row("lotsum", "Fragment")]
    main.console.width = 200
    main.show_summary(rows, 50.0)
    out = capsys.readouterr().out
    assert all(f"@sum{i:03d}" in out for i in range(45)) and "@lotsum" in out


def test_history_survives_restart(tmp_path):
    from learning import HistoryRecord, NameHistory
    db = tmp_path / "c.sqlite3"
    h = NameHistory(db)
    h.record(HistoryRecord("someone", "evolved", ["some", "one"], "Taken"))
    h.close()
    assert NameHistory(db).training_rows() == [("someone", "evolved", "some+one", "Taken")]


def test_config_paths_anchored_to_project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)                              # запуск из чужой папки
    cfg = load_config("config.json")
    from config import PROJECT_ROOT
    assert cfg.db_path.startswith(str(PROJECT_ROOT))
    assert all(s.startswith(str(PROJECT_ROOT)) for s in cfg.sessions)
    assert not (tmp_path / "data").exists()


def test_no_invented_p_free_without_history():
    from model import Featurizer, FreeModel, Sample
    model = FreeModel(Featurizer(freq=lambda r: 0))
    report = model.fit([Sample("abcde", "evolved", ["abcde"], 0)])
    assert not report.ready
    assert model.predict("abcde", "evolved", ["abcde"]) is None
