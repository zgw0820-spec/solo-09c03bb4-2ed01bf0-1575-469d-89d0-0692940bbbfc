"""端到端集成测试：上游 + RA 服务 + 终端，全部走 ASGI 应用内调用。"""

import time
import unittest

import httpx
from fastapi.testclient import TestClient

import terminal.app as term_app
import upstream.app as up_app
from common.http_clients import set_test_transports
from ra_service.app import app as ra_app
from terminal.app import term
from upstream.app import _routes as upstream_routes
from upstream.app import app as up


class FakeClock:
    """统一驱动三个服务的 monotonic 时钟（真实毫秒级演练会很短）。"""

    def __init__(self) -> None:
        self.t = 10_000.0

    def now(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class IntegrationTest(unittest.TestCase):
    def setUp(self) -> None:
        upstream_routes.clear()
        self.clock = FakeClock()
        self._orig_monotonic = time.monotonic
        time.monotonic = self.clock.now

        # 三个 ASGI 应用用内存 transport 互联，不监听任何端口
        self.up_client = TestClient(up)
        self.term_client = TestClient(term_app.app)
        # ra 服务用带 lifespan 的 TestClient，启动后台到期任务
        self.ra_client = TestClient(ra_app)
        self.ra_client.__enter__()
        # 服务间 HTTP 调用全部走内存 ASGI，不监听端口
        set_test_transports(
            {
                "http://upstream:8081": httpx.ASGITransport(app=up_app.app),
                "http://ra-service:8080": httpx.ASGITransport(app=ra_app),
            }
        )
        # 终端寿命记账用同一时钟
        term.addresses.clear()
        term.ra_history.clear()

        self.cfg = {
            "old_prefix": "2001:db8:aaaa::/64",
            "new_prefix": "2001:db8:bbbb::/64",
            "old_preferred_lifetime": 20,
            "old_valid_lifetime": 40,
            "new_preferred_lifetime": 30,
            "new_valid_lifetime": 90,
        }
        r = self.ra_client.post("/admin/configure", json=self.cfg)
        self.assertEqual(r.status_code, 200, r.text)

    def tearDown(self) -> None:
        self.ra_client.__exit__(None, None, None)
        set_test_transports(None)
        time.monotonic = self._orig_monotonic

    # ------------------------------------------------------------------

    def test_full_renumber_lifecycle(self):
        # 1) 切换前：终端只收到旧前缀
        r = self.term_client.post("/solicit")
        self.assertEqual(r.status_code, 200)
        opts = r.json()["prefix_options"]
        self.assertEqual(len(opts), 1)
        self.assertEqual(opts[0]["prefix"], self.cfg["old_prefix"])
        self.assertEqual(opts[0]["preferred_lifetime"], 20)

        status = self.term_client.get("/status").json()
        self.assertEqual(len(status["addresses"]), 1)
        self.assertEqual(status["addresses"][0]["state"], "preferred")

        # 2) 触发换址：上游确认成功
        r = self.ra_client.post("/renumber/start")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["phase"], "switched")

        # 上游此时有两条 active 路由
        routes = self.up_client.get("/routes").json()["routes"]
        self.assertEqual(len(routes), 2)
        self.assertTrue(all(rt["status"] == "active" for rt in routes))

        # 3) 切换后同一份 RA：新前缀首选 + 旧前缀 preferred=0、valid 递减
        self.clock.advance(5)
        r = self.term_client.post("/solicit").json()
        self.assertEqual(len(r["prefix_options"]), 2)
        old_o = next(o for o in r["prefix_options"]
                     if o["prefix"] == self.cfg["old_prefix"])
        new_o = next(o for o in r["prefix_options"] if o["prefix"] == self.cfg["new_prefix"])
        self.assertEqual(old_o["preferred_lifetime"], 0)
        # 旧承诺：首份 RA 在 10000 发出、valid=40 => 10040 到期；现在 10005
        self.assertEqual(old_o["valid_lifetime"], 35)
        self.assertEqual((new_o["valid_lifetime"], new_o["preferred_lifetime"]), (90, 30))

        # 终端侧旧地址降级 deprecated（旧会话仍可走原路），新地址 preferred
        status = self.term_client.get("/status").json()
        states = {a["prefix"]: a["state"] for a in status["addresses"]}
        self.assertEqual(states[self.cfg["old_prefix"]], "deprecated")
        self.assertEqual(states[self.cfg["new_prefix"]], "preferred")

        # 4) 旧 valid 继续按承诺时刻递减，不受新 RA 延长
        self.clock.advance(10)  # 10015
        r = self.term_client.post("/solicit").json()
        old_o = next(o for o in r["prefix_options"] if o["prefix"] == self.cfg["old_prefix"])
        self.assertEqual(old_o["valid_lifetime"], 25)

        # 5) 到 10040 旧前缀到期：后台 tick 撤旧路由，RA 只剩新前缀
        self.clock.advance(25)  # 10040
        tick = self.ra_client.post("/admin/tick").json()
        self.assertTrue(tick["became_completed"])
        r = self.term_client.post("/solicit").json()
        self.assertEqual(len(r["prefix_options"]), 1)
        self.assertEqual(r["prefix_options"][0]["prefix"], self.cfg["new_prefix"])

        # 上游旧路由已被 DELETE 撤掉
        routes = self.up_client.get("/routes").json()["routes"]
        by_prefix = {rt["prefix"]: rt["status"] for rt in routes}
        self.assertEqual(by_prefix[self.cfg["old_prefix"]], "withdrawn")
        self.assertEqual(by_prefix[self.cfg["new_prefix"]], "active")

        # 终端旧地址最终失效删除
        self.clock.advance(1)
        status = self.term_client.get("/status").json()
        self.assertEqual(len(status["addresses"]), 1)
        self.assertEqual(status["addresses"][0]["prefix"], self.cfg["new_prefix"])

    def test_upstream_failure_keeps_original_advertisement(self):
        # 先实发一份 RA，建立旧前缀寿命承诺（切换前置条件）
        self.term_client.post("/solicit")
        # 注入上游故障：新路由确认失败
        self.up_client.post("/control/reject-new", params={"reject": True})
        r = self.ra_client.post("/renumber/start")
        self.assertEqual(r.status_code, 502)
        self.assertIn("保持原通告不变", r.json()["detail"])

        # 阶段仍为 stable，终端 RA 仍是原样（仅旧前缀、preferred 非零）
        self.assertEqual(self.ra_client.get("/state").json()["phase"], "stable")
        r = self.term_client.post("/solicit").json()
        self.assertEqual(len(r["prefix_options"]), 1)
        self.assertEqual(r["prefix_options"][0]["preferred_lifetime"], 20)

        # 故障恢复后切换成功
        self.up_client.post("/control/reject-new", params={"reject": False})
        r = self.ra_client.post("/renumber/start")
        self.assertEqual(r.status_code, 200)
        r = self.term_client.post("/solicit").json()
        self.assertEqual(len(r["prefix_options"]), 2)

    def test_staged_ra_before_switch_follows_post_switch_rules(self):
        # 先实发一份 RA 建立旧前缀寿命承诺（切换前置条件）
        self.term_client.post("/solicit")
        # 切换前生成一份 RA 暂存（不发送）
        staged = self.ra_client.post("/outbox/stage").json()
        self.assertEqual(staged["phase_at_creation"], "stable")
        self.assertEqual(self.ra_client.get("/outbox").json()["pending"][0]["phase_at_creation"], "stable")

        # 发生切换
        self.ra_client.post("/renumber/start")

        # flush：暂存 RA 在发送时按 switched 规则重渲染
        out = self.ra_client.post("/outbox/flush").json()
        self.assertEqual(out["flushed"], 1)
        item = out["items"][0]
        self.assertTrue(item["resent_with_current_rules"])
        self.assertEqual(item["sent_phase"], "switched")

        # 解码实际发出的字节验证内容
        decoded = self.term_client.post("/decode", json={"ra_hex": item["ra_hex"]}).json()
        self.assertEqual(len(decoded["prefix_options"]), 2)
        old_o = next(o for o in decoded["prefix_options"] if o["prefix"] == self.cfg["old_prefix"])
        self.assertEqual(old_o["preferred_lifetime"], 0)

    def test_garbage_ra_is_rejected_by_terminal(self):
        r = self.term_client.post("/decode", json={"ra_hex": "deadbeef"})
        self.assertEqual(r.status_code, 422)


if __name__ == "__main__":
    unittest.main()
