"""RA 服务（园区网关侧）：配置寿命、向上游申请新路由、按状态机渲染 RA。"""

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
    PrefixPlan,
    RenumberState,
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

    @property
    def http(self) -> httpx.AsyncClient:
        return get_client(UPSTREAM_URL)

    def _clock(self) -> float:
        return time.monotonic()

    def render_ra_packet(self, now: float) -> bytes:
        assert self.state is not None
        opts = [
            PrefixOption(
                prefix=view.prefix,
                valid_lifetime=view.valid_lifetime,
                preferred_lifetime=view.preferred_lifetime,
            )
            for view in self.state.render_prefixes(now)
        ]
        return RouterAdvertisement(options=opts).encode()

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
        self.outbox = RAOutbox(self.state, self.render_ra_packet, self._clock)
        self.old_route_id = None
        self.new_route_id = None
        self.withdraw_events = []

        # 向上游登记旧前缀路由（演练开始时网络里已存在的路由）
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
        """终端请求 RA：按当前权威状态即时渲染并实发。"""
        if self.state is None:
            raise HTTPException(status_code=409, detail="尚未配置前缀")
        await self._lazy_expire()
        now = self._clock()
        packet = self.render_ra_packet(now)
        self.state.on_ra_sent(now)
        await self._withdraw_old_if_completed()
        return self._ra_payload(packet, now, trigger="terminal-request")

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

    def _ra_payload(self, packet: bytes, now: float, trigger: str) -> dict:
        decoded = decode_ra(packet)
        return {
            "phase": self.state.phase,
            "trigger": trigger,
            "ra_hex": packet.hex(),
            "ra_length_bytes": len(packet),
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
    results = svc.outbox.flush()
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
