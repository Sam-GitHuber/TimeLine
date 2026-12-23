"""Per-address limits for the endpoints you can reach without logging in."""

from ipaddress import IPv6Address, ip_address

from rest_framework.throttling import ScopedRateThrottle

from api.limits import LimitReached, in_words


class AddressThrottle(ScopedRateThrottle):
    """``ScopedRateThrottle``, counting an IPv6 /64 as one address.

    A /64 is what one home or phone is given, so it's the equivalent of a single
    IPv4 address.
    """

    def get_ident(self, request):
        ident = super().get_ident(request)
        try:
            address = ip_address(ident)
        except ValueError:
            return ident
        if isinstance(address, IPv6Address):
            if address.ipv4_mapped:
                return str(address.ipv4_mapped)
            return f"{int(address) >> 64:x}::/64"
        return ident


class DailyEmailThrottle(AddressThrottle):
    """A second, daily limit for endpoints that email whoever they're told to.
    Each endpoint has its own count, at one shared rate."""

    def allow_request(self, request, view):
        self.scope = "email_day"
        self.kind = view.throttle_scope
        self.rate = self.get_rate()
        self.num_requests, self.duration = self.parse_rate(self.rate)
        # Past ScopedRateThrottle's own version, which would reset the scope.
        return super(ScopedRateThrottle, self).allow_request(request, view)

    def get_cache_key(self, request, view):
        return f"{super().get_cache_key(request, view)}_{self.kind}"

    @classmethod
    def enforce(cls, request, view):
        """Called by the view once it knows the request is a real one, so that
        mistyping a password doesn't use up a household's day."""
        throttle = cls()
        if not throttle.allow_request(request, view):
            wait = throttle.wait() or 60
            raise LimitReached(
                f"Too many tries from your connection. Try again {in_words(wait)}.",
                wait,
            )
