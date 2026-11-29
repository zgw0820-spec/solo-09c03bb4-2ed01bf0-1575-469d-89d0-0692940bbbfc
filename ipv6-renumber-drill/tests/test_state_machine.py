"""换址状态机规则测试（不依赖 Web 层，直接驱动纯逻辑）。"""

import unittest
from ipaddress import IPv6Network

from ra_service.state import (
    PHASE_COMPLETED,
    PHASE_STABLE,
    PHASE_SWITCHED,
    AdvertisedPrefix,
    PrefixPlan,
    RenumberState,
    cap_view,
)


def make_state() -> RenumberState:
    return RenumberState(
        old_plan=PrefixPlan(IPv6Network("2001:db8:1::/64"), 30, 60),
        new_plan=PrefixPlan(IPv6Network("2001:db8:2::/64"), 40, 120),
    )


def mark_sent(s: RenumberState, now: float) -> None:
    """模拟一次"已获上游确认、按当前意图实发"的 RA。"""
    s.on_ra_sent(now, s.render_prefixes(now))


class StateMachineTest(unittest.TestCase):
    def test_stable_only_advertises_old(self):
        s = make_state()
        mark_sent(s, 1000.0)
        views = s.render_prefixes(1001.0)
        self.assertEqual(len(views), 1)
        self.assertEqual(views[0].role, "old")
        self.assertEqual(views[0].valid_lifetime, 60)
        self.assertEqual(views[0].preferred_lifetime, 30)
        # 实发后固化承诺到期时刻
        self.assertEqual(s.old_commit_expiry, 1060.0)

    def test_switch_requires_prior_sent_ra(self):
        s = make_state()
        with self.assertRaises(RuntimeError):
            s.switch(1000.0)
        mark_sent(s, 1000.0)
        s.switch(1005.0)
        self.assertEqual(s.phase, PHASE_SWITCHED)

    def test_switched_ra_shape_and_old_preferred_zero(self):
        s = make_state()
        mark_sent(s, 1000.0)  # 承诺 old valid 到 1060
        s.switch(1010.0)
        views = s.render_prefixes(1020.0)
        self.assertEqual([v.role for v in views], ["old", "new"])
        old, new = views
        self.assertEqual(old.preferred_lifetime, 0)
        # 旧 valid 按承诺到期时刻递减：1060-1020=40，而不是配置的 60
        self.assertEqual(old.valid_lifetime, 40)
        # 新前缀首份实发前给全寿命（意图值，实发前仍须经上游确认封顶）
        self.assertEqual((new.valid_lifetime, new.preferred_lifetime), (120, 40))

    def test_old_valid_never_extends_and_counts_down(self):
        s = make_state()
        mark_sent(s, 1000.0)  # 承诺到 1060
        mark_sent(s, 1030.0)  # stable 期续期 -> 承诺到 1090
        s.switch(1040.0)
        # 切换后无论发多少份，到期时刻锁定 1090，寿命只减不增
        self.assertEqual(s.render_prefixes(1041.0)[0].valid_lifetime, 49)
        mark_sent(s, 1050.0)
        self.assertEqual(s.render_prefixes(1060.0)[0].valid_lifetime, 30)
        mark_sent(s, 1070.0)
        self.assertEqual(s.render_prefixes(1085.0)[0].valid_lifetime, 5)
        # 到期时刻撤旧
        self.assertTrue(s.tick_expiry(1090.0))
        self.assertEqual(s.phase, PHASE_COMPLETED)
        views = s.render_prefixes(1090.0)
        self.assertEqual([v.role for v in views], ["new"])

    def test_switch_after_old_expiry_rejected(self):
        s = make_state()
        mark_sent(s, 1000.0)  # 1060 到期
        ok, _ = s.can_switch(1061.0)
        self.assertFalse(ok)

    def test_new_prefix_lifetime_counts_from_first_send(self):
        s = make_state()
        mark_sent(s, 1000.0)
        s.switch(1010.0)
        mark_sent(s, 1010.0)  # 新前缀首次实发
        self.assertEqual(s.new_first_sent_at, 1010.0)
        self.assertEqual(s.new_commit_expiry, 1130.0)
        views = s.render_prefixes(1040.0)
        new = next(v for v in views if v.role == "new")
        self.assertEqual(new.valid_lifetime, 120 - 30)
        self.assertEqual(new.preferred_lifetime, 40 - 30)

    def test_new_prefix_waits_for_first_send_not_registration(self):
        """已确认的新路由在首份 RA 前不起算寿命；首份实发仍给全寿命。"""
        s = make_state()
        mark_sent(s, 1000.0)
        s.switch(1010.0)  # 模拟路由登记/确认时刻
        # 距登记已过 25 秒但从未实发过新前缀 RA
        views = s.render_prefixes(1035.0)
        new = next(v for v in views if v.role == "new")
        self.assertEqual((new.valid_lifetime, new.preferred_lifetime), (120, 40))
        # 首份实发此刻才起算
        mark_sent(s, 1035.0)
        self.assertEqual(s.new_first_sent_at, 1035.0)
        views = s.render_prefixes(1035.0)
        new = next(v for v in views if v.role == "new")
        self.assertEqual(new.valid_lifetime, 120)

    def test_zero_lifetime_send_does_not_start_new_lifetime(self):
        """零确认导致的 0 寿命 RA 不做起算点；确认恢复后首份正寿命 RA 起算。"""
        s = make_state()
        mark_sent(s, 1000.0)
        s.switch(1010.0)
        zero = AdvertisedPrefix(s.new_plan.prefix, 0, 0, "new")
        s.on_ra_sent(1010.0, [zero])
        self.assertIsNone(s.new_first_sent_at)
        self.assertIsNone(s.new_commit_expiry)
        # 之后确认恢复，正寿命 RA 正常起算
        mark_sent(s, 1020.0)
        self.assertEqual(s.new_first_sent_at, 1020.0)
        self.assertEqual(s.new_commit_expiry, 1140.0)

    def test_completed_only_new_prefix(self):
        s = make_state()
        mark_sent(s, 1000.0)
        s.switch(1010.0)
        mark_sent(s, 1010.0)
        s.tick_expiry(1090.0)
        views = s.render_prefixes(1095.0)
        self.assertEqual(len(views), 1)
        self.assertEqual(views[0].role, "new")
        self.assertEqual(s.phase, PHASE_COMPLETED)


