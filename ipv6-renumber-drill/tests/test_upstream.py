"""上游路由模拟器测试：登记不起算寿命、commit 确认、到期清扫规则。"""

import time
import unittest

from fastapi.testclient import TestClient

from upstream.app import _routes as upstream_routes
from upstream.app import app as up


class FakeClock:
    def __init__(self) -> None:
        self.t = 5_000.0

    def now(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class UpstreamTest(unittest.TestCase):
    def setUp(self) -> None:
        upstream_routes.clear()
        self.clock = FakeClock()
        self._orig = time.monotonic
        time.monotonic = self.clock.now
        self.client = TestClient(up)
        # 复位面控开关
        self.client.post("/control/reject-new", params={"reject": False})
        self.client.post("/control/commit-failure", params={"fail": False})
        self.client.post("/control/max-retention")  # 取消封顶

    def tearDown(self) -> None:
        time.monotonic = self._orig

    def _create(self, role: str = "old", valid: int = 40) -> str:
        prefix = "2001:db8:aaaa::/64" if role == "old" else "2001:db8:bbbb::/64"
        r = self.client.post(
            "/routes",
            json={
                "prefix": prefix,
                "role": role,
                "preferred_lifetime": 20,
                "valid_lifetime": valid,
            },
        )
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()["route_id"]

    def test_registration_does_not_start_lifetime(self):
        rid = self._create()
        body = self.client.get(f"/routes/{rid}").json()
        self.assertIsNone(body["commit_expiry_mono"])
        # 无论时间推进多少，未获确认的路由清扫时必须保留
        self.clock.advance(9999)
        sweep = self.client.post("/routes/expire-sweep").json()
        self.assertEqual(sweep["swept"], [])
        self.assertEqual(sweep["retained_uncommitted"], [rid])
        self.assertEqual(self.client.get(f"/routes/{rid}").json()["status"], "active")

    def test_commit_starts_lifetime_and_sweep_withdraws_after_expiry(self):
        rid = self._create(valid=40)
        r = self.client.post(
            f"/routes/{rid}/commit", json={"retention_seconds": 40}
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["granted_retention_seconds"], 40)
        self.assertFalse(r.json()["capped"])
        # 到期前清扫不动它
        self.clock.advance(39)
        self.assertEqual(self.client.post("/routes/expire-sweep").json()["swept"], [])
        # 到期后清扫撤路
        self.clock.advance(1)
        self.assertEqual(self.client.post("/routes/expire-sweep").json()["swept"], [rid])
        self.assertEqual(self.client.get(f"/routes/{rid}").json()["status"], "withdrawn")

    def test_max_retention_caps_commit(self):
        rid = self._create(valid=300)
        self.client.post("/control/max-retention", params={"seconds": 25})
        r = self.client.post(
            f"/routes/{rid}/commit", json={"retention_seconds": 300}
        ).json()
        self.assertEqual(r["granted_retention_seconds"], 25)
        self.assertTrue(r["capped"])
        self.assertEqual(r["valid_remaining_seconds"], 25)
        self.client.post("/control/max-retention")  # 取消封顶
        # 取消后新的确认可给全量，且只延长不缩短
        r = self.client.post(
            f"/routes/{rid}/commit", json={"retention_seconds": 300}
        ).json()
        self.assertEqual(r["granted_retention_seconds"], 300)
        self.assertFalse(r["capped"])

    def test_commit_never_shortens_prior_commitment(self):
        rid = self._create()
        self.client.post(f"/routes/{rid}/commit", json={"retention_seconds": 40})
        first_expiry = self.client.get(f"/routes/{rid}").json()["commit_expiry_mono"]
        self.clock.advance(10)
        # 更短的新确认不得缩短既有承诺
        self.client.post(f"/routes/{rid}/commit", json={"retention_seconds": 5})
        second_expiry = self.client.get(f"/routes/{rid}").json()["commit_expiry_mono"]
        self.assertEqual(second_expiry, first_expiry)

    def test_commit_failure_injection(self):
        rid = self._create()
        self.client.post("/control/commit-failure", params={"fail": True})
        r = self.client.post(
            f"/routes/{rid}/commit", json={"retention_seconds": 40}
        )
        self.assertEqual(r.status_code, 503)
        # 确认失败：未留下任何承诺，清扫仍保留
        self.assertIsNone(self.client.get(f"/routes/{rid}").json()["commit_expiry_mono"])
        sweep = self.client.post("/routes/expire-sweep").json()
        self.assertEqual(sweep["retained_uncommitted"], [rid])

    def test_rejected_new_route(self):
        self.client.post("/control/reject-new", params={"reject": True})
        r = self.client.post(
            "/routes",
            json={
                "prefix": "2001:db8:bbbb::/64",
                "role": "new",
                "preferred_lifetime": 1,
                "valid_lifetime": 2,
            },
        )
        self.assertEqual(r.status_code, 502)
        self.client.post("/control/reject-new", params={"reject": False})


if __name__ == "__main__":
    unittest.main()
