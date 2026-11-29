"""本地上游路由模拟器：维护上游路由表，确认/拒绝新路由，到期撤路。"""

from __future__ import annotations

import time
import uuid
from ipaddress import IPv6Network

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

app = FastAPI(title="Upstream Route Simulator（本地上游路由模拟器）")

# 测试用开关：设为 true 时新路由请求一律被拒绝（模拟确认失败）
_reject_new = False


class RouteCreate(BaseModel):
    prefix: str
    role: str = Field(pattern="^(old|new)$")
    preferred_lifetime: int = Field(ge=0)
    valid_lifetime: int = Field(ge=1)
    # 允许调用方注入故障：上游处理失败 / 延迟确认
    simulate_failure: bool = False


class RouteRecord(BaseModel):
    route_id: str
    prefix: str
    role: str
    preferred_lifetime: int
    valid_lifetime: int
    accepted: bool
    created_at_mono: float
    commit_expiry_mono: float
    status: str  # active | withdrawn


_routes: dict[str, RouteRecord] = {}


def _now() -> float:
    return time.monotonic()


@app.get("/health")
async def health() -> dict:
    return {"status": "ok", "reject_new": _reject_new}


@app.post("/control/reject-new", status_code=200)
async def set_reject_new(reject: bool = True) -> dict:
    """演练故障注入：开启后新路由确认将失败。"""
    global _reject_new
    _reject_new = reject
    return {"reject_new": _reject_new}


@app.post("/routes", status_code=201)
async def create_route(req: RouteCreate) -> dict:
    try:
        net = IPv6Network(req.prefix, strict=True)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"前缀非法: {exc}")
    if net.prefixlen != 64:
        raise HTTPException(status_code=400, detail="本演练只接受 /64 前缀")
    if req.preferred_lifetime > req.valid_lifetime:
        raise HTTPException(status_code=400, detail="preferred 不得大于 valid")
    if req.simulate_failure:
        raise HTTPException(status_code=503, detail="模拟上游处理失败")
    if _reject_new and req.role == "new":
        raise HTTPException(status_code=502, detail="上游拒绝确认新路由（故障注入）")

    now = _now()
    record = RouteRecord(
        route_id=uuid.uuid4().hex[:12],
        prefix=str(net),
        role=req.role,
        preferred_lifetime=req.preferred_lifetime,
        valid_lifetime=req.valid_lifetime,
        accepted=True,
        created_at_mono=now,
        commit_expiry_mono=now + req.valid_lifetime,
        status="active",
    )
    _routes[record.route_id] = record
    return record.model_dump()


@app.get("/routes")
async def list_routes() -> dict:
    now = _now()
    out = []
    for r in _routes.values():
        item = r.model_dump()
        item["valid_remaining_seconds"] = (
            max(0, int(r.commit_expiry_mono - now)) if r.status == "active" else 0
        )
        out.append(item)
    return {"routes": out, "count": len(out)}


@app.get("/routes/{route_id}")
async def get_route(route_id: str) -> dict:
    r = _routes.get(route_id)
    if r is None:
        raise HTTPException(status_code=404, detail="路由不存在")
    return r.model_dump()


@app.delete("/routes/{route_id}")
async def withdraw_route(route_id: str) -> dict:
    r = _routes.get(route_id)
    if r is None:
        raise HTTPException(status_code=404, detail="路由不存在")
    r.status = "withdrawn"
    return {"withdrawn": True, "route_id": route_id, "prefix": r.prefix}


@app.post("/routes/expire-sweep")
async def expire_sweep() -> dict:
    """清理上游侧自身寿命到期的路由（真实设备会自动撤销）。"""
    now = _now()
    swept = []
    for r in _routes.values():
        if r.status == "active" and now >= r.commit_expiry_mono:
            r.status = "withdrawn"
            swept.append(r.route_id)
    return {"swept": swept}
