"""Unit tests for the SSE SubscriptionManager.

Covers subscriber bookkeeping, the group_key collapsing that decides which
subscribers share one delta computation, and the drop-oldest backpressure in
``push`` when a slow client's queue is full.
"""

from __future__ import annotations

import asyncio
import signal
from collections.abc import Callable
from types import FrameType

import pytest

from app import main
from app.connections.base import UNSCOPED, MonitoringScope
from app.core.sse import Subscriber, SubscriptionManager
from app.integrations.checkmk import FolderScope

ALICE = MonitoringScope(auth_user="alice")


class TestSubscribeUnsubscribe:
    def test_subscribe_tracks_and_counts(self) -> None:
        mgr = SubscriptionManager()
        sub = mgr.subscribe("board1", ALICE, viewer="alice")
        assert mgr.get_subscriber_count("board1") == 1
        assert sub.group_key(by_viewer=True) == (ALICE, None, "alice")

    def test_unsubscribe_removes_and_drops_empty_board(self) -> None:
        mgr = SubscriptionManager()
        sub = mgr.subscribe("board1", ALICE)
        mgr.unsubscribe("board1", sub)
        assert mgr.get_subscriber_count("board1") == 0
        # Board key removed entirely once the last subscriber leaves.
        assert "board1" not in mgr._subscribers

    def test_unsubscribe_unknown_is_noop(self) -> None:
        mgr = SubscriptionManager()
        mgr.unsubscribe("ghost", Subscriber())
        assert mgr.get_subscriber_count("ghost") == 0


class TestGroupedSubscribers:
    def test_same_scope_different_folder_scope_split(self) -> None:
        # Foldertree board: admin and a see-all guest share the monitoring scope
        # but render differently, so their folder scopes keep them apart.
        mgr = SubscriptionManager()
        mgr.subscribe("board1", UNSCOPED, folder_scope=FolderScope(see_all=True))
        mgr.subscribe(
            "board1", UNSCOPED, folder_scope=FolderScope(see_all=False, groups=frozenset({"g"}))
        )
        groups = mgr.get_subscribers_grouped("board1")
        assert len(groups) == 2
        assert all(len(v) == 1 for v in groups.values())

    def test_see_all_users_on_other_sites_split(self) -> None:
        mgr = SubscriptionManager()
        mgr.subscribe("board1", MonitoringScope(sites=frozenset({"a"})), viewer="guest")
        mgr.subscribe("board1", MonitoringScope(sites=frozenset({"b"})), viewer="guest")
        mgr.subscribe("board1", MonitoringScope(sites=frozenset({"b"})), viewer="other")
        assert len(mgr.get_subscribers_grouped("board1")) == 2
        # Only a board showing other boards depends on who may view those.
        assert len(mgr.get_subscribers_grouped("board1", by_viewer=True)) == 3

    def test_same_scope_shares_one_group(self) -> None:
        mgr = SubscriptionManager()
        mgr.subscribe("board1", ALICE, viewer="alice")
        mgr.subscribe("board1", ALICE, viewer="alice")
        groups = mgr.get_subscribers_grouped("board1")
        assert [len(v) for v in groups.values()] == [2]

    def test_empty_board_yields_no_groups(self) -> None:
        assert SubscriptionManager().get_subscribers_grouped("none") == {}


class TestPush:
    def test_delivers_message_to_each_target(self) -> None:
        mgr = SubscriptionManager()
        a = mgr.subscribe("board1", MonitoringScope(auth_user="a"))
        b = mgr.subscribe("board1", MonitoringScope(auth_user="b"))
        mgr.push("board1", [a, b], "data: x\n\n")
        assert a.queue.get_nowait() == "data: x\n\n"
        assert b.queue.get_nowait() == "data: x\n\n"

    def test_full_queue_drops_oldest(self) -> None:
        # A slow client whose queue is full must lose the OLDEST payload, not
        # block the broadcast loop, and still receive the newest one.
        sub = Subscriber(queue=asyncio.Queue(maxsize=1))
        sub.queue.put_nowait("old")
        mgr = SubscriptionManager()
        mgr.push("board1", [sub], "new")
        assert sub.queue.get_nowait() == "new"
        assert sub.queue.empty()


class TestCloseAll:
    def test_every_stream_gets_the_end_marker(self) -> None:
        mgr = SubscriptionManager()
        subs = [mgr.subscribe("board1", ALICE), mgr.subscribe("board2", ALICE)]
        mgr.push("board1", [subs[0]], "pending")
        mgr.close_all()
        assert subs[0].queue.get_nowait() == "pending"
        assert subs[0].queue.get_nowait() is None
        assert subs[1].queue.get_nowait() is None

    def test_a_full_queue_still_gets_the_end_marker(self) -> None:
        mgr = SubscriptionManager()
        sub = mgr.subscribe("board1", ALICE)
        while not sub.queue.full():
            sub.queue.put_nowait("x")
        mgr.close_all()
        items = [sub.queue.get_nowait() for _ in range(sub.queue.qsize())]
        assert items[-1] is None


class TestEndStreamsOnExit:
    async def test_signal_closes_streams_then_runs_the_server_handler(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        installed: dict[int, Callable[[int, FrameType | None], None]] = {}
        server_calls: list[int] = []
        monkeypatch.setattr(signal, "getsignal", lambda _sig: lambda s, _f: server_calls.append(s))
        monkeypatch.setattr(signal, "signal", installed.__setitem__)
        closed: list[bool] = []
        monkeypatch.setattr(main.sse_manager, "close_all", lambda: closed.append(True))

        main._end_streams_on_exit()
        installed[signal.SIGTERM](signal.SIGTERM, None)
        await asyncio.sleep(0)

        assert server_calls == [signal.SIGTERM]
        assert closed == [True]

    async def test_leaves_non_callable_handlers_alone(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        installed: list[int] = []
        monkeypatch.setattr(signal, "getsignal", lambda _sig: signal.SIG_DFL)
        monkeypatch.setattr(signal, "signal", lambda sig, _h: installed.append(sig))

        main._end_streams_on_exit()
        assert installed == []
