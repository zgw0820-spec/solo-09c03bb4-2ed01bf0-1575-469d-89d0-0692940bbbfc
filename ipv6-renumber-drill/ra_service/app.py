"""RA 服务（园区网关侧）：配置寿命、向上游申请新路由、按状态机渲染 RA。

寿命衔接（修复后）：
- 路由登记不等于寿命起算。每次"实发"RA 前，网关先按拟通告的 valid 秒数
  逐路由向上游 POST /routes/{id}/commit 申请保留确认；
- 上游可能缩短（封顶）或拒绝确认：网关只按实际确认到的期限渲染 RA，
  从未获得确认的路由通告寿命为 0；
- 确认失败但此前已有确认时，沿用最近一次确认的到期时刻，绝不超额通告；
- 终端收到的 RA 寿命与上游保留承诺一致，上游到期清扫因此不会提前撤路，
  并能在确认期限到期后正常撤路。
"""

from __future__ import annotations

import os
import time
from contextlib import asynccontextmanager
from ipaddress import IPv6Network
from typing import Optional

import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from common.http_clients import aclose_all, get_client
from common.ra_codec import PrefixOption, RouterAdvertisement, decode_ra

from .outbox import RAOutbox
from .state import (
    PHASE_COMPLETED,
    AdvertisedPrefix,
    PrefixPlan,
    RenumberState,
    cap_view,
)

UPSTREAM_URL = os.environ.get("UPSTREAM_URL", "http://upstream:8081")


class ConfigureRequest(BaseModel):
    old_prefix: str
    new_prefix: str
    old_preferred_lifetime: int = Field(ge=0)
    old_valid_lifetime: int = Field(ge=1)
    new_preferred_lifetime: int = Field(ge=0)
    new_valid_lifetime: int = Field(ge=1)


class RenumberStartResponse(BaseModel):
    phase: str
    upstream_route: dict
    message: str


