"""单网段 IPv6 前缀换址状态机（纯逻辑，标准库实现）。

阶段:
    stable    仅通告旧前缀（首选/有效寿命来自网管配置）
    switched  已收到上游新路由确认；同一份 RA 同时携带
              - 新前缀: preferred_lifetime / valid_lifetime 按网管配置递减
              - 旧前缀: preferred_lifetime 恒为 0，valid_lifetime 按
                        切换前实发通告所承诺的最晚到期时刻单调递减
    completed 旧前缀有效寿命到期、旧路由已撤，仅通告新前缀

关键规则:
1. 上游确认未到/失败时不进入 switched，终端仍拿到原通告。
2. 旧前缀 valid 承诺 = 切换前最后一次"实发"RA 的发送时刻 + 当时寿命；
   切换后任何通告不得延长该到期时刻，只做 wall-clock 递减。
3. 切换前生成但尚未发送（留在发件箱）的 RA，在切换后实际发送时
   按当前权威状态重新渲染，因此同样遵守 switched 规则。
"""

from __future__ import annotations

from dataclasses import dataclass
from ipaddress import IPv6Network
from typing import Optional

PHASE_STABLE = "stable"
PHASE_SWITCHED = "switched"
PHASE_COMPLETED = "completed"
ALL_PHASES = (PHASE_STABLE, PHASE_SWITCHED, PHASE_COMPLETED)


@dataclass
class PrefixPlan:
    prefix: IPv6Network
    preferred_lifetime: int  # 秒
    valid_lifetime: int      # 秒

    def validate(self) -> None:
        if self.prefix.prefixlen != 64:
            raise ValueError(f"只支持 /64 前缀: {self.prefix}")
        if self.preferred_lifetime < 0 or self.valid_lifetime < 0:
            raise ValueError("寿命不能为负")
        if self.preferred_lifetime > self.valid_lifetime:
            raise ValueError("preferred lifetime 不得大于 valid lifetime")


@dataclass
class AdvertisedPrefix:
    """某一时刻应写入 RA 的前缀选项视图。"""

    prefix: IPv6Network
    valid_lifetime: int
    preferred_lifetime: int
    role: str  # "old" | "new"


@dataclass
class RenumberState:
    old_plan: PrefixPlan
    new_plan: PrefixPlan
    phase: str = PHASE_STABLE
    # 新前缀首次随实发 RA 通告的时刻，用于其寿命的 wall-clock 递减
    new_first_sent_at: Optional[float] = None
    # 切换前实发 RA 对旧前缀承诺的最晚到期时刻（epoch 秒）
    old_commit_expiry: Optional[float] = None
    switched_at: Optional[float] = None
    completed_at: Optional[float] = None

    # ---- 寿命渲染 -------------------------------------------------

    def render_prefixes(self, now: float) -> list[AdvertisedPrefix]:
        """计算当前应写入 RA 的前缀选项（按旧->新顺序）。"""
        if self.phase == PHASE_STABLE:
            return [
                AdvertisedPrefix(
                    prefix=self.old_plan.prefix,
                    valid_lifetime=self.old_plan.valid_lifetime,
                    preferred_lifetime=self.old_plan.preferred_lifetime,
                    role="old",
                )
            ]

        out: list[AdvertisedPrefix] = []
        if self.phase == PHASE_SWITCHED and not self._old_expired(now):
            assert self.old_commit_expiry is not None
            old_remaining = max(0, int(self.old_commit_expiry - now))
            out.append(
                AdvertisedPrefix(
                    prefix=self.old_plan.prefix,
                    valid_lifetime=old_remaining,
                    preferred_lifetime=0,  # 切换后旧前缀首选寿命恒为 0
                    role="old",
                )
            )

        new_valid, new_pref = self._new_lifetimes(now)
        out.append(
            AdvertisedPrefix(
                prefix=self.new_plan.prefix,
                valid_lifetime=new_valid,
                preferred_lifetime=new_pref,
                role="new",
            )
        )
        return out

    def _new_lifetimes(self, now: float) -> tuple[int, int]:
        if self.new_first_sent_at is None:
            # 尚未实发过：按配置全寿命给出
            return self.new_plan.valid_lifetime, self.new_plan.preferred_lifetime
        elapsed = now - self.new_first_sent_at
        valid = max(0, self.new_plan.valid_lifetime - int(elapsed))
        pref = max(0, self.new_plan.preferred_lifetime - int(elapsed))
        return valid, pref

    def _old_expired(self, now: float) -> bool:
        return (
            self.old_commit_expiry is not None
            and now >= self.old_commit_expiry
        )

    # ---- 实发 RA 后的状态推进 ------------------------------------

    def on_ra_sent(self, now: float) -> None:
        """RA 实际送达终端后调用，固化寿命承诺。"""
        if self.phase == PHASE_STABLE:
            # 每次实发都刷新承诺，取"最晚到期"即等价于持续刷新
            self.old_commit_expiry = now + self.old_plan.valid_lifetime
        elif self.phase == PHASE_SWITCHED:
            if self.new_first_sent_at is None:
                self.new_first_sent_at = now
            if self._old_expired(now):
                self.phase = PHASE_COMPLETED
                self.completed_at = now
        elif self.phase == PHASE_COMPLETED and self.new_first_sent_at is None:
            # 极端情况：旧前缀在切换瞬间已到期，首份 RA 即只有新前缀
            self.new_first_sent_at = now

    # ---- 切换 -----------------------------------------------------

    def can_switch(self, now: float) -> tuple[bool, str]:
        if self.phase != PHASE_STABLE:
            return False, f"当前阶段 {self.phase} 不可切换"
        if self.old_commit_expiry is None:
            return (
                False,
                "旧前缀从未实发过 RA，无有效寿命承诺，拒绝切换（请先让终端取一份 RA）",
            )
        if now >= self.old_commit_expiry:
            return False, "旧前缀有效寿命已到期，无需切换"
        return True, "ok"

    def switch(self, now: float) -> None:
        ok, reason = self.can_switch(now)
        if not ok:
            raise RuntimeError(reason)
        self.phase = PHASE_SWITCHED
        self.switched_at = now

    # ---- 到期检查（后台周期调用） --------------------------------

    def tick_expiry(self, now: float) -> bool:
        """到期则转入 completed，返回是否发生了撤旧事件。"""
        if self.phase == PHASE_SWITCHED and self._old_expired(now):
            self.phase = PHASE_COMPLETED
            self.completed_at = now
            return True
        return False

    # ---- 序列化 ---------------------------------------------------

    def snapshot(self, now: float) -> dict:
        old_remaining: Optional[int] = None
        if self.old_commit_expiry is not None:
            old_remaining = max(0, int(self.old_commit_expiry - now))
        return {
            "phase": self.phase,
            "old_prefix": str(self.old_plan.prefix),
            "new_prefix": str(self.new_plan.prefix),
            "switched_at": self.switched_at,
            "completed_at": self.completed_at,
            "old_commit_expiry_epoch": self.old_commit_expiry,
            "old_valid_remaining_seconds": old_remaining,
            "new_first_sent_at": self.new_first_sent_at,
            "rendered_prefixes": [
                {
                    "role": p.role,
                    "prefix": str(p.prefix),
                    "valid_lifetime": p.valid_lifetime,
                    "preferred_lifetime": p.preferred_lifetime,
                }
                for p in self.render_prefixes(now)
            ],
        }
