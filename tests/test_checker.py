"""
Безопасный чекер на имитации ответов Telegram (без сети): только CheckUsername,
паузы 3-6 с, «перекур» каждые 20 запросов, лимит 150 за запуск, FloodWait, стоп-лист.
"""
import asyncio

import pytest
from telethon import errors
from telethon.tl import functions

from checker import (CheckCache, FloodWaitStop, RunLimitReached, Status, UsernameChecker,
                     load_common_words, local_stop_reason)
from config import Config


class FakeClient:
    """Отвечает только на CheckUsername; ResolveUsername вызывать нельзя."""

    def __init__(self, flood_on=None, flood_seconds=0):
        self.calls = []
        self.flood_on = flood_on
        self.flood_seconds = flood_seconds

    async def __call__(self, req):
        assert isinstance(req, functions.account.CheckUsernameRequest), type(req).__name__
        name = req.username
        self.calls.append(name)
        if name == self.flood_on:
            self.flood_on = None                      # второй раз — без флуда
            raise errors.FloodWaitError(request=req, capture=self.flood_seconds)
        if name == "fraglotx":
            raise errors.UsernamePurchaseAvailableError(request=req)
        if name == "badrules":
            raise errors.UsernameInvalidError(request=req)
        return name.startswith("free")                # True = свободен


def _checker(tmp_path, **cfg_kw):
    cfg = Config(api_id=1, api_hash="x", db_path=str(tmp_path / "c.sqlite3"),
                 fragment_check=False, **cfg_kw)
    ch = UsernameChecker(cfg, CheckCache(cfg.db_path))
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    ch.pacer.sleep = fake_sleep
    client = FakeClient()
    for slot in ch.slots:
        slot.client = client
    return ch, client, sleeps


def test_only_check_username_and_statuses(tmp_path):
    ch, client, _ = _checker(tmp_path)
    run = lambda n: asyncio.run(ch.check(n))  # noqa: E731
    assert run("freenick").status == Status.AVAILABLE      # True  -> Available
    assert run("takenx").status == Status.TAKEN            # False -> Taken
    assert run("fraglotx").status == Status.FRAGMENT
    assert run("badrules").status == Status.INVALID
    assert run("takenx").cached                            # кэш: второй раз без запроса
    assert client.calls == ["freenick", "takenx", "fraglotx", "badrules"]


def test_human_delays_and_breaks(tmp_path):
    ch, client, sleeps = _checker(tmp_path)
    for i in range(41):
        asyncio.run(ch.check(f"name{i:03d}x"))
    assert len(client.calls) == 41
    assert len(sleeps) == 40                               # перед каждым, кроме первого
    breaks = [s for s in sleeps if s >= 60]
    assert len(breaks) == 2                                # после 20-го и 40-го запроса
    assert all(60 <= s <= 120 for s in breaks)
    assert all(3 <= s <= 6 for s in sleeps if s < 60)


def test_run_limit_150(tmp_path):
    ch, client, _ = _checker(tmp_path)
    for i in range(150):
        asyncio.run(ch.check(f"name{i:03d}x"))
    with pytest.raises(RunLimitReached):
        asyncio.run(ch.check("onemorex"))
    assert len(client.calls) == 150


def test_short_floodwait_is_slept_through(tmp_path):
    ch, client, sleeps = _checker(tmp_path)
    client.flood_on, client.flood_seconds = "freeflood", 300
    assert asyncio.run(ch.check("freeflood")).status == Status.AVAILABLE
    assert 310 in sleeps                                   # 300 + запас 10 с


def test_long_floodwait_stops_the_run(tmp_path):
    ch, client, _ = _checker(tmp_path)
    client.flood_on, client.flood_seconds = "takenx", 21 * 3600
    with pytest.raises(FloodWaitStop) as info:
        asyncio.run(ch.check("takenx"))
    assert info.value.hours == pytest.approx(21)


def test_local_stop_list_saves_requests(tmp_path):
    ch, client, _ = _checker(tmp_path)
    words = load_common_words()
    assert len(words) >= 900 and "music" in words
    for name in ["cryptobot", "adminpay", "supportx", "moderatorz", "music", "world"]:
        res = asyncio.run(ch.check(name))
        assert res.status == Status.TAKEN_LOCAL, name
    assert client.calls == []                              # ни одного запроса
    assert local_stop_reason("aetherlord", words) is None
