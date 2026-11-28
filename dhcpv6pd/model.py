"""Data model for the offline DHCPv6 PD validator.

Python 3.8.2 compatible. No real packets are ever constructed or sent;
these are plain records describing observed/simulated messages.
"""

import ipaddress
from dataclasses import dataclass, field
from typing import List, Optional


class MsgType(object):
    """DHCPv6 message kinds understood by the state machine."""

    SOLICIT = "Solicit"
    ADVERTISE = "Advertise"
    REQUEST = "Request"
    RENEW = "Renew"
    REBIND = "Rebind"
    REPLY = "Reply"
    RELEASE = "Release"
    ROUTE = "Route"  # route advertisement observed on a relay link

    ALL = (SOLICIT, ADVERTISE, REQUEST, RENEW, REBIND, REPLY, RELEASE, ROUTE)


class LeaseState(object):
    """Lease lifecycle states of the PD state machine."""

    OFFERED = "offered"        # advertised, not yet requested
    BOUND = "bound"            # request/renew confirmed
    REBINDING = "rebinding"    # T2 passed, rebind seen, still valid
    EXPIRED = "expired"        # valid lifetime elapsed, awaiting grace
    RELEASED = "released"      # client released explicitly
    RECLAIMED = "reclaimed"    # prefix returned to the pool

    ACTIVE = (BOUND, REBINDING)  # states that own the prefix


@dataclass
class RouteAdvert(object):
    """A route advertisement observed on a relay link."""

    prefix: str
    link: str
    since: int

    def network(self):
        return ipaddress.IPv6Network(self.prefix)


@dataclass
class Event(object):
    """One input record at a given time slice.

    time:               integer time slice
    msg:                one of MsgType
    duid:               client DUID (opaque string)
    iaid:               IA_PD identity association id
    prefix:             delegated/requested prefix (CIDR), optional
    preferred_lifetime: seconds/slices until preferred lifetime ends
    valid_lifetime:     seconds/slices until valid lifetime ends
    relay_link:         relay link identifier the message arrived on
    xid:                transaction id / generation of the exchange
    routes:             route advertisements piggybacked on this event
    """

    time: int
    msg: str
    duid: str = ""
    iaid: int = 0
    prefix: Optional[str] = None
    preferred_lifetime: int = 0
    valid_lifetime: int = 0
    relay_link: str = ""
    xid: int = 0
    routes: List[RouteAdvert] = field(default_factory=list)


@dataclass
class Lease(object):
    """A persistent IA_PD lease record."""

    duid: str
    iaid: int
    prefix: str
    link: str = ""
    state: str = LeaseState.OFFERED
    xid: int = 0
    generation: int = 0
    bound_at: int = 0
    preferred_until: int = 0
    valid_until: int = 0
    history: List[str] = field(default_factory=list)

    @property
    def key(self):
        return "%s#%d" % (self.duid, self.iaid)

    def network(self):
        return ipaddress.IPv6Network(self.prefix)

    def is_active(self, now):
        return self.state in LeaseState.ACTIVE and now < self.valid_until

    def note(self, text):
        self.history.append(text)

    def to_dict(self):
        return {
            "duid": self.duid,
            "iaid": self.iaid,
            "prefix": self.prefix,
            "link": self.link,
            "state": self.state,
            "xid": self.xid,
            "generation": self.generation,
            "bound_at": self.bound_at,
            "preferred_until": self.preferred_until,
            "valid_until": self.valid_until,
            "history": list(self.history),
        }

    @classmethod
    def from_dict(cls, data):
        return cls(
            duid=data["duid"],
            iaid=int(data["iaid"]),
            prefix=data["prefix"],
            link=data.get("link", ""),
            state=data.get("state", LeaseState.OFFERED),
            xid=int(data.get("xid", 0)),
            generation=int(data.get("generation", 0)),
            bound_at=int(data.get("bound_at", 0)),
            preferred_until=int(data.get("preferred_until", 0)),
            valid_until=int(data.get("valid_until", 0)),
            history=list(data.get("history", [])),
        )
