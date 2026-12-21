import hmac
import secrets
from urllib.parse import urlsplit

LOCAL_ADDRS = ("127.0.0.1", "::1")
LOCAL_HOSTNAMES = ("127.0.0.1", "localhost", "::1")
TOKEN_HEADER = "X-DD-Token"


class Security:
    """Guards for a localhost-only tool: another web page in the same browser can reach 127.0.0.1 too,
    so a loopback source address alone proves nothing."""

    def __init__(self):
        self.token = secrets.token_urlsafe(32)

    def reject_reason(self, request, require_token=True):
        """Return why the request must be refused, or None if it may proceed."""
        if request.remote_addr not in LOCAL_ADDRS:
            return "Access denied: localhost only"
        # Host check defeats DNS rebinding (a foreign name resolving to 127.0.0.1).
        hostname = (urlsplit("//" + request.host).hostname or "").lower()
        if hostname not in LOCAL_HOSTNAMES:
            return "Access denied: unexpected Host"
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("Origin")
            if origin is not None and urlsplit(origin).netloc.lower() != request.host.lower():
                return "Access denied: cross-origin request"
            if request.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
                return "Access denied: cross-site request"
        if require_token:
            provided = request.headers.get(TOKEN_HEADER, "")
            if not provided or not hmac.compare_digest(provided, self.token):
                return "Access denied: missing or invalid token"
        return None
