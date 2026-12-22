"""A route path followed by an encoded line break is an unknown path.

``/authorize``, ``/authorize/consent``, ``/ops/mcp`` and ``/mcp`` with a
trailing percent-encoded LF or CR LF must answer exactly what a random unknown path
answers (status, every header, body), over the production stack (main()'s own
middleware), from an outside peer and from loopback. Guards the route
matching of starlette 1.11.x.
"""

from __future__ import annotations

from urllib.parse import quote

import pytest

from tests.test_hidden_routes import _shape, _unknown
from tests.test_redirect_location import OPERATOR_TOKEN, asgi_client, production_http_app

PATHS = ["/authorize", "/authorize/consent", "/ops/mcp", "/mcp"]
SUFFIXES = [quote("\n"), quote("\r\n")]
METHODS = ["GET", "POST", "DELETE"]


@pytest.fixture
def prod_app(monkeypatch):
    return production_http_app(monkeypatch)


@pytest.mark.parametrize("client_ip", ["203.0.113.7", "127.0.0.1"])
@pytest.mark.parametrize("suffix", SUFFIXES)
@pytest.mark.parametrize("path", PATHS)
async def test_path_with_trailing_line_break_is_the_unknown_404(prod_app, path, suffix, client_ip):
    auth = {"Authorization": f"Bearer {OPERATOR_TOKEN}"}
    async with asgi_client(prod_app, client_ip=client_ip) as c:
        for method in METHODS:
            kwargs = {"headers": auth}
            if method == "POST":
                kwargs["content"] = b"{}"
            variant = await c.request(method, path + suffix, **kwargs)
            unknown = await c.request(method, _unknown("/"), **kwargs)
            assert variant.status_code == 404, (method, path, suffix, variant.status_code)
            assert _shape(variant) == _shape(unknown), (method, path, suffix)