class RAService:
    def __init__(self) -> None:
        self.state: Optional[RenumberState] = None
        self.outbox: Optional[RAOutbox] = None
        self.old_route_id: Optional[str] = None
        self.new_route_id: Optional[str] = None
        self.withdraw_events: list[dict] = []
        # 网关侧记账：各路由最近一次上游确认的保留到期时刻（本服务时钟）
        self.old_confirmed_expiry: Optional[float] = None
        self.new_confirmed_expiry: Optional[float] = None
        # 历次保留确认明细，便于 API 核对"通告未超出已确认期限"
        self.commit_confirmations: list[dict] = []

    @property
    def http(self) -> httpx.AsyncClient:
        return get_client(UPSTREAM_URL)

    def _clock(self) -> float:
        return time.monotonic()

    def render_packet(self, views: list[AdvertisedPrefix]) -> bytes:
        opts = [
            PrefixOption(
                prefix=view.prefix,
                valid_lifetime=view.valid_lifetime,
                preferred_lifetime=view.preferred_lifetime,
            )
            for view in views
        ]
        return RouterAdvertisement(options=opts).encode()

    # ---- 上游保留确认 --------------------------------------------

    async def _commit_retention(
        self, route_id: Optional[str], requested: int, role: str, now: float
    ) -> tuple[Optional[float], dict]:
        """为一条路由申请保留确认，返回 (本服务时钟下的确认到期时刻, 明细)。

        确认失败时返回 (None, 错误明细)，调用方据此沿用旧确认或给 0 寿命。
        """
        if route_id is None:
            return None, {"role": role, "committed": False, "reason": "路由尚未登记"}
        try:
            resp = await self.http.post(
                f"{UPSTREAM_URL}/routes/{route_id}/commit",
                json={"retention_seconds": requested},
                timeout=10,
            )
        except httpx.HTTPError as exc:
            return None, {
                "role": role,
                "route_id": route_id,
                "committed": False,
                "requested_retention_seconds": requested,
                "error": str(exc),
            }
        if resp.status_code != 200:
            return None, {
                "role": role,
                "route_id": route_id,
                "committed": False,
                "requested_retention_seconds": requested,
                "upstream_status": resp.status_code,
                "upstream_detail": resp.text,
            }
        body = resp.json()
        granted = int(body["granted_retention_seconds"])
        return now + granted, {
            "role": role,
            "route_id": route_id,
            "committed": True,
            "requested_retention_seconds": requested,
            "granted_retention_seconds": granted,
            "capped": bool(body.get("capped")),
        }

    # ---- 实发 RA 主流程 ------------------------------------------

    async def send_ra(self, trigger: str) -> dict:
        """渲染 -> 逐路由上游保留确认 -> 按确认封顶 -> 实发记账。"""
        assert self.state is not None
        now = self._clock()
        intended = self.state.render_prefixes(now)

        route_ids = {"old": self.old_route_id, "new": self.new_route_id}
        final_views: list[AdvertisedPrefix] = []
        for view in intended:
            new_expiry, detail = await self._commit_retention(
                route_ids.get(view.role), view.valid_lifetime, view.role, now
            )
            detail["at_mono"] = now
            if new_expiry is not None:
                # 网关侧确认到期同样只延长不缩短（与上游记账一致）；
                # 它独立于状态机的"切换前承诺到期"，后者决定何时撤旧。
                if view.role == "old":
                    self.old_confirmed_expiry = (
                        new_expiry
                        if self.old_confirmed_expiry is None
                        else max(self.old_confirmed_expiry, new_expiry)
                    )
                    confirmed = self.old_confirmed_expiry
                else:
                    self.new_confirmed_expiry = (
                        new_expiry
                        if self.new_confirmed_expiry is None
                        else max(self.new_confirmed_expiry, new_expiry)
                    )
                    confirmed = self.new_confirmed_expiry
            else:
                # 本次未获确认：沿用最近一次确认；从未确认则为 None（寿命给 0）
                confirmed = (
                    self.old_confirmed_expiry
                    if view.role == "old"
                    else self.new_confirmed_expiry
                )
                detail["fallback_to_prior_confirmation"] = confirmed is not None
            detail["confirmed_expiry_mono"] = confirmed
            self.commit_confirmations.append(detail)
            final_views.append(cap_view(view, now, confirmed))

        packet = self.render_packet(final_views)
        self.state.on_ra_sent(now, final_views)
        await self._withdraw_old_if_completed()
        return self._ra_payload(packet, now, trigger, final_views)

    async def configure(self, req: ConfigureRequest) -> dict:
        try:
            old_plan = PrefixPlan(
                prefix=IPv6Network(req.old_prefix, strict=True),
                preferred_lifetime=req.old_preferred_lifetime,
                valid_lifetime=req.old_valid_lifetime,
            )
            new_plan = PrefixPlan(
                prefix=IPv6Network(req.new_prefix, strict=True),
                preferred_lifetime=req.new_preferred_lifetime,
                valid_lifetime=req.new_valid_lifetime,
            )
            old_plan.validate()
            new_plan.validate()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if old_plan.prefix == new_plan.prefix:
            raise HTTPException(status_code=400, detail="新旧前缀不能相同")

        self.state = RenumberState(old_plan=old_plan, new_plan=new_plan)
        self.outbox = RAOutbox(self.state, self)
        self.old_route_id = None
        self.new_route_id = None
        self.withdraw_events = []
        self.old_confirmed_expiry = None
        self.new_confirmed_expiry = None
        self.commit_confirmations = []

        # 向上游登记旧前缀路由（演练开始时网络里已存在的路由）。
        # 登记只建立路由、不起算寿命：保留期限随首份实发 RA 的 commit 才确认。
        try:
            resp = await self.http.post(
                f"{UPSTREAM_URL}/routes",
                json={
                    "prefix": req.old_prefix,
                    "role": "old",
                    "preferred_lifetime": req.old_preferred_lifetime,
                    "valid_lifetime": req.old_valid_lifetime,
                },
                timeout=10,
            )
            resp.raise_for_status()
            body = resp.json()
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=f"上游不可达: {exc}")
        self.old_route_id = body["route_id"]
        return {"configured": True, "upstream_old_route": body}

    async def start_renumber(self) -> RenumberStartResponse:
        if self.state is None:
            raise HTTPException(status_code=409, detail="尚未配置前缀，请先 POST /admin/configure")
        now = self._clock()
        ok, reason = self.state.can_switch(now)
        if not ok:
            raise HTTPException(status_code=409, detail=reason)

        # 关键闸门：只有上游确认新路由可用，才启用新前缀
        try:
            resp = await self.http.post(
                f"{UPSTREAM_URL}/routes",
                json={
                    "prefix": str(self.state.new_plan.prefix),
                    "role": "new",
                    "preferred_lifetime": self.state.new_plan.preferred_lifetime,
                    "valid_lifetime": self.state.new_plan.valid_lifetime,
                },
                timeout=10,
            )
        except httpx.HTTPError as exc:
            raise HTTPException(
                status_code=502,
                detail=f"上游确认请求失败，保持原通告不变: {exc}",
            )

        if resp.status_code != 201:
            raise HTTPException(
                status_code=502,
                detail=f"上游拒绝新路由（HTTP {resp.status_code}），保持原通告不变: {resp.text}",
            )
        route = resp.json()
        if not route.get("accepted"):
            raise HTTPException(
                status_code=502,
                detail="上游未确认新路由可用，保持原通告不变",
            )

        self.new_route_id = route["route_id"]
        # 新路由已确认可用但尚未随 RA 通告：不申请保留、不起算寿命，
        # 上游清扫会因"从未确认保留"而保留它，直到首份新前缀 RA 实发。
        self.state.switch(now)
        return RenumberStartResponse(
            phase=self.state.phase,
            upstream_route=route,
            message="上游已确认新路由，新前缀启用；旧前缀首选寿命置零，等待有效寿命到期撤路由",
        )

    async def _lazy_expire(self) -> None:
        """每次请求顺带检查旧前缀是否到期，到期即撤旧路由。"""
        if self.state is None:
            return
        if self.state.tick_expiry(self._clock()):
            await self._withdraw_old_if_completed()

    async def issue_ra(self) -> dict:
        """终端请求 RA：确认保留期限后即时渲染并实发。"""
        if self.state is None:
            raise HTTPException(status_code=409, detail="尚未配置前缀")
        await self._lazy_expire()
        return await self.send_ra(trigger="terminal-request")

    async def _withdraw_old_if_completed(self) -> None:
        """旧前缀有效寿命到期 -> 撤旧路由（调用上游 DELETE）。"""
        if self.state is None or self.state.phase != PHASE_COMPLETED:
            return
        if self.old_route_id is None:
            return
        route_id, self.old_route_id = self.old_route_id, None
        try:
            resp = await self.http.delete(
                f"{UPSTREAM_URL}/routes/{route_id}", timeout=10
            )
            self.withdraw_events.append(
                {
                    "route_id": route_id,
                    "upstream_status": resp.status_code,
                    "at_mono": self._clock(),
                }
            )
        except httpx.HTTPError as exc:  # 演练中保留事件，便于观察失败
            self.withdraw_events.append(
                {"route_id": route_id, "error": str(exc), "at_mono": self._clock()}
            )

    async def tick(self) -> dict:
        if self.state is None:
            raise HTTPException(status_code=409, detail="尚未配置前缀")
        now = self._clock()
        became_completed = self.state.tick_expiry(now)
        await self._withdraw_old_if_completed()
        return {"tick": True, "became_completed": became_completed, **self.state.snapshot(now)}

    def _ra_payload(
        self, packet: bytes, now: float, trigger: str, views: list[AdvertisedPrefix]
    ) -> dict:
        decoded = decode_ra(packet)
        return {
            "phase": self.state.phase,
            "trigger": trigger,
            "ra_hex": packet.hex(),
            "ra_length_bytes": len(packet),
            "advertised_views": [
                {
                    "role": v.role,
                    "prefix": str(v.prefix),
                    "valid_lifetime": v.valid_lifetime,
                    "preferred_lifetime": v.preferred_lifetime,
                }
                for v in views
            ],
            "decoded": {
                "icmpv6_type": 134,
                "checksum_valid": True,
                "cur_hop_limit": decoded.cur_hop_limit,
                "router_lifetime": decoded.router_lifetime,
                "prefix_options": [
                    {
                        "prefix": str(o.prefix),
                        "valid_lifetime": o.valid_lifetime,
                        "preferred_lifetime": o.preferred_lifetime,
                        "flags": {
                            "L_onlink": o.onlink,
                            "A_autonomous": o.autonomous,
                        },
                    }
                    for o in decoded.options
                ],
            },
        }


