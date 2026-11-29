"""本地上游路由模拟器：维护上游路由表，确认/拒绝新路由，到期撤路。

寿命语义（修复后）：
- 路由登记（POST /routes）只表示"路由已建立/已确认可用"，**不再从登记时刻
  起算寿命**；未获得任何 RA 保留承诺前，到期清扫不得撤销该路由。
- 网关每次实发 RA 前，按本次拟通告的保留秒数调用
  POST /routes/{id}/commit 申请保留确认；上游按自身时钟记账，并可通过
  max-retention 控制面对确认秒数封顶。
- expire-sweep 只撤销"已确认过保留、且最近一次确认的保留期限已到期"的路由；
  从未获得确认的路由（例如已确认但首份新前缀 RA 尚未发出的新路由）一律保留。
"""

from __future__ import annotations

import time
import uuid
from ipaddress import IPv6Network
from typing import Optional

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

app = FastAPI(title="Upstream Route Simulator（本地上游路由模拟器）")

# 测试用开关：设为 true 时新路由请求一律被拒绝（模拟确认失败）
_reject_new = False
# 测试用开关：设为 true 时保留期限确认（commit）一律失败
_fail_commit = False
# 测试用面控：对所有 commit 的保留秒数统一封顶（None 表示不封顶）
_max_retention_override: Optional[int] = None


class RouteCreate(BaseModel):
    prefix: str
    role: str = Field(pattern="^(old|new)$")
    preferred_lifetime: int = Field(ge=0)
    valid_lifetime: int = Field(ge=1)
    # 允许调用方注入故障：上游处理失败 / 延迟确认
    simulate_failure: bool = False


class CommitRequest(BaseModel):
    # 网关本次拟在 RA 中通告的 valid 保留秒数
    retention_seconds: int = Field(ge=0)


class RouteRecord(BaseModel):
    route_id: str
    prefix: str
    role: str
    preferred_lifetime: int
    valid_lifetime: int
    accepted: bool
    created_at_mono: float
    # 最近一次 RA 保留确认的到期时刻；None = 从未获得确认，清扫不得撤销
    commit_expiry_mono: Optional[float] = None
    # 单路由保留上限（演练面控可设置）；None 表示跟随全局开关/不封顶
    max_retention_seconds: Optional[int] = None
    status: str  # active | withdrawn


_routes: dict[str, RouteRecord] = {}


def _now() -> float:
    return time.monotonic()


@app.get("/health")
async def health() -> dict:
    return {
        "status": "ok",
        "reject_new": _reject_new,
        "fail_commit": _fail_commit,
        "max_retention_override": _max_retention_override,
    }


@app.post("/control/reject-new", status_code=200)
async def set_reject_new(reject: bool = True) -> dict:
    """演练故障注入：开启后新路由确认将失败。"""
    global _reject_new
    _reject_new = reject
    return {"reject_new": _reject_new}


@app.post("/control/commit-failure", status_code=200)
async def set_commit_failure(fail: bool = True) -> dict:
    """演练故障注入：开启后 RA 保留期限确认（commit）将失败。"""
    global _fail_commit
    _fail_commit = fail
    return {"fail_commit": _fail_commit}


@app.post("/control/max-retention", status_code=200)
async def set_max_retention(seconds: Optional[int] = None) -> dict:
    """面控：对所有保留确认统一封顶；不传 seconds 表示取消封顶。"""
    global _max_retention_override
    if seconds is not None and seconds < 0:
        raise HTTPException(status_code=400, detail="保留上限不能为负")
    _max_retention_override = seconds
    return {"max_retention_override": _max_retention_override}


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
    # 登记不再起算寿命：commit_expiry_mono 留空，等待网关随实发 RA 申请确认
    record = RouteRecord(
        route_id=uuid.uuid4().hex[:12],
        prefix=str(net),
        role=req.role,
        preferred_lifetime=req.preferred_lifetime,
        valid_lifetime=req.valid_lifetime,
        accepted=True,
        created_at_mono=now,
        commit_expiry_mono=None,
        status="active",
    )
    _routes[record.route_id] = record
    return record.model_dump()


@app.post("/routes/{route_id}/commit", status_code=200)
async def commit_retention(route_id: str, req: CommitRequest) -> dict:
    """网关实发 RA 前申请保留确认：上游按自身时钟记账并可封顶。

    确认只延长、不缩短已承诺的到期时刻（取 max）。
    """
    r = _routes.get(route_id)
    if r is None:
        raise HTTPException(status_code=404, detail="路由不存在")
    if r.status != "active":
        raise HTTPException(status_code=409, detail="路由已撤销，无法确认保留期限")
    if _fail_commit:
        raise HTTPException(status_code=503, detail="模拟保留期限确认失败")

    cap = (
        r.max_retention_seconds
        if r.max_retention_seconds is not None
        else _max_retention_override
    )
    granted = req.retention_seconds if cap is None else min(req.retention_seconds, cap)
    now = _now()
    target = now + granted
    # 新确认不得缩短既有承诺
    r.commit_expiry_mono = (
        target if r.commit_expiry_mono is None else max(r.commit_expiry_mono, target)
    )
    return {
        "committed": True,
        "route_id": route_id,
        "prefix": r.prefix,
        "requested_retention_seconds": req.retention_seconds,
        "granted_retention_seconds": granted,
        "capped": granted != req.retention_seconds,
        "commit_expiry_mono": r.commit_expiry_mono,
        "valid_remaining_seconds": max(0, int(r.commit_expiry_mono - now)),
    }


@app.get("/routes")
async def list_routes() -> dict:
    now = _now()
    out = []
    for r in _routes.values():
        item = r.model_dump()
        item["committed"] = r.commit_expiry_mono is not None
        item["valid_remaining_seconds"] = (
            max(0, int(r.commit_expiry_mono - now))
            if r.status == "active" and r.commit_expiry_mono is not None
            else None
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
    """清理上游侧自身寿命到期的路由（真实设备会自动撤销）。

    只撤销"已获得过 RA 保留确认、且确认的保留期限已到期"的 active 路由；
    从未获得确认的路由（含等待首份新前缀 RA 的新路由）必须保留。
    """
    now = _now()
    swept = []
    retained_uncommitted = []
    for r in _routes.values():
        if r.status != "active":
            continue
        if r.commit_expiry_mono is None:
            retained_uncommitted.append(r.route_id)
            continue
        if now >= r.commit_expiry_mono:
            r.status = "withdrawn"
            swept.append(r.route_id)
    return {"swept": swept, "retained_uncommitted": retained_uncommitted}
