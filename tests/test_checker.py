"""Разбор статусов чекера на имитации ответов Telegram (без сети)."""
import asyncio

from telethon import errors
from telethon.tl import functions, types

from checker import CheckCache, Status, UsernameChecker
from config import Config


def _resolved(peer, users=(), chats=()):
    return types.contacts.ResolvedPeer(peer=peer, chats=list(chats), users=list(users))


class FakeClient:
    """ResolveUsername / CheckUsername с заранее заданными ответами."""

    resolve = {
        "someuser": _resolved(types.PeerUser(1), users=[types.User(id=1, bot=False)]),
        "zcashchan": _resolved(types.PeerChannel(3), chats=[types.Channel(
            id=3, title="Z", photo=types.ChatPhotoEmpty(), date=None, megagroup=False)]),
    }
    invalid_on_resolve = {"reservedx", "fraglotx", "badrules", "secretfree"}

    async def __call__(self, req):
        name = req.username
        if isinstance(req, functions.contacts.ResolveUsernameRequest):
            if name in self.invalid_on_resolve:
                raise errors.UsernameInvalidError(request=req)
            if name in self.resolve:
                return self.resolve[name]
            raise errors.UsernameNotOccupiedError(request=req)
        if isinstance(req, functions.account.CheckUsernameRequest):
            if name == "fraglotx":
                raise errors.UsernamePurchaseAvailableError(request=req)
            if name == "badrules":
                raise errors.UsernameInvalidError(request=req)
            return name in ("freenick", "secretfree")
        raise AssertionError(req)


def _checker(tmp_path):
    cfg = Config(api_id=1, api_hash="x", delay_min=0, delay_max=0,
                 db_path=str(tmp_path / "c.sqlite3"), fragment_check=False)
    ch = UsernameChecker(cfg, CheckCache(cfg.db_path))
    for slot in ch.slots:
        slot.client = FakeClient()
    return ch


def test_invalid_is_split_by_reason(tmp_path):
    ch = _checker(tmp_path)
    run = lambda n: asyncio.run(ch.check(n))  # noqa: E731
    assert run("someuser").status == Status.TAKEN_USER
    assert run("zcashchan").status == Status.TAKEN_CHANNEL
    assert run("freenick").status == Status.AVAILABLE
    assert run("reservedx").status == Status.RESERVED      # Resolve: invalid, Check: False
    assert run("fraglotx").status == Status.FRAGMENT       # PURCHASE_AVAILABLE
    assert run("badrules").status == Status.INVALID        # запрещен правилами
    assert run("secretfree").status == Status.AVAILABLE    # Resolve ошибся, Check: свободен
    assert run("reservedx").cached                         # кэш работает как раньше
