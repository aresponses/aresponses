"""Drop-in replacement for `aioresponses`, answered by a real local aiohttp server.

    from aresponses.aioresponses import aioresponses, CallbackResult

Same API as aioresponses, but requests really go over a socket to an
aresponses server, so redirects, `raise_for_status`, `base_url`, cookies and
streaming behave exactly as they do in production.

How it works:
- `ClientSession._request` is wrapped to record the call (the `requests` dict
  and `assert_called_with` see the arguments the code passed, as in
  aioresponses) and tag it with a call id header.
- An aresponses server running on its own thread matches each request (every
  redirect hop too) against the registered mocks and renders the response.
  Callbacks run on the event loop that made the request.
- Unmatched requests, `exception=` and `timeout=` are raised where the request
  was made, through aresponses' client error mechanism.

The server lives on its own thread so the mock works as a plain `with` block,
sync fixture or decorator, as aioresponses does.
"""

import asyncio
import contextlib
import copy
import inspect
import io
import itertools
import json
import threading
from collections import namedtuple
from collections.abc import Callable, Mapping, Sequence
from functools import wraps
from re import Pattern
from typing import Any, NamedTuple, Self

from aiohttp import ClientConnectionError, ClientResponse, ClientSession, hdrs, web
from aiohttp.web_request import BaseRequest
from multidict import CIMultiDict, MultiDict
from yarl import URL

from aresponses.main import (
    _ACTIVE_SERVERS,
    ResponsesMockServer,
    _DirectTCPConnector,
    _raise_if_not_the_mocks,
)

__all__ = ["CallbackResult", "RequestCall", "aioresponses"]

_CALL_HEADER = "AResponsesCallId"
_CALL_IDS = itertools.count()  # shared, so nested mocks never reuse an id

# started mocks, innermost last; one ClientSession._request wrapper serves them all
_ACTIVE: list["aioresponses"] = []
_ACTIVE_LOCK = threading.Lock()
_original_request: Any = None

RequestCall = namedtuple("RequestCall", ["args", "kwargs"])


def merge_params(url: URL | str, params: Any = None) -> URL:
    url = URL(url)
    if params:
        query = MultiDict(url.query)
        query.extend(url.with_query(params).query)
        return url.with_query(query)
    return url


def normalize_url(url: URL | str) -> URL:
    url = URL(url)
    return url.with_query(sorted(url.query.items()))


def _without_default_port(url: URL) -> URL:
    # the Host header leaves out a default port, so "http://a:80/" arrives as "http://a/"
    if url.explicit_port is not None and url.is_default_port():
        return url.with_port(None)
    return url


def _wire_url(url: URL) -> URL:
    # aiohttp drops fragment, userinfo, default port and trailing host dot on the wire
    url = _without_default_port(url.with_fragment(None).with_user(None))
    if url.raw_host and url.raw_host.endswith("."):
        url = url.with_host(url.raw_host.rstrip("."))
    return url


class CallbackResult:
    def __init__(
        self,
        method: str = hdrs.METH_GET,
        status: int = 200,
        body: str | bytes = "",
        content_type: str = "application/json",
        payload: Any = None,
        headers: Mapping[str, str] | None = None,
        response_class: Any = None,
        reason: str | None = None,
    ):
        if response_class is not None:
            raise NotImplementedError(
                "aresponses: response_class isn't supported, responses are real aiohttp responses"
            )
        self.method = method
        self.status = status
        self.body = body
        self.content_type = content_type
        self.payload = payload
        self.headers = headers
        self.reason = reason

    def render(self, *, head: bool = False) -> web.Response:
        body = json.dumps(self.payload) if self.payload is not None else self.body
        headers = CIMultiDict({hdrs.CONTENT_TYPE: self.content_type})
        headers.update(self.headers or {})
        # aioresponses ignores these; a real client would act on wrong ones
        if not head:  # a HEAD's length is the GET's
            headers.popall(hdrs.CONTENT_LENGTH, None)
        headers.popall(hdrs.TRANSFER_ENCODING, None)
        return web.Response(
            status=self.status,
            reason=self.reason,
            body=body.encode() if isinstance(body, str) else body,
            headers=headers,
        )


