"""PD state machine, time-slice simulator and conflict analyzer."""

import ipaddress
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .model import Event, Lease, LeaseState, MsgType, RouteAdvert
from .pool import PrefixPool
from .store import LeaseStore


@dataclass
class Conflict(object):
    """Two overlapping prefixes owned/routed by different parties."""

    time: int
    prefix: str
    kind: str            # "lease-overlap" | "route-mismatch" | "route-overlap"
    owners: List[str] = field(default_factory=list)
    links: List[str] = field(default_factory=list)


@dataclass
class Unallocatable(object):
    """A delegation request the pool could not satisfy."""

    time: int
    prefix_len: int
    reason: str          # "pool-exhausted" | "fragmented"


@dataclass
class ReclaimPoint(object):
    """Time slice at which a prefix is safe to reclaim/reassign."""

    prefix: str
    duid: str
    safe_at: int
    reclaimed: bool


class PDEngine(object):
    """Drives leases through the PD state machine slice by slice.

    reclaim_grace: extra slices after valid lifetime expiry before a
    prefix may be reused; covers late Rebind/Reply delivery.
    """

    def __init__(self, pools, reclaim_grace=0, default_preferred=30,
                 default_valid=60, default_prefix_len=56, store=None):
        self.pool = PrefixPool(pools)
        self.store = store if store is not None else LeaseStore()
        self.reclaim_grace = reclaim_grace
        self.default_preferred = default_preferred
        self.default_valid = default_valid
        self.default_prefix_len = default_prefix_len

        self.now = 0
        self.routes = []            # type: List[RouteAdvert]
        self.log = []               # type: List[str]
        self.conflicts = []         # type: List[Conflict]
        self.unallocatable = []     # type: List[Unallocatable]
        self.reclaim_points = []    # type: List[ReclaimPoint]
        self.ownership = {}         # type: Dict[int, Dict[str, str]]
        self._conflict_seen = set()

    # ------------------------------------------------------------------ run

    def run(self, events, horizon):
        """Process events in time order and settle up to `horizon`."""
        for ev in sorted(events, key=lambda e: e.time):
            self._settle_to(ev.time)
            self.handle(ev)
            self._snapshot(ev.time)
        self._settle_to(horizon)
        return self.report()

    def _settle_to(self, t):
        while self.now < t:
            self.now += 1
            self._expire_and_reclaim()
            self._snapshot(self.now)

    def _expire_and_reclaim(self):
        for lease in self.store.all():
            if lease.state in LeaseState.ACTIVE + (LeaseState.OFFERED,) \
                    and lease.valid_until <= self.now:
                lease.state = LeaseState.EXPIRED
                lease.note("expired@%d" % self.now)
                self._log("lease %s (%s) expired" % (lease.prefix, lease.duid))
                self.store.put(lease)
            if lease.state in (LeaseState.EXPIRED, LeaseState.RELEASED):
                safe_at = lease.valid_until + self.reclaim_grace
                if safe_at <= self.now:
                    lease.state = LeaseState.RECLAIMED
                    lease.note("reclaimed@%d" % self.now)
                    if not self.pool.contains_free(lease.network()):
                        self.pool.release(lease.network())
                    self.reclaim_points.append(ReclaimPoint(
                        prefix=lease.prefix, duid=lease.duid,
                        safe_at=safe_at, reclaimed=True))
                    self._log("lease %s (%s) reclaimed at safe point %d"
                              % (lease.prefix, lease.duid, safe_at))
                    self.store.put(lease)

    # -------------------------------------------------------------- messages

    def handle(self, ev):
        handler = {
            MsgType.SOLICIT: self._on_solicit,
            MsgType.ADVERTISE: self._on_advertise,
            MsgType.REQUEST: self._on_request,
            MsgType.RENEW: self._on_renew_or_rebind,
            MsgType.REBIND: self._on_renew_or_rebind,
            MsgType.REPLY: self._on_reply,
            MsgType.RELEASE: self._on_release,
            MsgType.ROUTE: self._on_route,
        }.get(ev.msg)
        if handler is None:
            raise ValueError("unknown message type: %s" % ev.msg)
        handler(ev)

    def _lifetimes(self, ev):
        preferred = ev.preferred_lifetime or self.default_preferred
        valid = ev.valid_lifetime or self.default_valid
        return preferred, valid

    def _on_solicit(self, ev):
        lease = self.store.get(ev.duid, ev.iaid)
        if lease is not None and lease.state not in (LeaseState.RECLAIMED,):
            if lease.state not in LeaseState.ACTIVE:
                lease.state = LeaseState.OFFERED
                lease.note("re-offered@%d" % ev.time)
                self.store.put(lease)
            return
        prefix_len = self.default_prefix_len
        if ev.prefix:
            prefix_len = ipaddress.IPv6Network(ev.prefix).prefixlen
        net = self.pool.allocate(prefix_len)
        if net is None:
            largest = self.pool.largest_free_prefixlen()
            reason = "pool-exhausted" if largest is None else "fragmented"
            self.unallocatable.append(Unallocatable(ev.time, prefix_len, reason))
            self._log("cannot allocate /%d for %s (%s)"
                      % (prefix_len, ev.duid, reason))
            return
        _, valid = self._lifetimes(ev)
        lease = Lease(
            duid=ev.duid, iaid=ev.iaid, prefix=str(net),
            link=ev.relay_link, state=LeaseState.OFFERED,
            xid=ev.xid, bound_at=ev.time, valid_until=ev.time + valid)
        lease.note("offered@%d" % ev.time)
        self.store.put(lease)
        self._log("offered %s to %s on %s" % (net, ev.duid, ev.relay_link))

    def _on_advertise(self, ev):
        self._log("advertise seen for %s xid=%d" % (ev.duid, ev.xid))

    def _on_request(self, ev):
        lease = self.store.get(ev.duid, ev.iaid)
        preferred, valid = self._lifetimes(ev)
        if lease is None and ev.prefix:
            # Server/relay hands out an explicit prefix (possibly one that
            # is still leased to another DUID). Bind it anyway and let the
            # conflict detector report the double ownership.
            net = ipaddress.IPv6Network(ev.prefix)
            if self.pool.contains_free(net):
                self.pool.allocate_network(net)
            else:
                self._log("forced assignment of busy prefix %s to %s"
                          % (net, ev.duid))
            lease = Lease(duid=ev.duid, iaid=ev.iaid, prefix=str(net),
                          link=ev.relay_link)
        if lease is None:
            self._log("request without offer from %s ignored" % ev.duid)
            return
        lease.state = LeaseState.BOUND
        lease.link = ev.relay_link or lease.link
        lease.xid = ev.xid
        lease.generation += 1
        lease.bound_at = ev.time
        lease.preferred_until = ev.time + preferred
        lease.valid_until = ev.time + valid
        lease.note("bound@%d valid_until=%d" % (ev.time, lease.valid_until))
        self.store.put(lease)
        self._log("bound %s to %s until %d"
                  % (lease.prefix, ev.duid, lease.valid_until))

    def _on_renew_or_rebind(self, ev):
        lease = self.store.get(ev.duid, ev.iaid)
        if lease is None or lease.state == LeaseState.RECLAIMED:
            # Typical after a DUID change: the new DUID has no binding and
            # the old lease keeps its prefix until its valid lifetime ends.
            self._log("%s from %s: NoBinding" % (ev.msg, ev.duid))
            return
        preferred, valid = self._lifetimes(ev)
        lease.state = (LeaseState.REBINDING if ev.msg == MsgType.REBIND
                       else LeaseState.BOUND)
        lease.xid = ev.xid
        lease.generation += 1
        lease.preferred_until = ev.time + preferred
        lease.valid_until = ev.time + valid
        lease.note("%s@%d valid_until=%d"
                   % (ev.msg.lower(), ev.time, lease.valid_until))
        self.store.put(lease)
        self._log("%s extended %s (%s) until %d"
                  % (ev.msg.lower(), lease.prefix, ev.duid, lease.valid_until))

    def _on_reply(self, ev):
        lease = self.store.get(ev.duid, ev.iaid)
        if lease is None or lease.state in (LeaseState.EXPIRED,
                                            LeaseState.RELEASED,
                                            LeaseState.RECLAIMED):
            self._log("late reply for %s xid=%d ignored (no live binding)"
                      % (ev.duid, ev.xid))
            return
        if ev.xid < lease.xid or ev.xid < lease.generation:
            self._log("stale reply for %s xid=%d ignored (lease xid=%d)"
                      % (ev.duid, ev.xid, lease.xid))
            return
        preferred, valid = self._lifetimes(ev)
        lease.xid = ev.xid
        lease.preferred_until = ev.time + preferred
        lease.valid_until = ev.time + valid
        lease.note("reply@%d valid_until=%d" % (ev.time, lease.valid_until))
        self.store.put(lease)

    def _on_release(self, ev):
        lease = self.store.get(ev.duid, ev.iaid)
        if lease is None:
            return
        lease.state = LeaseState.RELEASED
        lease.valid_until = ev.time
        lease.note("released@%d" % ev.time)
        self.store.put(lease)
        self._log("released %s by %s" % (lease.prefix, ev.duid))

    def _on_route(self, ev):
        for route in ev.routes:
            self.routes.append(RouteAdvert(route.prefix, route.link, ev.time))
        if ev.prefix and ev.relay_link:
            self.routes.append(RouteAdvert(ev.prefix, ev.relay_link, ev.time))

    # ------------------------------------------------------------- analysis

    def _snapshot(self, t):
        by_prefix = {}
        active = []
        for lease in self.store.all():
            if lease.is_active(t):
                by_prefix.setdefault(lease.prefix, []).append(lease.duid)
                active.append(lease)
        owners = {}
        for prefix, duids in by_prefix.items():
            # A single owner is a plain string; overlapping ownership
            # (a conflict) is represented as a sorted list of DUIDs.
            owners[prefix] = duids[0] if len(duids) == 1 else sorted(duids)
        self.ownership[t] = owners
        self._detect_conflicts(t, active)

    def _detect_conflicts(self, t, active):
        for i in range(len(active)):
            for j in range(i + 1, len(active)):
                a, b = active[i], active[j]
                if a.duid != b.duid and a.network().overlaps(b.network()):
                    self._add_conflict(t, a.prefix, "lease-overlap",
                                       [a.duid, b.duid], [a.link, b.link])
        for route in self.routes:
            rnet = route.network()
            for lease in active:
                if lease.network().overlaps(rnet) and lease.link != route.link:
                    self._add_conflict(t, str(rnet), "route-mismatch",
                                       [lease.duid, "route:" + route.link],
                                       [lease.link, route.link])
        for i in range(len(self.routes)):
            for j in range(i + 1, len(self.routes)):
                ra, rb = self.routes[i], self.routes[j]
                if ra.link != rb.link and ra.network().overlaps(rb.network()):
                    self._add_conflict(t, ra.prefix, "route-overlap",
                                       ["route:" + ra.link, "route:" + rb.link],
                                       [ra.link, rb.link])

    def _add_conflict(self, t, prefix, kind, owners, links):
        key = (t, prefix, kind, tuple(sorted(owners)))
        if key in self._conflict_seen:
            return
        self._conflict_seen.add(key)
        self.conflicts.append(Conflict(time=t, prefix=prefix, kind=kind,
                                       owners=owners, links=links))

    def safe_reclaim_points(self):
        """Actual plus predicted safe reclamation points for every lease."""
        points = list(self.reclaim_points)
        for lease in self.store.all():
            if lease.state != LeaseState.RECLAIMED:
                points.append(ReclaimPoint(
                    prefix=lease.prefix, duid=lease.duid,
                    safe_at=lease.valid_until + self.reclaim_grace,
                    reclaimed=False))
        return sorted(points, key=lambda p: (p.safe_at, p.prefix))

    def report(self):
        return {
            "ownership": self.ownership,
            "conflicts": self.conflicts,
            "unallocatable": self.unallocatable,
            "reclaim_points": self.safe_reclaim_points(),
            "log": self.log,
        }

    def _log(self, text):
        self.log.append("t=%d %s" % (self.now, text))
