import os
import tempfile
import unittest

from dhcpv6pd import (Event, LeaseState, LeaseStore, MsgType, PDEngine,
                      RouteAdvert)

POOL = ["2001:db8::/48"]
LINK_A = "relay-A/eth0"
LINK_B = "relay-B/eth1"


def handoff(engine, duid, iaid=1, link=LINK_A, t0=0, valid=60, preferred=30,
            prefix=None, xid=1):
    """Solicit + Advertise + Request + Reply four-way exchange."""
    return [
        Event(t0, MsgType.SOLICIT, duid=duid, iaid=iaid, prefix=prefix,
              preferred_lifetime=preferred, valid_lifetime=valid,
              relay_link=link, xid=xid),
        Event(t0, MsgType.ADVERTISE, duid=duid, iaid=iaid, xid=xid),
        Event(t0, MsgType.REQUEST, duid=duid, iaid=iaid, prefix=prefix,
              preferred_lifetime=preferred, valid_lifetime=valid,
              relay_link=link, xid=xid),
        Event(t0, MsgType.REPLY, duid=duid, iaid=iaid, xid=xid,
              preferred_lifetime=preferred, valid_lifetime=valid),
    ]


class TestRenew(unittest.TestCase):
    def test_renew_extends_ownership_without_conflict(self):
        engine = PDEngine(POOL, reclaim_grace=5)
        events = handoff(engine, "duid-cpe1", valid=60, preferred=30)
        events.append(Event(30, MsgType.RENEW, duid="duid-cpe1", iaid=1,
                            preferred_lifetime=30, valid_lifetime=60,
                            relay_link=LINK_A, xid=2))
        report = engine.run(events, horizon=100)
        lease = engine.store.get("duid-cpe1", 1)
        self.assertEqual(lease.valid_until, 90)
        prefix = lease.prefix
        # Ownership is continuous across the whole timeline.
        for t in range(0, 90):
            self.assertEqual(report["ownership"].get(t, {}).get(prefix),
                             "duid-cpe1", "slice %d lost owner" % t)
        self.assertEqual(report["conflicts"], [])
        # Without a further renew the lease expires at 90 and is
        # reclaimed at the safe point 90 + grace.
        self.assertEqual(lease.state, LeaseState.RECLAIMED)
        points = {p.prefix: p for p in report["reclaim_points"]}
        self.assertEqual(points[prefix].safe_at, 95)

    def test_renew_with_changed_duid_gets_nobinding(self):
        engine = PDEngine(POOL, reclaim_grace=5)
        events = handoff(engine, "duid-old", valid=40, preferred=20)
        # Client swapped DUID before renewing: no binding for the new DUID.
        events.append(Event(20, MsgType.RENEW, duid="duid-new", iaid=1,
                            preferred_lifetime=20, valid_lifetime=40,
                            relay_link=LINK_A, xid=2))
        engine.run(events, horizon=50)
        self.assertIsNone(engine.store.get("duid-new", 1))
        old = engine.store.get("duid-old", 1)
        # Old prefix stays owned until its valid lifetime expires.
        self.assertEqual(old.valid_until, 40)
        self.assertEqual(engine.ownership[39][old.prefix], "duid-old")
        self.assertNotIn(old.prefix, engine.ownership[41])


class TestRebind(unittest.TestCase):
    def test_rebind_keeps_prefix_until_valid_lifetime(self):
        engine = PDEngine(POOL, reclaim_grace=5)
        events = handoff(engine, "duid-cpe2", valid=50, preferred=25)
        # No Renew arrives; client Rebinds at T2.
        events.append(Event(40, MsgType.REBIND, duid="duid-cpe2", iaid=1,
                            preferred_lifetime=25, valid_lifetime=50,
                            relay_link=LINK_A, xid=3))
        report = engine.run(events, horizon=120)
        lease = engine.store.get("duid-cpe2", 1)
        self.assertEqual(lease.valid_until, 90)
        self.assertEqual(report["conflicts"], [])
        # Expires at 90, reclaimed only after the grace window.
        reclaim = [p for p in report["reclaim_points"]
                   if p.prefix == lease.prefix and p.reclaimed]
        self.assertEqual(len(reclaim), 1)
        self.assertEqual(reclaim[0].safe_at, 95)
        self.assertEqual(lease.state, LeaseState.RECLAIMED)

    def test_no_rebind_expires_and_reclaims(self):
        engine = PDEngine(POOL, reclaim_grace=10)
        events = handoff(engine, "duid-cpe3", valid=30, preferred=15)
        report = engine.run(events, horizon=60)
        lease = engine.store.get("duid-cpe3", 1)
        self.assertEqual(lease.state, LeaseState.RECLAIMED)
        points = {p.prefix: p for p in report["reclaim_points"]}
        self.assertEqual(points[lease.prefix].safe_at, 40)


