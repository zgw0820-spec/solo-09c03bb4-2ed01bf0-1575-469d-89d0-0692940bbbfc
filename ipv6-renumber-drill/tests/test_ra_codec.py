"""RA 编解码测试：独立校验和实现 + 报文结构逐字节断言。"""

import struct
import unittest
from ipaddress import IPv6Network

from common.ra_codec import (
    FLAG_AUTONOMOUS,
    FLAG_ONLINK,
    ICMPV6_RA_TYPE,
    PREFIX_OPTION_LEN,
    RA_HEADER_LEN,
    RAError,
    RouterAdvertisement,
    PrefixOption,
    decode_ra,
)


def independent_checksum(data: bytes) -> int:
    """测试内独立实现的 RFC 1071 校验和，避免与被测代码共用同一函数。"""
    if len(data) % 2:
        data += b"\x00"
    acc = 0
    for i in range(0, len(data), 2):
        acc += (data[i] << 8) | data[i + 1]
    while acc >> 16:
        acc = (acc & 0xFFFF) + (acc >> 16)
    return acc ^ 0xFFFF


class CodecTest(unittest.TestCase):
    def _build_pseudo(self, packet_len: int) -> bytes:
        return (
            bytes.fromhex("fe80" + "0000" * 6 + "0001")
            + bytes.fromhex("ff02" + "0000" * 6 + "0001")
            + struct.pack("!I3xB", packet_len, 58)
        )

    def test_roundtrip_single_prefix(self):
        net = IPv6Network("2001:db8:1::/64")
        ra = RouterAdvertisement(
            options=[PrefixOption(net, valid_lifetime=600, preferred_lifetime=300)]
        )
        packet = ra.encode()
        self.assertEqual(len(packet), RA_HEADER_LEN + PREFIX_OPTION_LEN)

        # 固定头逐字段
        self.assertEqual(packet[0], ICMPV6_RA_TYPE)
        self.assertEqual(packet[1], 0)
        (htype, code, checksum, hop, _flags, rl, rt, rx) = struct.unpack(
            "!BBHBBHII", packet[:RA_HEADER_LEN]
        )
        self.assertEqual((htype, code, hop, rl, rt, rx), (134, 0, 64, 1800, 0, 0))
        self.assertNotEqual(checksum, 0)

        # 用独立实现复核校验和
        self.assertEqual(
            independent_checksum(self._build_pseudo(len(packet)) + packet), 0
        )

        decoded = decode_ra(packet)
        self.assertEqual(len(decoded.options), 1)
        opt = decoded.options[0]
        self.assertEqual(opt.prefix, net)
        self.assertEqual(opt.valid_lifetime, 600)
        self.assertEqual(opt.preferred_lifetime, 300)
        self.assertTrue(opt.onlink and opt.autonomous)

    def test_roundtrip_two_prefixes_switch_shape(self):
        """切换形态：同一份 RA 两个前缀，旧前缀 preferred=0。"""
        old = PrefixOption(IPv6Network("2001:db8:1::/64"), 45, 0)
        new = PrefixOption(IPv6Network("2001:db8:2::/64"), 120, 80)
        packet = RouterAdvertisement(options=[old, new]).encode()
        decoded = decode_ra(packet)
        self.assertEqual(len(decoded.options), 2)
        self.assertEqual(decoded.options[0].preferred_lifetime, 0)
        self.assertEqual(decoded.options[1].preferred_lifetime, 80)
        # 选项标志位
        flags = packet[RA_HEADER_LEN + 3]
        self.assertEqual(flags, FLAG_ONLINK | FLAG_AUTONOMOUS)

    def test_corrupted_byte_fails_checksum(self):
        packet = RouterAdvertisement(
            options=[PrefixOption(IPv6Network("2001:db8:1::/64"), 100, 50)]
        ).encode()
        bad = bytearray(packet)
        bad[-1] ^= 0xFF
        with self.assertRaises(RAError):
            decode_ra(bytes(bad))

    def test_malformed_packets(self):
        with self.assertRaises(RAError):
            decode_ra(b"\x86\x00" + b"\x00" * 10)  # 类型不是 RA
        with self.assertRaises(RAError):
            decode_ra(b"")  # 空报文
        # 选项长度越界
        header = struct.pack("!BBHBBHII", 134, 0, 0, 64, 0, 1800, 0, 0)
        evil = header + bytes([3, 9, 64, 0xC0])  # 声称 72 字节但报文没有
        # 先补正确校验和再破坏长度字段
        cksum = independent_checksum(self._build_pseudo(len(evil)) + evil)
        evil = evil[:2] + struct.pack("!H", cksum) + evil[4:]
        with self.assertRaises(RAError):
            decode_ra(evil)

    def test_lifetime_bounds(self):
        with self.assertRaises(RAError):
            PrefixOption(IPv6Network("2001:db8::/64"), -1, 0).encode()
        opt = PrefixOption(IPv6Network("2001:db8::/64"), 0xFFFFFFFF, 0)
        decoded = decode_ra(
            RouterAdvertisement(options=[opt]).encode()
        )
        self.assertEqual(decoded.options[0].valid_lifetime, 0xFFFFFFFF)


if __name__ == "__main__":
    unittest.main()
