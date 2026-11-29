"""RA 发件箱：演示"切换前生成但尚未发送的 RA，切换后按新规则发送"。

普通流程下 RA 随终端请求即时生成、即时发送；此外提供 outbox 接口：
可以先按当前状态生成一份 RA 暂存（不发送、不产生寿命承诺），
切换发生后再 flush —— flush 时不发送暂存的旧字节，而是按当前
权威状态重新渲染后发送，保证任何实发 RA 都遵守切换后的规则。
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from typing import Callable

from .state import RenumberState


@dataclass
class OutboxItem:
    id: str
    created_at: float
    phase_at_creation: str
    note: str


class RAOutbox:
    def __init__(
        self,
        state: RenumberState,
        renderer: Callable[[float], bytes],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._state = state
        self._renderer = renderer
        self._clock = clock
        self._items: list[OutboxItem] = []

    def stage(self) -> OutboxItem:
        """按当前状态生成 RA 并暂存（不发送、不更新寿命承诺）。"""
        now = self._clock()
        item = OutboxItem(
            id=uuid.uuid4().hex[:12],
            created_at=now,
            phase_at_creation=self._state.phase,
            note="暂存时仅记录生成意图与当时阶段，RA 字节在 flush 时重新渲染",
        )
        self._items.append(item)
        return item

    def flush(self) -> list[dict]:
        """发送全部暂存项；切换后暂存的 RA 按当前阶段规则重新渲染。"""
        results = []
        while self._items:
            item = self._items.pop(0)
            now = self._clock()
            packet = self._renderer(now)  # 关键：按发送时刻的权威状态重渲染
            self._state.on_ra_sent(now)
            # 实发可能刚好跨过旧前缀到期时刻，推进撤旧判定
            self._state.tick_expiry(now)
            results.append(
                {
                    "outbox_id": item.id,
                    "created_phase": item.phase_at_creation,
                    "sent_phase": self._state.phase,
                    "resent_with_current_rules": item.phase_at_creation
                    != self._state.phase,
                    "ra_hex": packet.hex(),
                    "sent_at_mono": now,
                }
            )
        return results

    def list_items(self) -> list[dict]:
        return [
            {
                "id": i.id,
                "created_at": i.created_at,
                "phase_at_creation": i.phase_at_creation,
                "note": i.note,
            }
            for i in self._items
        ]

    def pending_count(self) -> int:
        return len(self._items)