class CapViewTest(unittest.TestCase):
    def _view(self, valid: int = 100, pref: int = 40) -> AdvertisedPrefix:
        return AdvertisedPrefix(
            prefix=IPv6Network("2001:db8:9::/64"),
            valid_lifetime=valid,
            preferred_lifetime=pref,
            role="new",
        )

    def test_no_confirmation_means_zero_advertisement(self):
        out = cap_view(self._view(), now=1000.0, confirmed_expiry=None)
        self.assertEqual((out.valid_lifetime, out.preferred_lifetime), (0, 0))

    def test_confirmation_longer_keeps_intended(self):
        out = cap_view(self._view(), now=1000.0, confirmed_expiry=1200.0)
        self.assertEqual((out.valid_lifetime, out.preferred_lifetime), (100, 40))

    def test_confirmation_shorter_caps_both_lifetimes(self):
        # 上游只确认保留 25 秒：通告不得超出
        out = cap_view(self._view(), now=1000.0, confirmed_expiry=1025.0)
        self.assertEqual(out.valid_lifetime, 25)
        self.assertEqual(out.preferred_lifetime, 25)

    def test_expired_confirmation_caps_to_zero(self):
        out = cap_view(self._view(), now=1000.0, confirmed_expiry=999.0)
        self.assertEqual((out.valid_lifetime, out.preferred_lifetime), (0, 0))


if __name__ == "__main__":
    unittest.main()
