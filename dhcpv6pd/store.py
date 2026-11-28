"""Persistent lease store backed by a JSON file (atomic writes)."""

import json
import os

from .model import Lease


class LeaseStore(object):
    """Keeps IA_PD leases keyed by (duid, iaid) and persists them to disk."""

    def __init__(self, path=None):
        self.path = path
        self._leases = {}
        if path and os.path.exists(path):
            self.load()

    def load(self):
        with open(self.path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        self._leases = {}
        for item in raw.get("leases", []):
            lease = Lease.from_dict(item)
            self._leases[lease.key] = lease

    def save(self):
        if not self.path:
            return
        payload = {"version": 1, "leases": [l.to_dict() for l in self.all()]}
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
        os.replace(tmp, self.path)

    def get(self, duid, iaid):
        return self._leases.get("%s#%d" % (duid, iaid))

    def put(self, lease):
        self._leases[lease.key] = lease
        self.save()

    def remove(self, duid, iaid):
        self._leases.pop("%s#%d" % (duid, iaid), None)
        self.save()

    def all(self):
        return sorted(self._leases.values(), key=lambda l: (l.prefix, l.duid))

    def find_by_prefix(self, prefix):
        return [l for l in self._leases.values() if l.prefix == prefix]

    def __len__(self):
        return len(self._leases)
