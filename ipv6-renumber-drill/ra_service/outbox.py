"""RA 发件箱：演示"切换前生成但尚未发送的 RA，切换后按新规则发送"。

普通流程下 RA 随终端请求即时生成、即时发送；此外提供 outbox 接口：
可以先按当前状态生成一份 RA 暂存（不发送、不产生寿命承诺、不申请上游
保留确认），切换发生后再 flush —— flush 时不发送暂存的旧字节，而是走
与即时发送完全相同的管线（按当前权威状态渲染 -> 逐路由上游保留确认 ->
按确认封顶 -> 实发记账），保证任何实发 RA 都遵守切换后的规则且不超出
上游已确认的保留期限。
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Optional

from .state import RenumberState

if TYPE_CHECKING:
    from .app import RAService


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
        service: "RAService",
        clock: Optional[callable] = None,
    ) -> None:
        self._state = state
        self._service = service
        # 动态取值而非在默认参数里绑定：测试打桩 time.monotonic 后仍走桩时钟
        self._clock = clock if clock is not None else time.monotonic
        self._items: list[OutboxItem] = []

    def stage(self) -> OutboxItem:
        """按当前状态生成 RA 并暂存（不发送、不更新寿命承诺、不申请确认）。"""
        now = self._clock()
        item = OutboxItem(
            id=uuid.uuid4().hex[:12],
            created_at=now,
            phase_at_creation=self._state.phase,
            note="暂存时仅记录生成意图与当时阶段，RA 字节在 flush 时重新渲染",
        )
        self._items.append(item)
        return item

    async def flush(self) -> list[dict]:
        """发送全部暂存项；切换后暂存的 RA 按当前阶段规则重新渲染。"""
        results = []
        while self._items:
            item = self._items.pop(0)
            now = self._clock()
            # 与终端即时索取走同一管线：上游确认 -> 封顶 -> 渲染 -> 实发记账
            payload = await self._service.send_ra(trigger="outbox-flush")
            # 实发可能刚好跨过旧前缀到期时刻，推进撤旧判定
            self._state.tick_expiry(now)
            results.append(
                {
                    "outbox_id": item.id,
                    "created_phase": item.phase_at_creation,
                    "sent_phase": self._state.phase,
                    "resent_with_current_rules": item.phase_at_creation
                    != self._state.phase,
                    "ra_hex": payload["ra_hex"],
                    "advertised_views": payload["advertised_views"],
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