class TestReclaimAndReuse(unittest.TestCase):
    def test_prefix_reclaimed_then_reassigned_without_conflict(self):
        engine = PDEngine(POOL, reclaim_grace=5)
        events = handoff(engine, "duid-a", valid=20, preferred=10, xid=1)
        report1 = engine.run(events, horizon=30)
        old_prefix = engine.store.get("duid-a", 1).prefix
        self.assertEqual(engine.store.get("duid-a", 1).state,
                         LeaseState.RECLAIMED)
        # Pool got the prefix back; a new device may receive it.
        events2 = handoff(engine, "duid-b", prefix=old_prefix, valid=30,
                          preferred=15, xid=10)
        for ev in events2:
            ev.time = 30
        report2 = engine.run(events2, horizon=70)
        self.assertEqual(engine.store.get("duid-b", 1).prefix, old_prefix)
        self.assertEqual(report2["conflicts"], [])
        self.assertEqual(engine.ownership[40][old_prefix], "duid-b")

    def test_duid_change_old_prefix_not_released_conflict(self):
        # The reported bug: client changes DUID before renewing, the old
        # IA_PD lease is never released, and the relay hands the same
        # prefix to another device -> return-route conflict.
        engine = PDEngine(POOL, reclaim_grace=5)
        events = handoff(engine, "duid-old", valid=60, preferred=30, xid=1)
        old_prefix = engine_prefix = None
        # Force-assign the same prefix to a second device via the relay
        # while the old lease is still valid.
        events.append(Event(10, MsgType.REQUEST, duid="duid-other", iaid=1,
                            prefix="__OLD__", preferred_lifetime=30,
                            valid_lifetime=60, relay_link=LINK_B, xid=7))
        # Resolve __OLD__ after the first exchange by pre-running solicit.
        pre = PDEngine(POOL, reclaim_grace=5)
        pre.run(handoff(pre, "duid-old", valid=60, preferred=30, xid=1),
                horizon=0)
        old_prefix = pre.store.get("duid-old", 1).prefix
        for ev in events:
            if ev.prefix == "__OLD__":
                ev.prefix = old_prefix
        # Second device also advertises a return route on the other link.
        events.append(Event(10, MsgType.ROUTE,
                            routes=[RouteAdvert(old_prefix, LINK_B, 10)]))
        report = engine.run(events, horizon=80)
        kinds = {c.kind for c in report["conflicts"]}
        self.assertIn("lease-overlap", kinds)
        self.assertIn("route-mismatch", kinds)
        conflicted = {c.prefix for c in report["conflicts"]}
        self.assertIn(old_prefix, conflicted)
        # Both owners show up during the overlap window.
        self.assertEqual(engine.ownership[20][old_prefix],
                         ["duid-old", "duid-other"])

    def test_safe_reclaim_point_reported_for_live_lease(self):
        engine = PDEngine(POOL, reclaim_grace=8)
        engine.run(handoff(engine, "duid-live", valid=50, preferred=25),
                   horizon=10)
        points = engine.safe_reclaim_points()
        live = [p for p in points if p.duid == "duid-live"]
        self.assertEqual(len(live), 1)
        self.assertFalse(live[0].reclaimed)
        self.assertEqual(live[0].safe_at, 58)


class TestDualRelay(unittest.TestCase):
    def test_same_prefix_on_two_relays_conflicts(self):
        engine = PDEngine(POOL, reclaim_grace=5)
        events = handoff(engine, "duid-r1", link=LINK_A, valid=60,
                         preferred=30, xid=1)
        engine.run(events, horizon=0)
        prefix = engine.store.get("duid-r1", 1).prefix
        # The same prefix is advertised as a route on both relay links.
        events = [
            Event(5, MsgType.ROUTE,
                  routes=[RouteAdvert(prefix, LINK_A, 5)]),
            Event(6, MsgType.ROUTE,
                  routes=[RouteAdvert(prefix, LINK_B, 6)]),
        ]
        report = engine.run(events, horizon=20)
        kinds = {c.kind for c in report["conflicts"]}
        self.assertIn("route-overlap", kinds)
        self.assertIn("route-mismatch", kinds)
        for c in report["conflicts"]:
            if c.kind == "route-overlap":
                self.assertEqual(sorted(c.links), sorted([LINK_A, LINK_B]))

    def test_distinct_prefixes_on_two_relays_no_conflict(self):
        engine = PDEngine(POOL, reclaim_grace=5)
        events = handoff(engine, "duid-r1", link=LINK_A, valid=60,
                         preferred=30, xid=1)
        events += handoff(engine, "duid-r2", link=LINK_B, valid=60,
                          preferred=30, xid=2)
        report = engine.run(events, horizon=30)
        self.assertEqual(report["conflicts"], [])
        p1 = engine.store.get("duid-r1", 1).prefix
        p2 = engine.store.get("duid-r2", 1).prefix
        self.assertNotEqual(p1, p2)


