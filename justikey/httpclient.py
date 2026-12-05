"""One place that decides how this repo's outbound HTTP clients treat redirects.

urllib's default redirect handler follows a 30x to whatever URL the server
names, without re-applying any policy the caller checked on the first URL, and
it re-sends the request's custom headers there. Several of our clients carry
credentials in custom headers (the signature headers, a bearer key), so a
server, or anything able to answer in its place, could use a redirect to make
the client present them to another host. These clients talk to URLs an operator
configured; a server does not get to pick a different one.

So every outbound client opens URLs through here:

    open_url(req, timeout)        refuses every redirect, fail closed
    build_opener(*handlers)       the same, when a client needs extra handlers

`SameOriginRedirects` is the one deliberate exception, for `scripts/demo.py`,
which plays a *browser* against the app's own web UI (login answers with a
303). It follows a redirect only to the same scheme, host and port, and
refuses anything else.

`tests/test_httpclient.py` greps the repo and fails if any other module calls
`urllib.request.urlopen` or `build_opener` directly. `edge_transport.py` and
`scripts/verify_audit.py` are the only other places that build an opener, for
reasons given where they do.

Standard library only.
"""
import urllib.parse
import urllib.request


class RedirectRefused(RuntimeError):
    """The server answered with a redirect; the client will not follow it."""


class NoRedirects(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect before any new request is built.

    Passing an instance to `build_opener` replaces urllib's default
    HTTPRedirectHandler, so there is no second handler that could follow.
    """

    error_class = RedirectRefused

    def _refuse(self, req, fp, code, msg, headers):
        if fp is not None:
            fp.close()
        # The Location value is attacker-chosen text; do not echo it.
        raise self.error_class(
            f"the server answered HTTP {code} (a redirect); refusing to follow it. "
            "The configured URL must be the final URL. Nothing was sent to the redirect target.")

    http_error_301 = http_error_302 = http_error_303 = _refuse
    http_error_307 = http_error_308 = _refuse

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise self.error_class("redirects are refused")


class SameOriginRedirects(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only within the same scheme, host and port."""

    # Python 3.10's handler has no 308 method (3.11 added it as a 302 alias), so a
    # 308 would fall through to a plain HTTPError there. Treat it like 301/302/303
    # on every version so the origin check below always runs.
    if not hasattr(urllib.request.HTTPRedirectHandler, "http_error_308"):
        http_error_308 = urllib.request.HTTPRedirectHandler.http_error_302

    @staticmethod
    def _origin(url):
        p = urllib.parse.urlsplit(url)
        return p.scheme, p.hostname, p.port or {"http": 80, "https": 443}.get(p.scheme)

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if self._origin(newurl) != self._origin(req.full_url):
            if fp is not None:
                fp.close()
            raise RedirectRefused(
                f"HTTP {code} to a different origin refused; only same-origin redirects "
                "are followed")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def build_opener(*handlers):
    """A urllib opener that refuses redirects (unless a handler overrides it)."""
    if any(isinstance(h, urllib.request.HTTPRedirectHandler) for h in handlers):
        return urllib.request.build_opener(*handlers)
    return urllib.request.build_opener(NoRedirects(), *handlers)


def open_url(req, timeout):
    """urlopen, minus the redirect-following."""
    return build_opener().open(req, timeout=timeout)