_RESULT_FIELDS = [
    p for p in inspect.signature(CallbackResult).parameters if p != "self"
]


class _Mock:
    def __init__(
        self,
        url: URL | str | Pattern[str],
        method: str,
        *,
        exception: BaseException | type[BaseException] | None,
        timeout: bool,
        repeat: bool | int,
        callback: Callable[..., Any] | None,
        **result: Any,
    ):
        # fragments never reach the server, so they can't take part in matching
        self.url_or_pattern = (
            url
            if isinstance(url, Pattern)
            else _without_default_port(normalize_url(url).with_fragment(None))
        )
        self.method = method.upper()
        self.exception = (
            TimeoutError("Connection timeout test") if timeout else exception
        )
        self.repeat = repeat
        self.callback = callback
        self.result = CallbackResult(method=method, **result)

    def matches(self, method: str, url: URL) -> bool:
        if self.method != method.upper():
            return False
        if isinstance(self.url_or_pattern, Pattern):
            if self.url_or_pattern.match(str(url)):
                return True
            if url.raw_host and "xn--" in url.raw_host and url.host:
                authority = url.raw_authority.replace(url.raw_host, url.host, 1)
                return bool(
                    self.url_or_pattern.match(
                        f"{url.scheme}://{authority}{url.raw_path_qs}"
                    )
                )
            return False
        return self.url_or_pattern == url

    def use(self) -> bool:
        """Count a use. Returns True when the mock is used up."""
        if isinstance(self.repeat, bool):
            return not self.repeat
        self.repeat -= 1  # as in aioresponses: 0 or less never runs out
        return self.repeat == 0


class _Raise(Exception):
    """Carries a mock's exception past aiohttp, which would wrap `OSError`s and
    retry disconnects; the request wrapper raises the original."""

    def __init__(self, exception: BaseException | type[BaseException]):
        self.exception = exception


class _Call(NamedTuple):
    loop: asyncio.AbstractEventLoop
    url: URL
    kwargs: dict[str, Any]
    record: RequestCall  # the entry in `requests`


