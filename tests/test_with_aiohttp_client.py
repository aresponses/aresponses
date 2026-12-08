import aiohttp
import pytest
from aiohttp import web


def make_app():
    app = web.Application()

    async def constant_handler(request):
        return web.Response(text="42")

    async def ip_handler(request):
        protocol = request.query["protocol"]
        ip = await get_ip_address(protocol=protocol)
        return web.Response(text=f"ip is {ip}")

    app.add_routes([web.get("/constant", constant_handler)])
    app.add_routes([web.get("/ip", ip_handler)])
    return app


async def get_ip_address(protocol):
    async with aiohttp.ClientSession() as s:
        async with s.get(f"{protocol}://httpbin.org/ip") as resp:
            ip = (await resp.json())["origin"]
            return ip


@pytest.mark.asyncio
async def test_app_simple_endpoint(aiohttp_client):
    client = await aiohttp_client(make_app())
    r = await client.get("/constant")
    assert (await r.text()) == "42"


@pytest.mark.asyncio
async def test_app_simple_endpoint_with_aresponses(aiohttp_client, aresponses):
    """Requests to your own local test server must be let through."""
    aresponses.add_local_passthrough(repeat=1)

    client = await aiohttp_client(make_app())
    r = await client.get("/constant")
    assert (await r.text()) == "42"
    aresponses.assert_plan_strictly_followed()


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["http", "https"])
async def test_app_with_subrequest_using_aresponses(
    aiohttp_client, aresponses, protocol
):
    """Requests your app makes while handling a request are mocked."""
    aresponses.add_local_passthrough(repeat=1)
    aresponses.add("httpbin.org", response={"origin": "1.2.3.4"})

    client = await aiohttp_client(make_app())
    r = await client.get(f"/ip?protocol={protocol}")
    assert r.status == 200
    assert await r.text() == "ip is 1.2.3.4"
    aresponses.assert_plan_strictly_followed()
