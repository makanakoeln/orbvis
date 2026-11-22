"""SSE subscription manager — replaces the WebSocket connection manager.

Each subscriber owns an ``asyncio.Queue`` of pre-formatted SSE messages. The
broadcast loop computes one delta per (board, group) and ``put_nowait``s
into the matching subscriber queues — same fanout pattern as the previous
WebSocket manager, no extra fetch cost per subscriber.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Hashable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from app.connections.base import UNSCOPED, MonitoringScope

if TYPE_CHECKING:
    from app.integrations.checkmk import FolderScope

logger = logging.getLogger(__name__)


@dataclass(eq=False)
class Subscriber:
    # ``scope`` is what the monitoring shows the user, ``viewer`` the user whose
    # board permissions decide which linked boards show (None: all), and
    # ``folder_scope`` the independent SETUP-folder read scope.
    scope: MonitoringScope = UNSCOPED
    viewer: str | None = None
    folder_scope: FolderScope | None = None
    # ``None`` tells the stream to end (server shutdown).
    queue: asyncio.Queue[str | None] = field(default_factory=lambda: asyncio.Queue(maxsize=64))

    def group_key(self, *, by_viewer: bool) -> Hashable:
        """The subscribers that render a board alike share one computation + delta.

        The viewer counts only on a board that shows other boards, whose
        permissions differ from user to user.
        """
        folder_key = self.folder_scope.key if self.folder_scope is not None else None
        return (self.scope, folder_key, self.viewer if by_viewer else None)


class SubscriptionManager:
    def __init__(self) -> None:
        self._subscribers: dict[str, set[Subscriber]] = {}

    def subscribe(
        self,
        board: str,
        scope: MonitoringScope = UNSCOPED,
        *,
        viewer: str | None = None,
        folder_scope: FolderScope | None = None,
    ) -> Subscriber:
        sub = Subscriber(scope=scope, viewer=viewer, folder_scope=folder_scope)
        self._subscribers.setdefault(board, set()).add(sub)
        logger.debug(
            "SSE subscribe board=%s viewer=%s total=%d",
            board,
            viewer,
            len(self._subscribers[board]),
        )
        return sub

    def unsubscribe(self, board: str, sub: Subscriber) -> None:
        subs = self._subscribers.get(board, set())
        subs.discard(sub)
        if not subs:
            self._subscribers.pop(board, None)
        logger.debug("SSE unsubscribe board=%s remaining=%d", board, len(subs))

    def get_subscriber_count(self, board: str) -> int:
        return len(self._subscribers.get(board, ()))

    def get_subscribers_grouped(
        self, board: str, *, by_viewer: bool = False
    ) -> dict[Hashable, list[Subscriber]]:
        # Users with different rendered output (e.g. admin vs see-all guest on a
        # foldertree board) get their own computation + delta stream.
        groups: dict[Hashable, list[Subscriber]] = {}
        for sub in self._subscribers.get(board, ()):
            groups.setdefault(sub.group_key(by_viewer=by_viewer), []).append(sub)
        return groups

    def push(self, board: str, targets: list[Subscriber], message: str) -> None:
        """Put *message* into each target's queue, dropping the slowest if full.

        A full queue means the client is too slow to consume — better to drop
        the oldest pending payload than block the broadcast loop.
        """
        for sub in targets:
            if not _offer(sub, message):
                logger.warning("SSE queue still full after drop for board=%s", board)

    def close_all(self) -> None:
        """End every open stream.

        uvicorn runs the lifespan shutdown only once all connections have closed,
        and an SSE stream never closes on its own, so shutdown would otherwise
        wait for --timeout-graceful-shutdown (or forever without it).
        """
        for subs in self._subscribers.values():
            for sub in subs:
                _offer(sub, None)


def _offer(sub: Subscriber, item: str | None) -> bool:
    try:
        sub.queue.put_nowait(item)
    except asyncio.QueueFull:
        try:
            sub.queue.get_nowait()
        except asyncio.QueueEmpty:
            pass
        try:
            sub.queue.put_nowait(item)
        except asyncio.QueueFull:
            return False
    return True


manager = SubscriptionManager()
