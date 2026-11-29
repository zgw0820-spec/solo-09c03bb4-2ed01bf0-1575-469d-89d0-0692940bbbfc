"""ICMPv6 Router Advertisement (RFC 4861) 与前缀信息选项 (RFC 4862) 编解码。

本演练在容器内用 HTTP 承载真实 RA 二进制报文，而非原始 ICMPv6 套接字，
报文布局与校验和规则与真实 IPv6/ICMPv6 完全一致，终端按 RFC 逐字段解码。

RA 固定头（16 字节）:
    0                   1                   2                   3
    0 1 2 3 4 5 6 7 8 9 0 1 2 3 4 5 6 7 8 9 0 1 2 3 4 5 6 7 8 9 0 1
   +-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
   |     Type=134  |     Code=0    |           Checksum            |
   +-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
   | Cur Hop Limit |M|O|  Reserved |       Router Lifetime         |
   +-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
   |                         Reachable Time                        |
   +-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
   |                          Retrans Timer                        |
   +-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+

前缀信息选项（32 字节，Type=3）:
   |     Type=3    |    Length=4   | Prefix Length |L|A| Reserved1 |
   |                         Valid Lifetime                        |
   |                       Preferred Lifetime                      |
   |                           Reserved2                           |
   |                                                               |
   |                                 Prefix (16 字节)              |
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from ipaddress import IPv6Address, IPv6Network

ICMPV6_RA_TYPE = 134
ICMPV6_CODE_ZERO = 0
OPTION_TYPE_PREFIX_INFO = 3
PREFIX_OPTION_LEN_UNITS = 4  # 选项长度单位为 8 字节，4 => 32 字节
RA_HEADER_LEN = 16
PREFIX_OPTION_LEN = 32

# 演练固定参数（单网段）
DEFAULT_CUR_HOP_LIMIT = 64
DEFAULT_ROUTER_LIFETIME = 1800
DEFAULT_REACHABLE_TIME = 0
DEFAULT_RETRANS_TIMER = 0
# 前缀选项固定置位 L(1) 与 A(1)
FLAG_ONLINK = 0x80
FLAG_AUTONOMOUS = 0x40

# 校验和用的伪源/目的地址（本演练固定链路本地地址，仅用于 ICMPv6 校验和）
PSEUDO_SRC = IPv6Address("fe80::1")
PSEUDO_DST = IPv6Address("ff02::1")


class RAError(ValueError):
    """RA 报文不合法。"""


@dataclass
class PrefixOption:
    prefix: IPv6Network
    valid_lifetime: int
    preferred_lifetime: int
    onlink: bool = True
    autonomous: bool = True

    def encode(self) -> bytes:
        flags = (FLAG_ONLINK if self.onlink else 0) | (
            FLAG_AUTONOMOUS if self.autonomous else 0
        )
        if self.prefix.prefixlen != 64:
            raise RAError(f"本演练只承载 /64 前缀，收到 {self.prefix}")
        if not (0 <= self.valid_lifetime <= 0xFFFFFFFF):
            raise RAError("valid lifetime 越界")
        if not (0 <= self.preferred_lifetime <= 0xFFFFFFFF):
            raise RAError("preferred lifetime 越界")
        return struct.pack(
            "!BBBBII",
            OPTION_TYPE_PREFIX_INFO,
            PREFIX_OPTION_LEN_UNITS,
            64,
            flags,
            self.valid_lifetime,
            self.preferred_lifetime,
        ) + b"\x00" * 4 + self.prefix.network_address.packed


@dataclass
class RouterAdvertisement:
    options: list[PrefixOption]
    cur_hop_limit: int = DEFAULT_CUR_HOP_LIMIT
    router_lifetime: int = DEFAULT_ROUTER_LIFETIME
    reachable_time: int = DEFAULT_REACHABLE_TIME
    retrans_timer: int = DEFAULT_RETRANS_TIMER
    src: IPv6Address = field(default_factory=lambda: PSEUDO_SRC)
    dst: IPv6Address = field(default_factory=lambda: PSEUDO_DST)

    def _icmp_with_zero_checksum(self) -> bytes:
        header = struct.pack(
            "!BBHBBHII",
            ICMPV6_RA_TYPE,
            ICMPV6_CODE_ZERO,
            0,  # 校验和占位
            self.cur_hop_limit,
            0,  # M/O 标志与保留位本演练均为 0
            self.router_lifetime,
            self.reachable_time,
            self.retrans_timer,
        )
        return header + b"".join(opt.encode() for opt in self.options)

    def encode(self) -> bytes:
        body = self._icmp_with_zero_checksum()
        pseudo = (
            self.src.packed
            + self.dst.packed
            + struct.pack("!I3xB", len(body), 58)  # 上层协议号 58 = ICMPv6
        )
        checksum = _internet_checksum(pseudo + body)
        return body[:2] + struct.pack("!H", checksum) + body[4:]


def _internet_checksum(data: bytes) -> int:
    if len(data) % 2:
        data += b"\x00"
    total = 0
    for (word,) in struct.iter_unpack("!H", data):
        total += word
    while total >> 16:
        total = (total & 0xFFFF) + (total >> 16)
    return ~total & 0xFFFF


def _checksum_ok(packet: bytes, src: IPv6Address, dst: IPv6Address) -> bool:
    pseudo = (
        src.packed
        + dst.packed
        + struct.pack("!I3xB", len(packet), 58)
    )
    return _internet_checksum(pseudo + packet) == 0


def decode_ra(packet: bytes) -> RouterAdvertisement:
    """按 RFC 4861/4862 解码 RA；校验和失败或结构非法时抛 RAError。"""
    if len(packet) < RA_HEADER_LEN:
        raise RAError(f"RA 短于固定头: {len(packet)} 字节")
    if packet[0] != ICMPV6_RA_TYPE:
        raise RAError(f"ICMPv6 类型 {packet[0]} 不是 RA(134)")
    if packet[1] != ICMPV6_CODE_ZERO:
        raise RAError(f"ICMPv6 Code 应为 0，实际 {packet[1]}")
    if not _checksum_ok(packet, PSEUDO_SRC, PSEUDO_DST):
        raise RAError("ICMPv6 校验和校验失败")

    (
        _type,
        _code,
        _checksum,
        cur_hop_limit,
        _mo_flags,
        router_lifetime,
        reachable_time,
        retrans_timer,
    ) = struct.unpack("!BBHBBHII", packet[:RA_HEADER_LEN])

    options: list[PrefixOption] = []
    offset = RA_HEADER_LEN
    while offset < len(packet):
        if len(packet) - offset < 2:
            raise RAError("选项头部不完整")
        opt_type = packet[offset]
        opt_len_units = packet[offset + 1]
        if opt_len_units == 0:
            raise RAError("选项长度为 0，无法继续解析")
        opt_len = opt_len_units * 8
        if offset + opt_len > len(packet):
            raise RAError("选项长度超出报文边界")
        body = packet[offset : offset + opt_len]
        if opt_type == OPTION_TYPE_PREFIX_INFO:
            if opt_len != PREFIX_OPTION_LEN:
                raise RAError(f"前缀信息选项长度应为 32 字节，实际 {opt_len}")
            (
                _o_type,
                _o_len,
                prefix_len,
                flags,
                valid_lifetime,
                preferred_lifetime,
            ) = struct.unpack("!BBBBII", body[:12])
            if prefix_len != 64:
                raise RAError(f"只支持 /64 前缀，Prefix Length={prefix_len}")
            prefix = IPv6Network(
                (IPv6Address(body[16:32]), prefix_len), strict=False
            )
            options.append(
                PrefixOption(
                    prefix=prefix,
                    valid_lifetime=valid_lifetime,
                    preferred_lifetime=preferred_lifetime,
                    onlink=bool(flags & FLAG_ONLINK),
                    autonomous=bool(flags & FLAG_AUTONOMOUS),
                )
            )
        # 其他选项类型本演练不产生，遇到即报错以免静默吞掉
        else:
            raise RAError(f"不支持的选项类型 {opt_type}")
        offset += opt_len

    return RouterAdvertisement(
        options=options,
        cur_hop_limit=cur_hop_limit,
        router_lifetime=router_lifetime,
        reachable_time=reachable_time,
        retrans_timer=retrans_timer,
    )
