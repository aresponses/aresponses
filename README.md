# aresponses

[![image](https://img.shields.io/pypi/v/aresponses.svg)](https://pypi.org/project/aresponses/)
[![image](https://img.shields.io/pypi/pyversions/aresponses.svg)](https://pypi.org/project/aresponses/)
[![build status](https://github.com/aresponses/aresponses/actions/workflows/ci.yaml/badge.svg)](https://github.com/aresponses/aresponses/actions/workflows/ci.yaml)

An asyncio testing server for mocking external services called with `aiohttp`.

aresponses starts a real `aiohttp` web server and points every `aiohttp` client
request at it, so your code runs its full HTTP stack against responses you define.

## Features
 - Fast mocks using actual network connections
 - Works with code you can't change: hardcoded URLs, sessions created anywhere
 - Allows mocking some types of network issues
 - Use regular expression matching for domain, path, method, or body
 - Works with https requests as well (by switching them to http requests)
 - Works with callables
 - Clear errors when a request doesn't match any route

## Installation

```bash
pip install aresponses
```

Requires Python >= 3.11 and aiohttp >= 3.9. The `aresponses` pytest fixture is
registered automatically and runs on [pytest-asyncio](https://github.com/pytest-dev/pytest-asyncio).

## Usage

Add routes and responses via the `aresponses.add` method:

```python
def add(
    host_pattern=ANY,
    path_pattern=ANY,
    method_pattern=ANY,
    response="",
    *,
    route=None,
    body_pattern=ANY,
    match_querystring=False,
    repeat=1,
): ...
```

When a request is received the first matching response will be returned
and removed from the routing table.  The `response` argument can be
a string, bytes, dict or list (json), `aresponses.Response`, or a
(sync or async) callable that takes the request and returns any of those.


**Note that version >=2.0 requires explicit assertions!**
```python
@pytest.mark.asyncio
async def test_simple(aresponses):
    aresponses.add("google.com", "/api/v1/", "GET", response="OK")
    aresponses.add("foo.com", "/", "get", aresponses.Response(text="error", status=500))

    async with aiohttp.ClientSession() as session:
        async with session.get("http://google.com/api/v1/") as response:
            text = await response.text()
            assert text == "OK"

        async with session.get("https://foo.com") as response:
            text = await response.text()
            assert text == "error"

    aresponses.assert_plan_strictly_followed()
```

#### Assertions
In aresponses 1.x requests that didn't match a route stopped the event
loop and thus forced an exception.  In aresponses >2.x it's required to
make assertions at the end of the test.

There are three assertion functions provided:
- `aresponses.assert_no_unused_routes` Raises `UnusedRouteError` if all
the routes defined were not used up.
- `aresponses.assert_called_in_order` - Raises `UnorderedRouteCallError`
if the routes weren't called in the order they were defined.
- `aresponses.assert_all_requests_matched` - Raises `NoRouteFoundError`
if any requests were made that didn't match to a route.

A request that matches no route raises `aresponses.errors.UnmatchedRequestError`
in the client, naming the request and listing the remaining routes. It
subclasses aiohttp's `ServerDisconnectedError`, so code that handles dropped
connections still does. A warning is logged too, in case your code swallows
the error; the assertions above will still catch it.

Instead of calling these individually, **it's recommended to call
`aresponses.assert_plan_strictly_followed()` at the end of each test as
it runs all three of the above assertions.**


#### Regex and Repeat
`host_pattern`, `path_pattern`, `method_pattern` and `body_pattern` may
be either strings (exact match) or regular expressions.

The repeat argument permits a route to be used multiple times.

To blanket mock a service without caring how many times it's called, use
`repeat=math.inf`. The assertions treat such a route as used once it has been
called at least once.

```python
@pytest.mark.asyncio
async def test_regex_repetition(aresponses):
    aresponses.add(re.compile(r".*\.?google\.com"), response="OK", repeat=2)

    async with aiohttp.ClientSession() as session:
        async with session.get("http://google.com") as response:
            text = await response.text()
            assert text == "OK"

        async with session.get("http://api.google.com") as response:
            text = await response.text()
            assert text == "OK"

    aresponses.assert_plan_strictly_followed()
```

#### Json Responses
As a convenience, if a dict or list is passed to `response` then it will
create a json response. A `aiohttp.web_response.json_response` object
can be used for more complex situations.

```python
@pytest.mark.asyncio
async def test_json(aresponses):
    aresponses.add("google.com", "/api/v1/", "GET", response={"status": "OK"})

    async with aiohttp.ClientSession() as session:
        async with session.get("http://google.com/api/v1/") as response:
            assert {"status": "OK"} == await response.json()

    aresponses.assert_plan_strictly_followed()
```

#### Custom Handler

Custom functions can be used for whatever other complex logic is
desired. In the example below, the handler is set to repeat infinitely
and always return 500.

```python
import math


@pytest.mark.asyncio
async def test_handler(aresponses):
    def break_everything(request):
        return aresponses.Response(status=500, text=str(request.url))

    aresponses.add(response=break_everything, repeat=math.inf)

    async with aiohttp.ClientSession() as session:
        async with session.get("http://google.com/api/v1/") as response:
            assert response.status == 500
```


#### Simulating failures

```python
import asyncio
import math

import aiohttp

# an error response from the service: return one explicitly,
# shaped like the real service's error body
aresponses.add(
    "api.foo.com",
    response=aresponses.Response(
        status=503, headers={"Retry-After": "1"}, text='{"error": "busy"}'
    ),
)


# a timeout: respond slower than the client's timeout
async def slow(request):
    await asyncio.sleep(10)


aresponses.add("api.foo.com", response=slow)


# a connection error (refused, DNS, ...): raise it in a handler
def refuse(request):
    raise aiohttp.ClientConnectionError("connection refused")


aresponses.add("api.foo.com", response=refuse)

# a malformed or truncated response
aresponses.add(
    "api.foo.com",
    response=aresponses.RawResponse(
        b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\npartial"
    ),
)

# a dropped connection. Newer aiohttp versions retry idempotent requests
# (GET, PUT, ...) once after `ServerDisconnectedError` or `ClientOSError`,
# so allow repeats when simulating those.
aresponses.add("api.foo.com", response=aresponses.RawResponse(b""), repeat=math.inf)
```

Any exception raised by a handler is re-raised where your code made the
request, with its original traceback. So a bug in a mock handler fails the test
instead of looking like a server error. To simulate the service crashing,
return a 500 explicitly. Real servers reached through `passthrough`
(including your own app under test) return their own responses unchanged.

#### Passthrough
Pass `aresponses.passthrough` into the response argument to allow a
request to bypass mocking.

```python
aresponses.add("example.com", "/", "get", aresponses.passthrough)
```

#### Inspecting history
History of calls can be inspected via `aresponses.history` which returns
the namedTuple `RoutingLog(request, route, response)`

```python
@pytest.mark.asyncio
async def test_history(aresponses):
    aresponses.add(response=aresponses.Response(text="hi"), repeat=2)

    async with aiohttp.ClientSession() as session:
        async with session.get("http://foo.com/b") as response:
            await response.text()
        async with session.get("http://bar.com/a") as response:
            await response.text()

    assert len(aresponses.history) == 2
    assert aresponses.history[0].request.host == "foo.com"
    assert aresponses.history[1].request.host == "bar.com"
    assert "Route(" in repr(aresponses.history[0].route)
    aresponses.assert_plan_strictly_followed()
```

#### Context manager usage
```python
import aiohttp
import pytest
import aresponses


@pytest.mark.asyncio
async def test_foo():
    async with aresponses.ResponsesMockServer() as arsps:
        arsps.add("foo.com", "/", "get", "hi there!!")
        arsps.add(arsps.ANY, "/", "get", arsps.Response(text="hey!"))

        async with aiohttp.ClientSession() as session:
            async with session.get("http://foo.com") as response:
                assert await response.text() == "hi there!!"

            async with session.get("https://google.com") as response:
                assert await response.text() == "hey!"

        arsps.assert_plan_strictly_followed()
```

#### Testing your own aiohttp app with [pytest-aiohttp](https://github.com/aio-libs/pytest-aiohttp)

pytest-aiohttp runs on pytest-asyncio, so its fixtures (`aiohttp_client`, etc.)
work alongside the `aresponses` fixture with no extra setup.

aresponses intercepts *every* aiohttp request, including the ones the test
client sends to your app's local test server. Let those through with
`add_local_passthrough()`:

```python
@pytest.mark.asyncio
async def test_my_app(aiohttp_client, aresponses):
    aresponses.add_local_passthrough(repeat=1)
    aresponses.add("api.github.com", "/user", "get", {"login": "octocat"})

    client = await aiohttp_client(make_app())
    response = await client.get("/whoami")
    assert await response.text() == "octocat"
    aresponses.assert_plan_strictly_followed()
```

## Contributing

  - Install [uv](https://docs.astral.sh/uv/), clone the repo, and run `make init`.
  - Make some cool changes.
  - Run `make check` (autoformat, lint, typecheck, test) and open a pull request.

### Releasing
  - `gh release create vX.Y.Z --generate-notes`. CI publishes to PyPI.


## Changelog

#### 3.1.0
- feature: requests that match no route raise `UnmatchedRequestError` naming the
  request and the remaining routes, instead of a bare "Server disconnected" (#84).
  It subclasses `ServerDisconnectedError`, so existing error handling is unaffected.
- feature: exceptions raised in mock handlers are re-raised where the request
  was made, with the original traceback, instead of becoming a 500 response
  with the traceback in its body. Raise e.g. `aiohttp.ClientConnectionError`
  in a handler to simulate connection failures.
- drop support for Python < 3.11, aiohttp < 3.9, pytest-asyncio < 0.23
- fix: `repeat=math.inf` routes no longer always fail `assert_plan_strictly_followed`;
  they count as used once called
- fix: `body_pattern` no longer errors on non-UTF-8 request bodies
- fix: `add_local_passthrough` matches `localhost`, `[::1]` and all of `127.x.x.x`,
  and no longer matches hosts that merely start with `127.0.0.1`
- fix: repeated request headers (e.g. two `X-Value` headers) are preserved (#88)
- fix: passthrough works with all HTTP methods and keeps the upstream status
  reason and response headers (e.g. multiple `Set-Cookie`)
- fix: passthrough on aiohttp 3.9 with recent yarl
- fix: `asyncio.iscoroutinefunction` deprecation (removed in Python 3.16)
- feature: callables may return a string, bytes, dict, or list, not just a `Response`
- feature: `ResponsesMockServer()` no longer needs a `loop` argument
- feature: type hints (`py.typed`)
- docs: pytest-aiohttp works out of the box; drop the `loop` fixture workarounds (#82, #85)

#### 3.0.0
- fix: start using `asyncio.get_running_loop()` instead of `event_loop` per the error:
    ```
    PytestDeprecationWarning: aresponses is asynchronous and explicitly requests the "event_loop" fixture. 
    Asynchronous fixtures and test functions should use "asyncio.get_running_loop()" instead.
    ```
- drop support for python 3.6
- add comprehensive matrix testing of all supported python and aiohttp versions
- tighten up the setup.py requirements

#### 2.1.6
- fix: incorrect pytest plugin entrypoint name (#72)

#### 2.1.5
- support asyncio_mode = strict (#68)
 
#### 2.1.4
- fix: don't assume utf8 request contents

#### 2.1.3
- accidental no-op release

#### 2.1.2
- documentation: add pypi documentation

#### 2.1.1

- bugfix: RecursionError when aresponses is used in more than 1000 tests (#63)

#### 2.1.0
- feature: add convenience method `add_local_passthrough`
- bugfix: fix https subrequest mocks. support aiohttp_client compatibility

#### 2.0.2
- bugfix: ensure request body is available in history

#### 2.0.0
**Warning! Breaking Changes!**
- breaking change: require explicit assertions for test failures
- feature: autocomplete works in intellij/pycharm
- feature: can match on body of request
- feature: store calls made
- feature: repeated responses
- bugfix: no longer stops event loop
- feature: if dict or list is passed into `response`, a json response
will be generated


#### 1.1.2
- make passthrough feature work with binary data

#### 1.1.1
- regex fix for Python 3.7.0

#### 1.1.0
- Added passthrough option to permit live network calls
- Added example of using a callable as a response

#### 1.0.0

- Added an optional `match_querystring` argument that lets you match on querystring as well


## Contributors
* Bryce Drennan, CircleUp <aresponses@brycedrennan.com>
* Marco Castelluccio, Mozilla <mcastelluccio@mozilla.com>
* Jesse Vogt, CircleUp <jesse.vogt@gmail.com>
* Pavol Vargovcik, Kiwi.com <pavol.vargovcik@gmail.com>