svc = RAService()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 不设常驻后台任务：TestClient 每请求一个事件循环，后台任务会产生
    # 跨循环孤儿客户端。改为在每个请求里惰性检查到期（见 _lazy_expire）。
    yield
    await aclose_all()


app = FastAPI(title="RA Service（网关侧换址演练）", lifespan=lifespan)


@app.get("/health")
async def health() -> dict:
    return {"status": "ok", "phase": svc.state.phase if svc.state else "unconfigured"}


@app.post("/admin/configure")
async def configure(req: ConfigureRequest) -> dict:
    return await svc.configure(req)


@app.post("/renumber/start", response_model=RenumberStartResponse)
async def start_renumber() -> RenumberStartResponse:
    return await svc.start_renumber()


@app.get("/ra")
async def get_ra() -> dict:
    return await svc.issue_ra()


@app.get("/state")
async def get_state() -> dict:
    if svc.state is None:
        raise HTTPException(status_code=409, detail="尚未配置前缀")
    await svc._lazy_expire()
    snap = svc.state.snapshot(svc._clock())
    snap["withdraw_events"] = svc.withdraw_events
    snap["outbox_pending"] = svc.outbox.pending_count() if svc.outbox else 0
    snap["upstream_confirmation"] = {
        "old_confirmed_expiry_mono": svc.old_confirmed_expiry,
        "new_confirmed_expiry_mono": svc.new_confirmed_expiry,
        "old_route_id": svc.old_route_id,
        "new_route_id": svc.new_route_id,
        "last_confirmations": svc.commit_confirmations[-4:],
    }
    return snap


@app.post("/outbox/stage")
async def stage_ra() -> dict:
    if svc.outbox is None:
        raise HTTPException(status_code=409, detail="尚未配置前缀")
    item = svc.outbox.stage()
    return {"staged": True, **item.__dict__}


@app.post("/outbox/flush")
async def flush_outbox() -> dict:
    if svc.outbox is None:
        raise HTTPException(status_code=409, detail="尚未配置前缀")
    await svc._lazy_expire()
    results = await svc.outbox.flush()
    await svc._withdraw_old_if_completed()
    return {"flushed": len(results), "items": results}


@app.get("/outbox")
async def list_outbox() -> dict:
    if svc.outbox is None:
        raise HTTPException(status_code=409, detail="尚未配置前缀")
    return {"pending": svc.outbox.list_items()}


@app.post("/admin/tick")
async def manual_tick() -> dict:
    return await svc.tick()
