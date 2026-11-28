"""Delegating prefix pool with splitting and merging."""

import ipaddress


class PrefixPool(object):
    """Manages free prefix blocks; allocates by splitting larger blocks."""

    def __init__(self, cidrs):
        self.free = sorted(ipaddress.IPv6Network(c) for c in cidrs)

    def allocate(self, prefix_len):
        """Return a free network of `prefix_len`, splitting if needed."""
        for idx, block in enumerate(self.free):
            if block.prefixlen <= prefix_len:
                del self.free[idx]
                net = block
                while net.prefixlen < prefix_len:
                    left, right = list(net.subnets(prefixlen_diff=1))
                    net = left
                    self.free.append(right)
                self._sort()
                return net
        return None

    def allocate_network(self, network):
        """Allocate exactly `network`, splitting the covering block."""
        network = ipaddress.IPv6Network(network)
        for idx, block in enumerate(self.free):
            if network.subnet_of(block):
                del self.free[idx]
                net = block
                while net.prefixlen < network.prefixlen:
                    left, right = list(net.subnets(prefixlen_diff=1))
                    if network.subnet_of(left):
                        net = left
                        self.free.append(right)
                    else:
                        net = right
                        self.free.append(left)
                self._sort()
                return net
        return None

    def contains_free(self, network):
        """True if `network` is fully covered by one free block."""
        for block in self.free:
            if network.subnet_of(block):
                return True
        return False

    def release(self, network):
        """Return a prefix to the pool and merge adjacent siblings."""
        network = ipaddress.IPv6Network(network)
        for block in self.free:
            if network.overlaps(block):
                raise ValueError("double free of %s" % network)
        self.free.append(network)
        self._merge()

    def largest_free_prefixlen(self):
        """Largest delegatable block size (smallest prefixlen) available."""
        if not self.free:
            return None
        return min(b.prefixlen for b in self.free)

    def _sort(self):
        self.free.sort(key=lambda n: (int(n.network_address), n.prefixlen))

    def _merge(self):
        changed = True
        while changed:
            changed = False
            self._sort()
            for i in range(len(self.free) - 1):
                a, b = self.free[i], self.free[i + 1]
                if a.prefixlen == b.prefixlen and a.prefixlen > 0:
                    sup = a.supernet(prefixlen_diff=1)
                    if list(sup.subnets(prefixlen_diff=1)) == [a, b]:
                        self.free[i:i + 2] = [sup]
                        changed = True
                        break
