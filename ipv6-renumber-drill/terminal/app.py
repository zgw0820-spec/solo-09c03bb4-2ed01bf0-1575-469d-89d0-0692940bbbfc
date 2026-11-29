"""终端：向 RA 服务索取 RA 二进制，按 RFC 4861/4862 本地解码并记账。

终端不相信服务端给的 decoded 字段，只接受 ra_hex 原始字节，
用 common.ra_codec.decode_ra 自行解码，再据此更新 SLAAC 地址状态：
  - 新出现的前缀：生成 SLAAC 地址，进入 preferred
  - preferred_lifetime=0：地址降级 deprecated（旧会话仍可继续走原路）
  - valid_lifetime 到期：地址失效，删除路由
"""

from __future__ import annotations

import os
import time
import uuid
from contextlib import asynccontextmanager
from ipaddress import IPv6Address, IPv6Network

import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from common.http_clients import aclose_all, get_client
from common.ra_codec import RAError, decode_ra

RA_SERVICE_URL = os.environ.get("RA_SERVICE_URL", "http://ra-service:8080")

# 终端固定的 64 位接口标识（演练用 EUI-64 风格常量）
INTERFACE_IID = int.from_bytes(bytes.fromhex("0211223344556677"), "big")


class SlaacAddress:
    def __init__(self, prefix: IPv6Network, valid: int, preferred: int, now: float):
        self.prefix = prefix
        self.address = IPv6Address(int(prefix.network_address) | INTERFACE_IID)
        self.valid_expiry = now + valid
        self.preferred_expiry = now + preferred
        self.last_seen = now

    def state_at(self, now: float) -> str:
        if now >= self.valid_expiry:
            return "invalid"
        if now >= self.preferred_expiry:
            return "deprecated"  # 旧会话继续可用，不再新建连接
        return "preferred"

    def to_dict(self, now: float) -> dict:
        return {
            "address": str(self.address),
            "prefix": str(self.prefix),
            "state": self.state_at(now),
            "valid_remaining_seconds": max(0, int(self.valid_expiry - now)),
            "preferred_remaining_seconds": max(0, int(self.preferred_expiry - now)),
        }


class Terminal:
    def __init__(self) -> None:
        self.addresses: dict[str, SlaacAddress] = {}
        self.ra_history: list[dict] = []

    @property
    def http(self) -> httpx.AsyncClient:
        return get_client(RA_SERVICE_URL)

    def _now(self) -> float:
        return time.monotonic()

    async def solicit_ra(self) -> dict:
        now = self._now()
        try:
            resp = await self.http.get(f"{RA_SERVICE_URL}/ra", timeout=10)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=f"索取 RA 失败: {exc}")

        body = resp.json()
        packet = bytes.fromhex(body["ra_hex"])  # 终端只信任原始字节
        try:
            ra = decode_ra(packet)
        except RAError as exc:
            raise HTTPException(status_code=502, detail=f"收到非法 RA，已丢弃: {exc}")

        decoded_pfx = []
        ra_prefixes = {str(o.prefix): o for o in ra.options}

        for opt in ra.options:
            key = str(opt.prefix)
            addr = self.addresses.get(key)
            if addr is None:
                addr = SlaacAddress(opt.prefix, opt.valid_lifetime,
                                    opt.preferred_lifetime, now)
                self.addresses[key] = addr
                event = "address-created"
            else:
                # RFC 4862：按新通告刷新到期时刻；preferred=0 立即降级
                addr.valid_expiry = now + opt.valid_lifetime
                addr.preferred_expiry = now + opt.preferred_lifetime
                addr.last_seen = now
                event = "lifetime-refreshed"
            decoded_pfx.append(
                {
                    "prefix": str(opt.prefix),
                    "valid_lifetime": opt.valid_lifetime,
                    "preferred_lifetime": opt.preferred_lifetime,
                    "L_onlink": opt.onlink,
                    "A_autonomous": opt.autonomous,
                    "address_event": event,
                }
            )

        # 本份 RA 未携带的已存前缀：valid 到期则删除（撤路由）
        removed = []
        for key in list(self.addresses):
            addr = self.addresses[key]
            if key not in ra_prefixes and now >= addr.valid_expiry:
                removed.append(str(addr.address))
                del self.addresses[key]

        record = {
            "id": uuid.uuid4().hex[:8],
            "at_mono": now,
            "ra_hex": body["ra_hex"],
            "ra_length_bytes": len(packet),
            "checksum_valid": True,
            "cur_hop_limit": ra.cur_hop_limit,
            "router_lifetime": ra.router_lifetime,
            "prefix_options": decoded_pfx,
            "removed_expired_addresses": removed,
            "service_phase": body.get("phase"),
        }
        self.ra_history.append(record)
        return record

    def status(self) -> dict:
        now = self._now()
        # 顺手做一次到期评估（不依赖再次收 RA）
        expired = [k for k, a in self.addresses.items() if a.state_at(now) == "invalid"]
        for k in expired:
            del self.addresses[k]
        return {
            "addresses": [a.to_dict(now) for a in self.addresses.values()],
            "ra_received_count": len(self.ra_history),
        }


term = Terminal()


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    await aclose_all()


app = FastAPI(title="RA Decoding Terminal（能解码 RA 的终端）", lifespan=lifespan)


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


@app.post("/reset")
async def reset_terminal() -> dict:
    """清空终端 SLAAC 地址与 RA 历史，便于重复演练。"""
    term.addresses.clear()
    term.ra_history.clear()
    return {"reset": True}


class RawDecodeRequest(BaseModel):
    ra_hex: str


@app.post("/decode")
async def decode_raw(req: RawDecodeRequest) -> dict:
    """独立解码入口：可粘贴任意 RA 十六进制报文验证解码能力。"""
    try:
        packet = bytes.fromhex(req.ra_hex)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"十六进制非法: {exc}")
    try:
        ra = decode_ra(packet)
    except RAError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return {
        "ra_length_bytes": len(packet),
        "cur_hop_limit": ra.cur_hop_limit,
        "router_lifetime": ra.router_lifetime,
        "reachable_time": ra.reachable_time,
        "retrans_timer": ra.retrans_timer,
        "prefix_options": [
            {
                "prefix": str(o.prefix),
                "prefix_length": o.prefix.prefixlen,
                "valid_lifetime": o.valid_lifetime,
                "preferred_lifetime": o.preferred_lifetime,
                "L_onlink": o.onlink,
                "A_autonomous": o.autonomous,
            }
            for o in ra.options
        ],
    }


@app.post("/solicit")
async def solicit() -> dict:
    return await term.solicit_ra()


@app.get("/status")
async def status() -> dict:
    return term.status()


@app.get("/ra-history")
async def ra_history(limit: int = 20) -> dict:
    return {"history": term.ra_history[-limit:]}