class TestLateReply(unittest.TestCase):
    def test_stale_reply_after_reclaim_is_ignored(self):
        engine = PDEngine(POOL, reclaim_grace=5)
        events = handoff(engine, "duid-x", valid=20, preferred=10, xid=1)
        engine.run(events, horizon=30)
        lease = engine.store.get("duid-x", 1)
        self.assertEqual(lease.state, LeaseState.RECLAIMED)
        # A Reply from the old exchange arrives long after reclamation.
        report = engine.run(
            [Event(40, MsgType.REPLY, duid="duid-x", iaid=1, xid=1,
                   preferred_lifetime=10, valid_lifetime=20)], horizon=45)
        self.assertEqual(lease.state, LeaseState.RECLAIMED)
        self.assertEqual(lease.valid_until, 20)
        self.assertTrue(any("late reply" in line for line in report["log"]))

    def test_older_xid_reply_does_not_extend_lease(self):
        engine = PDEngine(POOL, reclaim_grace=5)
        events = handoff(engine, "duid-y", valid=40, preferred=20, xid=5)
        engine.run(events, horizon=0)
        lease = engine.store.get("duid-y", 1)
        self.assertEqual(lease.valid_until, 40)
        report = engine.run(
            [Event(10, MsgType.REPLY, duid="duid-y", iaid=1, xid=2,
                   preferred_lifetime=20, valid_lifetime=40)], horizon=15)
        self.assertEqual(lease.valid_until, 40)
        self.assertTrue(any("stale reply" in line for line in report["log"]))


class TestPrefixSplitting(unittest.TestCase):
    def test_pool_splits_and_merges(self):
        engine = PDEngine(POOL, default_prefix_len=56)
        events = []
        for i in range(3):
            events += handoff(engine, "duid-%d" % i, iaid=1, valid=100,
                              preferred=50, xid=i + 1)
        engine.run(events, horizon=5)
        prefixes = [engine.store.get("duid-%d" % i, 1).prefix for i in range(3)]
        self.assertEqual(len(set(prefixes)), 3)
        for p in prefixes:
            self.assertTrue(p.endswith("/56"), p)
        # Release everything: pool must merge back to the original /48.
        for i in range(3):
            engine.handle(Event(10, MsgType.RELEASE, duid="duid-%d" % i,
                                iaid=1))
        engine.run([], horizon=20)
        self.assertEqual([str(n) for n in engine.pool.free], ["2001:db8::/48"])

    def test_unallocatable_range_reported(self):
        engine = PDEngine(["2001:db8::/56"], default_prefix_len=56)
        events = handoff(engine, "duid-1", valid=100, preferred=50, xid=1)
        # Pool holds a single /56; the second device cannot be served.
        events += handoff(engine, "duid-2", valid=100, preferred=50, xid=2)
        report = engine.run(events, horizon=10)
        self.assertEqual(len(report["unallocatable"]), 1)
        ua = report["unallocatable"][0]
        self.assertEqual(ua.prefix_len, 56)
        self.assertEqual(ua.reason, "pool-exhausted")
        self.assertIsNone(engine.store.get("duid-2", 1))


class TestPersistence(unittest.TestCase):
    def test_lease_store_survives_reload(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "leases.json")
            store = LeaseStore(path)
            engine = PDEngine(POOL, store=store)
            engine.run(handoff(engine, "duid-p", valid=60, preferred=30),
                       horizon=5)
            self.assertTrue(os.path.exists(path))

            reloaded = LeaseStore(path)
            lease = reloaded.get("duid-p", 1)
            self.assertIsNotNone(lease)
            self.assertEqual(lease.state, LeaseState.BOUND)
            self.assertEqual(lease.valid_until, 60)
            # A new engine on the reloaded store keeps ownership.
            engine2 = PDEngine(POOL, store=reloaded)
            report = engine2.run([], horizon=10)
            self.assertEqual(report["ownership"][10][lease.prefix], "duid-p")


if __name__ == "__main__":
    unittest.main()
