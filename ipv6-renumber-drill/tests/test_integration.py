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
        # ra 服务用带 lifespan 的 TestClient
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
        # 复位上游面控
        self.up_client.post("/control/reject-new", params={"reject": False})
        self.up_client.post("/control/commit-failure", params={"fail": False})
        self.up_client.post("/control/max-retention")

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

    def _upstream_routes(self) -> dict[str, dict]:
        routes = self.up_client.get("/routes").json()["routes"]
        return {rt["prefix"]: rt for rt in routes}

    def _ra_lifetimes(self, solicit_body: dict) -> dict[str, tuple[int, int]]:
        return {
            o["prefix"]: (o["valid_lifetime"], o["preferred_lifetime"])
            for o in solicit_body["prefix_options"]
        }

    # ------------------------------------------------------------------

    def test_full_renumber_lifecycle(self):
        # 登记后尚未实发 RA：上游旧路由无保留承诺，清扫不得撤它
        self.assertIsNone(self._upstream_routes()[self.cfg["old_prefix"]]["commit_expiry_mono"])
        self.assertEqual(
            self.up_client.post("/routes/expire-sweep").json()["swept"], []
        )

        # 1) 切换前：终端只收到旧前缀；实发同时向上游确认 40 秒保留
        r = self.term_client.post("/solicit")
        self.assertEqual(r.status_code, 200)
        opts = r.json()["prefix_options"]
        self.assertEqual(len(opts), 1)
        self.assertEqual(opts[0]["prefix"], self.cfg["old_prefix"])
        self.assertEqual(opts[0]["preferred_lifetime"], 20)
        old_route = self._upstream_routes()[self.cfg["old_prefix"]]
        self.assertTrue(old_route["committed"])
        self.assertEqual(old_route["valid_remaining_seconds"], 40)

        status = self.term_client.get("/status").json()
        self.assertEqual(len(status["addresses"]), 1)
        self.assertEqual(status["addresses"][0]["state"], "preferred")

        # 2) 触发换址：上游确认成功；新路由登记但不起算寿命
        r = self.ra_client.post("/renumber/start")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["phase"], "switched")
        new_route = self._upstream_routes()[self.cfg["new_prefix"]]
        self.assertTrue(new_route["accepted"])
        self.assertFalse(new_route["committed"])
        self.assertIsNone(new_route["commit_expiry_mono"])

        # 上游此时有两条 active 路由，且清扫一条都不能动
        routes = self.up_client.get("/routes").json()["routes"]
        self.assertEqual(len(routes), 2)
        self.assertTrue(all(rt["status"] == "active" for rt in routes))
        sweep = self.up_client.post("/routes/expire-sweep").json()
        self.assertEqual(sweep["swept"], [])
        self.assertIn(new_route["route_id"], sweep["retained_uncommitted"])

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
        # 新前缀寿命从这份首发 RA 起算，给全寿命
        self.assertEqual((new_o["valid_lifetime"], new_o["preferred_lifetime"]), (90, 30))
        # 新路由此刻才获得保留确认、开始计寿命
        new_route = self._upstream_routes()[self.cfg["new_prefix"]]
        self.assertTrue(new_route["committed"])
        self.assertEqual(new_route["valid_remaining_seconds"], 90)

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

        # 上游旧路由已被 DELETE 撤掉；上游自身清扫结论一致（已 withdrawn 不重复处理）
        routes = self._upstream_routes()
        self.assertEqual(routes[self.cfg["old_prefix"]]["status"], "withdrawn")
        self.assertEqual(routes[self.cfg["new_prefix"]]["status"], "active")

        # 终端旧地址最终失效删除
        self.clock.advance(1)
        status = self.term_client.get("/status").json()
        self.assertEqual(len(status["addresses"]), 1)
        self.assertEqual(status["addresses"][0]["prefix"], self.cfg["new_prefix"])

    def test_sweep_keeps_confirmed_new_route_until_first_new_prefix_ra(self):
        """已确认的新路由在首份新前缀 RA 发出前，即使超过登记寿命也不得被清扫。"""
        cfg = dict(self.cfg, old_valid_lifetime=300)
        self.ra_client.post("/admin/configure", json=cfg)
        self.term_client.post("/solicit")  # 旧 RA 实发，旧承诺到 10300
        self.ra_client.post("/renumber/start")
        rid_new = self._upstream_routes()[cfg["new_prefix"]]["route_id"]

        # 推进到"按登记时刻算寿命"早已到期的时刻（登记寿命 90s，已过 95s）
        self.clock.advance(95)  # 10095
        sweep = self.up_client.post("/routes/expire-sweep").json()
        self.assertEqual(sweep["swept"], [])  # 新路由未确认保留 => 必须保留
        self.assertIn(rid_new, sweep["retained_uncommitted"])
        self.assertEqual(self._upstream_routes()[cfg["new_prefix"]]["status"], "active")

        # 首份新前缀 RA 实发：寿命此刻才起算（90s => 10185）
        r = self.term_client.post("/solicit").json()
        new_o = next(o for o in r["prefix_options"] if o["prefix"] == cfg["new_prefix"])
        self.assertEqual(new_o["valid_lifetime"], 90)

        # 起算后未到期，清扫仍保留
        self.clock.advance(80)  # 10175
        self.assertEqual(self.up_client.post("/routes/expire-sweep").json()["swept"], [])
        # 确认期限到期后，清扫能够撤路
        self.clock.advance(130)  # 10305：旧(10300)、新(10185)承诺均到期
        swept = self.up_client.post("/routes/expire-sweep").json()["swept"]
        by_id = {rt["route_id"]: rt["prefix"] for rt in self.up_client.get("/routes").json()["routes"]}
        swept_prefixes = {by_id[i] for i in swept}
        self.assertEqual(
            swept_prefixes, {cfg["old_prefix"], cfg["new_prefix"]}
        )

    def test_advertisement_never_exceeds_upstream_confirmation(self):
        # ---- 段 A：stable 期即被封顶，验证零超额通告与状态机按实发寿命记账 ----
        self.up_client.post("/control/max-retention", params={"seconds": 10})
        r = self.term_client.post("/solicit").json()
        lifetimes = self._ra_lifetimes(r)
        # 网管配置 40/20，但只确认到 10 秒：通告不得超出
        self.assertEqual(lifetimes[self.cfg["old_prefix"]], (10, 10))
        state = self.ra_client.get("/state").json()
        last_old = next(
            c for c in state["upstream_confirmation"]["last_confirmations"]
            if c["role"] == "old"
        )
        self.assertTrue(last_old["capped"])
        self.assertEqual(last_old["granted_retention_seconds"], 10)
        # 状态机按"实发"寿命记账：切换前承诺到期 = 10000+10
        self.assertEqual(state["old_commit_expiry_epoch"], 10010.0)

        self.ra_client.post("/renumber/start")
        self.clock.advance(5)  # 10005：承诺 10010 还剩 5 秒
        r = self.term_client.post("/solicit").json()
        lifetimes = self._ra_lifetimes(r)
        # 新前缀配置 90/30，只能通告确认到的 10 秒
        self.assertEqual(lifetimes[self.cfg["new_prefix"]], (10, 10))
        # 旧前缀：意图剩余 5 秒、本次确认也只给 5 秒 => 5 秒（不超出任何一侧）
        self.assertEqual(lifetimes[self.cfg["old_prefix"]], (5, 0))

        # 取消封顶，重新配置进入干净的完整生命周期，验证恢复后给全量
        self.up_client.post("/control/max-retention")
        r = self.ra_client.post("/admin/configure", json=self.cfg)
        self.assertEqual(r.status_code, 200, r.text)
        self.term_client.post("/reset")
        self.term_client.post("/solicit")  # t≈10005，旧承诺 40 秒
        self.ra_client.post("/renumber/start")
        self.clock.advance(5)  # 10010
        r = self.term_client.post("/solicit").json()
        lifetimes = self._ra_lifetimes(r)
        # 旧意图剩余 35，上游全量确认 => 35；新前缀首发给全量 90
        self.assertEqual(lifetimes[self.cfg["old_prefix"]], (35, 0))
        self.assertEqual(lifetimes[self.cfg["new_prefix"]], (90, 30))

    def test_commit_failure_falls_back_to_prior_confirmation(self):
        # 首份 RA 正常确认 40 秒（承诺到期 10040）
        self.term_client.post("/solicit")
        # 之后上游确认故障
        self.up_client.post("/control/commit-failure", params={"fail": True})
        self.clock.advance(2)  # 10002
        r = self.term_client.post("/solicit").json()
        lifetimes = self._ra_lifetimes(r)
        # 未获新确认 => 沿用旧承诺：10040-10002=38，而不是刷新成配置的 40
        self.assertEqual(lifetimes[self.cfg["old_prefix"]], (38, 20))
        # 当次 RA 的确认明细必须记录失败与回退
        state = self.ra_client.get("/state").json()
        failed = [
            c for c in state["upstream_confirmation"]["last_confirmations"]
            if not c["committed"]
        ]
        self.assertTrue(failed)
        self.assertTrue(failed[-1]["fallback_to_prior_confirmation"])

        # 故障恢复：新确认可再次刷新承诺
        self.up_client.post("/control/commit-failure", params={"fail": False})
        self.clock.advance(1)  # 10003
        r = self.term_client.post("/solicit").json()
        self.assertEqual(
            self._ra_lifetimes(r)[self.cfg["old_prefix"]], (40, 20)
        )

    def test_commit_failure_without_prior_confirmation_advertises_zero(self):
        # 从未成功确认过保留 => 网关只能发 0 寿命，绝不超额承诺
        self.up_client.post("/control/commit-failure", params={"fail": True})
        r = self.term_client.post("/solicit").json()
        lifetimes = self._ra_lifetimes(r)
        self.assertEqual(lifetimes[self.cfg["old_prefix"]], (0, 0))
        # 终端本地解码结果同样是 0（只信任原始字节）
        hist = self.term_client.get("/ra-history").json()["history"][-1]
        self.assertEqual(hist["prefix_options"][0]["valid_lifetime"], 0)
        # 上游侧没有任何承诺，清扫保留
        sweep = self.up_client.post("/routes/expire-sweep").json()
        self.assertEqual(sweep["swept"], [])

    def test_old_prefix_keeps_latest_pre_switch_commitment_under_post_switch_cap(self):
        """换址后旧前缀沿用切换前已实发承诺的最晚期限；切换后短确认只封顶渲染，
        不改变状态机的撤旧时点。"""
        cfg = dict(self.cfg, old_preferred_lifetime=30, old_valid_lifetime=60)
        self.ra_client.post("/admin/configure", json=cfg)
        self.term_client.post("/solicit")  # t=10000，旧承诺到期 10060
        self.clock.advance(10)
        self.ra_client.post("/renumber/start")  # t=10010
        # 切换后上游只肯给 5 秒保留
        self.up_client.post("/control/max-retention", params={"seconds": 5})
        self.clock.advance(10)  # 10020
        r = self.term_client.post("/solicit").json()
        old_o = next(o for o in r["prefix_options"] if o["prefix"] == cfg["old_prefix"])
        new_o = next(o for o in r["prefix_options"] if o["prefix"] == cfg["new_prefix"])
        # 旧路由在切换前已确认保留到 10060：切换后的短确认不得回溯缩短，
        # 网关与上游都按 max 记账，旧前缀仍可通告 10060-10020=40 秒
        self.assertEqual(old_o["valid_lifetime"], 40)
        # 新前缀此时才首次申请确认，直接被压到 5 秒
        self.assertEqual(new_o["valid_lifetime"], 5)
        # 状态机的撤旧时点仍锁定在切换前承诺 10060
        state = self.ra_client.get("/state").json()
        self.assertEqual(state["old_commit_expiry_epoch"], 10060.0)
        self.assertEqual(state["phase"], "switched")
        # 上游自身记账同样不缩短既有承诺
        old_route = self._upstream_routes()[cfg["old_prefix"]]
        self.assertEqual(old_route["valid_remaining_seconds"], 40)
        self.up_client.post("/control/max-retention")
        # 切换前承诺（10060）未到期前，清扫不得撤旧路由
        self.clock.advance(10)  # 10030
        sweep = self.up_client.post("/routes/expire-sweep").json()
        self.assertNotIn(old_route["route_id"], sweep["swept"])
        # 到 10060 切换前承诺到期，状态机转 completed 并撤旧
        self.clock.advance(30)  # 10060
        self.assertTrue(self.ra_client.post("/admin/tick").json()["became_completed"])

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
        # 切换前生成一份 RA 暂存（不发送、不申请保留确认）
        staged = self.ra_client.post("/outbox/stage").json()
        self.assertEqual(staged["phase_at_creation"], "stable")
        self.assertEqual(self.ra_client.get("/outbox").json()["pending"][0]["phase_at_creation"], "stable")

        # 发生切换（旧承诺 10040 到期，留足 flush 时间窗口）
        self.ra_client.post("/renumber/start")
        self.clock.advance(5)  # 10005，仍在旧承诺窗口内

        # flush：暂存 RA 在发送时走完整管线（上游确认 -> 按 switched 规则重渲染）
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
        # flush 发送同样取得了新路由的保留确认
        self.assertTrue(self._upstream_routes()[self.cfg["new_prefix"]]["committed"])

    def test_garbage_ra_is_rejected_by_terminal(self):
        r = self.term_client.post("/decode", json={"ra_hex": "deadbeef"})
        self.assertEqual(r.status_code, 422)


if __name__ == "__main__":
    unittest.main()