class aioresponses:
    """Mock aiohttp requests made by ClientSession."""

    def __init__(
        self,
        *,
        param: str | None = None,
        passthrough: Sequence[str] = (),
        passthrough_unmatched: bool = False,
    ):
        self._param = param
        self._passthrough_prefixes = list(passthrough)
        self.passthrough_unmatched = passthrough_unmatched
        self.requests: dict[tuple[str, URL], list[RequestCall]] = {}
        # aioresponses' names, which some test suites reach into
        self._matches: dict[str, _Mock] = {}
        self._responses: list[ClientResponse] = []
        self._lock = threading.Lock()
        self._calls: dict[str, _Call] = {}
        self._passthrough_loop: asyncio.AbstractEventLoop | None = None
        # not uuid4: tests that patch uuid.uuid4 would see mocks use up their ids
        self._mock_ids = itertools.count()
        self._thread: threading.Thread | None = None

    # lifecycle

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.stop()

    def __call__(self, f: Callable[..., Any]) -> Callable[..., Any]:
        def pack(ctx, args, kwargs):
            if self._param:
                return args, {**kwargs, self._param: ctx}
            return (*args, ctx), kwargs

        if inspect.iscoroutinefunction(f):

            @wraps(f)
            async def async_wrapped(*args, **kwargs):
                with self as ctx:
                    args, kwargs = pack(ctx, args, kwargs)
                    return await f(*args, **kwargs)

            return async_wrapped

        @wraps(f)
        def wrapped(*args, **kwargs):
            with self as ctx:
                args, kwargs = pack(ctx, args, kwargs)
                return f(*args, **kwargs)

        return wrapped

    def start(self) -> None:
        self._responses = []
        self._matches = {}
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._loop.run_forever, name="aresponses", daemon=True
        )
        self._thread.start()
        try:
            self._server = self._run(self._start_server())
        except BaseException:
            self._stop_thread()
            raise
        global _original_request
        with _ACTIVE_LOCK:
            if not _ACTIVE:
                _original_request = ClientSession._request
                ClientSession._request = _request  # ty: ignore[invalid-assignment]
            _ACTIVE.append(self)

    def stop(self) -> None:
        if self._thread is None:  # not started, or already stopped
            return
        with _ACTIVE_LOCK:
            if self in _ACTIVE:
                _ACTIVE.remove(self)
            if not _ACTIVE:
                ClientSession._request = _original_request
        self._run(self._server.__aexit__(None, None, None))
        self._stop_thread()
        with self._lock:
            responses = list(self._responses)
        for response in responses:
            response.close()
        self.clear()

    def _stop_thread(self) -> None:
        assert self._thread is not None
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join()
        self._loop.close()
        self._thread = None

    def clear(self) -> None:
        with self._lock:
            self._responses.clear()
            self._matches.clear()

    def _run(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result()

    async def _start_server(self) -> ResponsesMockServer:
        server = ResponsesMockServer()
        await server.__aenter__()
        server.add(response=self._serve, repeat=server.INFINITY)
        return server

    @staticmethod
    def is_exception(resp_or_exc: Any) -> bool:
        if inspect.isclass(resp_or_exc):
            return issubclass(resp_or_exc, BaseException)
        return isinstance(resp_or_exc, BaseException)

    # registering mocks

    def add(
        self,
        url: URL | str | Pattern[str],
        method: str = hdrs.METH_GET,
        status: int = 200,
        body: str | bytes = "",
        exception: BaseException | type[BaseException] | None = None,
        content_type: str = "application/json",
        payload: Any = None,
        headers: Mapping[str, str] | None = None,
        response_class: Any = None,
        repeat: bool | int = False,
        timeout: bool = False,
        reason: str | None = None,
        callback: Callable[..., Any] | None = None,
    ) -> None:
        mock = _Mock(
            url,
            method,
            exception=exception,
            timeout=timeout,
            repeat=repeat,
            callback=callback,
            status=status,
            body=body,
            content_type=content_type,
            payload=payload,
            headers=headers,
            response_class=response_class,
            reason=reason,
        )
        with self._lock:
            self._matches[str(next(self._mock_ids))] = mock

    def head(self, url: URL | str | Pattern[str], **kwargs: Any) -> None:
        self.add(url, method=hdrs.METH_HEAD, **kwargs)

    def get(self, url: URL | str | Pattern[str], **kwargs: Any) -> None:
        self.add(url, method=hdrs.METH_GET, **kwargs)

    def post(self, url: URL | str | Pattern[str], **kwargs: Any) -> None:
        self.add(url, method=hdrs.METH_POST, **kwargs)

    def put(self, url: URL | str | Pattern[str], **kwargs: Any) -> None:
        self.add(url, method=hdrs.METH_PUT, **kwargs)

    def patch(self, url: URL | str | Pattern[str], **kwargs: Any) -> None:
        self.add(url, method=hdrs.METH_PATCH, **kwargs)

    def delete(self, url: URL | str | Pattern[str], **kwargs: Any) -> None:
        self.add(url, method=hdrs.METH_DELETE, **kwargs)

    def options(self, url: URL | str | Pattern[str], **kwargs: Any) -> None:
        self.add(url, method=hdrs.METH_OPTIONS, **kwargs)

    def _is_passthrough(self, url: URL) -> bool:
        text = str(url)
        return any(text.startswith(prefix) for prefix in self._passthrough_prefixes)

    # client side: record the call, tag it, send it for real

    async def _request(self, session, method, str_or_url, *args, **kwargs):
        original = _original_request
        url = normalize_url(
            merge_params(session._build_url(str_or_url), kwargs.get("params"))
        )
        if self._is_passthrough(url):
            self._passthrough_loop = asyncio.get_running_loop()
            try:
                return await original(session, method, str_or_url, *args, **kwargs)
            except _Raise as e:
                raise e.exception from None

        if session.headers:
            kwargs["headers"] = session._prepare_headers(kwargs.get("headers"))
        record = _request_call(method, *args, **kwargs)
        call_id = str(next(_CALL_IDS))
        loop = asyncio.get_running_loop()
        kwargs_seen = {"allow_redirects": True, **kwargs}
        with self._lock:
            # the method as given, like aioresponses: suites look up ("get", url)
            self.requests.setdefault((method, url), []).append(record)
            self._calls[call_id] = _Call(loop, url, kwargs_seen, record)
        headers = CIMultiDict(kwargs.get("headers") or {})
        headers[_CALL_HEADER] = call_id
        kwargs["headers"] = headers  # recorded copies above don't see this
        try:
            response = await original(session, method, str_or_url, *args, **kwargs)
        except _Raise as e:
            raise e.exception from None
        finally:
            with self._lock:
                self._calls.pop(call_id, None)
        with self._lock:
            self._responses.append(response)
        return response

    # server side (runs on the aresponses thread)

    async def _serve(self, request: BaseRequest) -> web.StreamResponse:
        call_id = request.headers.get(_CALL_HEADER)
        call: _Call | None = None
        if call_id is not None:
            with self._lock:
                call = self._calls.get(call_id)
            if call is None:  # the client gave up (say its upload failed) and left
                error = ClientConnectionError(
                    f"aresponses: request {call_id} abandoned"
                )
                return self._server._client_error_response(error)

        raw_url = URL(
            f"{request.scheme}://{request.host}{request.rel_url.raw_path_qs}",
            encoded=True,
        )
        url = normalize_url(raw_url)
        if self._is_passthrough(url) or self._is_passthrough(raw_url):
            return await self._server.passthrough(request)

        body = await request.read()  # like a real server, take the upload first
        if call is not None and hasattr(call.record.kwargs.get("data"), "__aiter__"):
            call.record.kwargs["data"] = body  # aioresponses records what was sent
        if call is not None and _wire_url(url) == _wire_url(call.url):  # no redirect
            url = call.url  # callbacks see the URL as given, fragment and all
        mock = self._take(
            request.method, _without_default_port(url.with_fragment(None))
        )
        if mock is None:
            if self.passthrough_unmatched:
                # the core strips the call id; the body read above is kept
                return await self._server.passthrough(request)
            error = ClientConnectionError(f"Connection refused: {request.method} {url}")
            return self._server._client_error_response(error)

        result = mock.result
        if mock.callback is not None:
            kwargs = call.kwargs if call is not None else {}
            data = kwargs.get("data")
            # sending used these up: hand over what was sent
            if hasattr(data, "__aiter__"):
                kwargs = {**kwargs, "data": body}
            elif hasattr(data, "read"):  # a file, now at its end
                kwargs = {**kwargs, "data": io.BytesIO(body)}
            cb_loop = call.loop if call is not None else self._passthrough_loop
            try:
                if cb_loop is not None:
                    result = (
                        await _call_on(cb_loop, mock.callback, url, **kwargs) or result
                    )
                else:
                    res = mock.callback(url, **kwargs)
                    result = (await res if inspect.isawaitable(res) else res) or result
            except BaseException as e:  # noqa: BLE001 - raised where the request was made
                _raise_if_not_the_mocks(e)
                return self._server._client_error_response(_Raise(e))
        if mock.exception is not None:
            return self._server._client_error_response(_Raise(mock.exception))
        if not isinstance(result, CallbackResult):  # e.g. aioresponses' own
            fields: dict[str, Any] = {
                f: getattr(result, f) for f in _RESULT_FIELDS if hasattr(result, f)
            }
            result = CallbackResult(**fields)
        return result.render(head=request.method == hdrs.METH_HEAD)

    def _take(self, method: str, url: URL) -> _Mock | None:
        with self._lock:
            for key, mock in self._matches.items():
                if mock.matches(method, url):
                    if mock.use():
                        del self._matches[key]
                    return mock
        return None

    # assertions

    def _format_call_signature(self, *args: Any, **kwargs: Any) -> str:
        parts = [repr(arg) for arg in args] + [f"{k}={v!r}" for k, v in kwargs.items()]
        return f"{type(self).__name__}({', '.join(parts)})"

    def _call_count(self) -> int:
        return sum(len(calls) for calls in self.requests.values())

    def assert_not_called(self) -> None:
        if self.requests:
            msg = f"Expected '{type(self).__name__}' to not have been called. Called {self._call_count()} times."
            raise AssertionError(msg)

    def assert_called(self) -> None:
        if not self.requests:
            raise AssertionError(
                f"Expected '{type(self).__name__}' to have been called."
            )

    def assert_called_once(self) -> None:
        if (count := self._call_count()) != 1:
            msg = f"Expected '{type(self).__name__}' to have been called once. Called {count} times."
            raise AssertionError(msg)

    def assert_called_with(
        self,
        url: URL | str,
        method: str = hdrs.METH_GET,
        args_to_match: Sequence[str] | None = None,
        *args: Any,
        **kwargs: Any,
    ) -> None:
        """Assert that the last call was made with the specified arguments."""
        key = (method.upper(), normalize_url(merge_params(url, kwargs.get("params"))))
        if not self.requests.get(key):
            sig = self._format_call_signature(key[1], *args, method=key[0], **kwargs)
            raise AssertionError(f"{sig} call not found")

        actual = self.requests[key][-1]
        expected = _request_call(key[0], *args, **kwargs)
        if args_to_match is None:
            failed = actual != expected
        else:
            failed = any(
                arg not in actual.kwargs
                or arg not in expected.kwargs
                or actual.kwargs[arg] != expected.kwargs[arg]
                for arg in args_to_match
            )
        if failed:
            raise AssertionError(
                f"{self._format_call_signature(actual)} != {self._format_call_signature(expected)}"
            )

    def assert_any_call(
        self, url: URL | str, method: str = hdrs.METH_GET, *args: Any, **kwargs: Any
    ) -> None:
        """Assert the mock has ever been called with the url and method."""
        key = (method.upper(), normalize_url(merge_params(url, kwargs.get("params"))))
        if key not in self.requests:
            sig = self._format_call_signature(key[1], *args, method=key[0], **kwargs)
            raise AssertionError(f"{sig} call not found")

    def assert_called_once_with(self, *args: Any, **kwargs: Any) -> None:
        self.assert_called_once()
        self.assert_called_with(*args, **kwargs)


async def _request(session, method, str_or_url, *args, **kwargs):
    """`ClientSession._request` while a mock is started: the innermost one handles it."""
    if isinstance(session.connector, _DirectTCPConnector):  # aresponses' passthrough
        return await _original_request(session, method, str_or_url, *args, **kwargs)
    active = _ACTIVE[-1] if _ACTIVE else None
    if (
        active is None
        or not _ACTIVE_SERVERS
        or _ACTIVE_SERVERS[-1] is not active._server
    ):
        return await _original_request(session, method, str_or_url, *args, **kwargs)
    return await active._request(session, method, str_or_url, *args, **kwargs)


def _request_call(
    method: str, *args: Any, allow_redirects: bool = True, **kwargs: Any
) -> RequestCall:
    kwargs.setdefault("allow_redirects", allow_redirects)
    if method == hdrs.METH_POST:
        kwargs.setdefault("data", None)
    with contextlib.suppress(TypeError, ValueError):  # some values can't be copied
        kwargs = copy.deepcopy(kwargs)
    return RequestCall(args, kwargs)


async def _call_on(
    loop: asyncio.AbstractEventLoop, fn: Callable[..., Any], *args, **kwargs
):
    """Run a user callback on the event loop that made the request."""

    async def call():
        result = fn(*args, **kwargs)
        return await result if inspect.isawaitable(result) else result

    return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(call(), loop))
