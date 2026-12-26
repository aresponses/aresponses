import asyncio
import inspect
import ipaddress
import itertools
import logging
import math
import re
import socket
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from copy import copy, deepcopy
from dataclasses import dataclass
from typing import Any, NamedTuple, Self

import pytest_asyncio
from aiohttp import ClientSession, DummyCookieJar, web
from aiohttp.client_reqrep import ClientRequest, ClientResponse
from aiohttp.connector import TCPConnector
from aiohttp.test_utils import BaseTestServer
from aiohttp.typedefs import LooseHeaders
from aiohttp.web_request import BaseRequest
from aiohttp.web_response import StreamResponse, json_response
from aiohttp.web_runner import ServerRunner
from aiohttp.web_server import Server
from multidict import CIMultiDict
from yarl import URL

from aresponses.errors import (
    NoRouteFoundError,
    UnmatchedRequestError,
    UnorderedRouteCallError,
    UnusedRouteError,
)
from aresponses.utils import ANY, Pattern, _text_matches_pattern

logger = logging.getLogger(__name__)

Handler = Callable[[BaseRequest], Any]
ResponseSpec = (
    str | bytes | dict | list | StreamResponse | Exception | type[Exception] | Handler
)

# internal header carrying the original request scheme across the local HTTP hop
_SSL_HEADER = "AResponsesIsSSL"

# marks a mock response the patched client should turn into a stored exception
_CLIENT_ERROR_HEADER = "AResponsesClientError"

# headers describing the passthrough hop itself, not the end-to-end payload
_HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "content-length",
        "keep-alive",
        "transfer-encoding",
    }
)

# aiohttp's local Server auto-decompresses incoming requests, so drop Content-Encoding
# when forwarding the decoded body upstream
_PASSTHROUGH_REQUEST_STRIP_HEADERS = _HOP_BY_HOP_HEADERS | {"content-encoding"}

# longest part of a request body shown in an error
_MAX_BODY_SHOWN = 200


class _PropagatedError(Exception):
    """Bypasses aiohttp's retry/OSError wrapping until unwrapped at _request."""

    def __init__(self, error: Exception) -> None:
        self.error = error


class _DirectTCPConnector(TCPConnector):
    def __init__(self, resolve_host: Any, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._direct_resolve_host = resolve_host

    def _resolve_host(self, *args: Any, **kwargs: Any) -> Any:  # type: ignore[override]
        return self._direct_resolve_host(self, *args, **kwargs)


def _host_family(host: str) -> socket.AddressFamily:
    try:
        addr = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return socket.AF_UNSPEC
    return socket.AF_INET6 if addr.version == 6 else socket.AF_INET


def _is_stream_response_spec(value: Any) -> bool:
    return isinstance(value, StreamResponse) or (
        isinstance(value, type) and issubclass(value, StreamResponse)
    )


def _is_exception_spec(value: Any) -> bool:
    if _is_stream_response_spec(value):
        return False
    return isinstance(value, Exception) or (
        isinstance(value, type) and issubclass(value, Exception)
    )


def _raise_if_exception(value: Any) -> None:
    if _is_stream_response_spec(value):
        return
    if isinstance(value, Exception):
        raise value
    if isinstance(value, type) and issubclass(value, Exception):
        raise value()


def _clone_response(response: ResponseSpec) -> ResponseSpec:
    if isinstance(response, StreamResponse):
        if isinstance(response, BaseException):
            cls = type(response)
            cloned_exc = cls.__new__(cls)
            cloned_exc.__dict__.update(response.__dict__)
            cloned_exc.args = response.args
            cloned: StreamResponse = cloned_exc
        else:
            cloned = copy(response)
        cloned._headers = CIMultiDict(response._headers)
        cloned._state = response._state.copy()
        if "_cookies" in response.__dict__:
            cloned._cookies = deepcopy(response._cookies)
        return cloned
    return response


class RawResponse(StreamResponse):
    """
    Allow complete control over the response

    Useful for mocking invalid responses
    """

    def __init__(self, body: bytes) -> None:
        super().__init__()
        self._raw_body = body

    async def _start(self, request, *_, **__):  # type: ignore[override]
        self._req = request
        self._keep_alive = False
        writer = self._payload_writer = request._payload_writer
        return writer

    async def write_eof(self, *_, **__):  # type: ignore[override]
        await super().write_eof(self._raw_body)


class Route:
    def __init__(
        self,
        method_pattern: Pattern = ANY,
        host_pattern: Pattern = ANY,
        path_pattern: Pattern = ANY,
        body_pattern: Pattern = ANY,
        match_querystring: bool | None = None,
        repeat: float = 1,
        headers_pattern: Mapping[str, Pattern] | None = None,
        match_fn: Callable[[BaseRequest], bool | Awaitable[bool]] | None = None,
    ) -> None:
        if repeat <= 0 or math.isnan(repeat):
            raise ValueError(f"repeat must be > 0, got {repeat!r}")

        if isinstance(host_pattern, str):
            host_pattern = host_pattern.lower()

        if isinstance(method_pattern, str):
            method_pattern = method_pattern.lower()

        if match_querystring is None:
            match_querystring = isinstance(path_pattern, str) and "?" in path_pattern

        self.method_pattern = method_pattern
        self.host_pattern = host_pattern
        self.path_pattern = path_pattern
        self.body_pattern = body_pattern
        self.headers_pattern = headers_pattern
        self.match_querystring = match_querystring
        self.match_fn = match_fn
        self.repeat = repeat
        self.calls = 0

    def _matches_metadata(self, request: BaseRequest) -> bool:
        path_to_match = request.path_qs if self.match_querystring else request.path

        if not _text_matches_pattern(self.host_pattern, request.host.lower()):
            return False

        if not _text_matches_pattern(self.path_pattern, path_to_match):
            return False

        if not _text_matches_pattern(self.method_pattern, request.method.lower()):
            return False

        if self.headers_pattern is not None:
            for header_name, pattern in self.headers_pattern.items():
                values = request.headers.getall(header_name, ())
                if not any(_text_matches_pattern(pattern, v) for v in values):
                    return False

        return True

    async def _matches_except_body(self, request: BaseRequest) -> bool:
        if not self._matches_metadata(request):
            return False

        if self.match_fn is None:
            return True

        result = self.match_fn(request)
        if inspect.isawaitable(result):
            result = await result
        return bool(result)

    async def _matches_with_body(
        self, request: BaseRequest, get_body_text: Callable[[], Awaitable[str]]
    ) -> tuple[bool, bool]:
        if not await self._matches_except_body(request):
            return False, False

        if self.body_pattern is ANY:
            return True, False

        if _text_matches_pattern(self.body_pattern, await get_body_text()):
            return True, False
        return False, True

    async def matches(self, request: BaseRequest) -> bool:
        if not await self._matches_except_body(request):
            return False

        return self.body_pattern is ANY or _text_matches_pattern(
            self.body_pattern, _decode(request, await request.read())
        )

    def __str__(self) -> str:
        parts = [
            f"method={self.method_pattern}",
            f"host_pattern={self.host_pattern}",
            f"path={self.path_pattern}",
            f"body={self.body_pattern}",
        ]
        if self.headers_pattern is not None:
            parts.append(f"headers={self.headers_pattern}")
        parts.append(f"match_querystring={self.match_querystring}")
        return " ".join(parts)

    def __repr__(self) -> str:
        parts = [
            f"method={self.method_pattern!r}",
            f"host_pattern={self.host_pattern!r}",
            f"path={self.path_pattern!r}",
            f"body={self.body_pattern!r}",
        ]
        if self.headers_pattern is not None:
            parts.append(f"headers={self.headers_pattern!r}")
        parts.append(f"match_querystring={self.match_querystring!r}")
        return f"Route({', '.join(parts)})"


@dataclass
class _RouteEntry:
    route: Route
    response: ResponseSpec
    status: int | None = None
    headers: LooseHeaders | None = None


class RoutingLog(NamedTuple):
    request: BaseRequest
    route: Route | None
    response: StreamResponse | None


def _describe(request: BaseRequest) -> str:
    return f"{request.method} {request.host}{request.path_qs}"


def _decode(request: BaseRequest, body: bytes) -> str:
    return body.decode(request.charset or "utf-8", "replace")


class ResponsesMockServer(BaseTestServer):
    ANY = ANY
    Response = web.Response
    RawResponse = RawResponse
    json_response = staticmethod(json_response)
    INFINITY = math.inf
    LOCALHOST = re.compile(r"^(127(\.\d{1,3}){3}|localhost|\[::1\])(:\d+)?$")

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        strict: bool = False,
        client_max_size: int = 0,
        **kwargs: Any,
    ) -> None:
        self._strict = strict
        self._client_max_size = client_max_size
        self._responses: list[_RouteEntry] = []
        self._unmatched_requests: list[BaseRequest] = []
        self._first_unordered_route: Route | None = None
        self._history: list[RoutingLog] = []
        self._client_errors: dict[str, Exception] = {}
        self._client_error_ids = itertools.count()
        self._passthrough_session: ClientSession | None = None
        self._direct_request_cls: type[ClientRequest] | None = None
        super().__init__(host=host, **kwargs)

    def clear(self) -> None:
        """Reset all routes, history, and recorded errors."""
        self._responses.clear()
        self._unmatched_requests.clear()
        self._first_unordered_route = None
        self._history.clear()
        self._client_errors.clear()

    def _make_request(
        self,
        message: Any,
        payload: Any,
        protocol: Any,
        writer: Any,
        task: Any,
    ) -> BaseRequest:
        loop = self._loop or asyncio.get_running_loop()
        return BaseRequest(
            message,
            payload,
            protocol,
            writer,
            task,
            loop,
            client_max_size=self._client_max_size,
        )

    async def _make_runner(
        self,
        debug: bool = False,
        *,
        access_log: Any = None,
        shutdown_timeout: float = 1.0,
        **kwargs: Any,
    ) -> ServerRunner:
        srv = Server(
            self._handler,
            loop=self._loop,
            debug=debug,
            access_log=access_log,
            request_factory=self._make_request,
            **kwargs,
        )
        return ServerRunner(
            srv, debug=debug, shutdown_timeout=shutdown_timeout, **kwargs
        )

    async def _handler(self, request: BaseRequest) -> StreamResponse:
        if _SSL_HEADER in request.headers:
            scheme = "https" if request.headers[_SSL_HEADER] else "http"
            clean_headers = request.headers.copy()
            del clean_headers[_SSL_HEADER]
            request = request.clone(scheme=scheme, headers=clean_headers)

        route = response = None
        error: Exception | None = None
        try:
            entry, body_mismatch = await self._find_route(request)
            if entry is None:
                error = await self._unmatched_error(request, show_body=body_mismatch)
            else:
                route = entry.route
                try:
                    response = await self._prepare_response(
                        request,
                        entry.response,
                        status=entry.status,
                        headers=entry.headers,
                    )
                except web.HTTPException as http_exc:
                    response = http_exc
        except Exception as e:  # noqa: BLE001 - re-raised in the client
            # a bug in the mock (or simulated failure): raise it in the test
            logger.warning("aresponses: mock handler raised %r", e)
            error = e
        # ensures the request content is loaded even if the handler didn't
        # need it. This makes it available in `aresponses.history`
        await request.read()
        self._history.append(RoutingLog(request, route, response))
        if error is not None:
            return self._client_error_response(error)
        assert response is not None
        if isinstance(response, web.HTTPException):
            raise response
        return response

    async def _unmatched_error(
        self, request: BaseRequest, *, show_body: bool = False
    ) -> UnmatchedRequestError:
        routes = "\n".join(f"  {e.route}" for e in self._responses) or "  (none)"
        message = (
            f"aresponses: no route matched {_describe(request)}\n"
            f"Remaining routes:\n{routes}"
        )
        remaining_routes = {e.route for e in self._responses}
        exhausted = list(
            dict.fromkeys(
                log.route
                for log in self._history
                if log.route is not None and log.route not in remaining_routes
            )
        )
        if exhausted:
            exhausted_str = "\n".join(f"  {r} (used {r.calls}x)" for r in exhausted)
            message += f"\nExhausted routes:\n{exhausted_str}"
        if show_body:
            body = await request.read()
            message += f"\nReceived body: {_decode(request, body[:_MAX_BODY_SHOWN])!r}"
            if len(body) > _MAX_BODY_SHOWN:
                message += f"... ({len(body):,} bytes total)"
        logger.warning(message)
        return UnmatchedRequestError(message)

    def _client_error_response(self, error: Exception) -> web.Response:
        """A response the patched client turns back into `error`."""
        error_id = str(next(self._client_error_ids))
        self._client_errors[error_id] = error
        return self.Response(
            status=500,
            text=f"aresponses: {error!r}",
            headers={_CLIENT_ERROR_HEADER: error_id},
        )

    def add(
        self,
        host_pattern: Pattern = ANY,
        path_pattern: Pattern = ANY,
        method_pattern: Pattern = ANY,
        response: ResponseSpec = "",
        *,
        route: Route | None = None,
        body_pattern: Pattern = ANY,
        headers_pattern: Mapping[str, Pattern] | None = None,
        match_querystring: bool | None = None,
        match_fn: Callable[[BaseRequest], bool | Awaitable[bool]] | None = None,
        repeat: float = 1,
        status: int | None = None,
        headers: LooseHeaders | None = None,
    ) -> Route:
        """
        Adds a route and response to the mock server.

        When the route is hit `repeat` times it will be removed from the routing table.

        :param host_pattern: exact string or compiled regex for the host
        :param path_pattern: exact string or compiled regex for the path
        :param method_pattern: exact string or compiled regex for the http method
        :param response: a string, bytes, dict/list (json), Response, Exception,
            or a (async) callable taking the request and returning a Response
        :param route: A Route object.  Overrides all args except for `response`,
            `status`, and `headers`. Useful for custom matching.
        :param body_pattern: exact string or compiled regex for the request body
        :param headers_pattern: mapping of header name to exact string or regex
        :param match_querystring: whether `path_pattern` should include the querystring;
            auto-enabled when a string `path_pattern` contains `?`
        :param match_fn: predicate (sync or async) taking the request and returning
            whether it matches
        :param repeat: number of times the route may be used. `math.inf` for unlimited
        :param status: HTTP status code for shorthand (`str`/`bytes`/`dict`/`list`) responses
        :param headers: HTTP headers for shorthand (`str`/`bytes`/`dict`/`list`) responses
        """
        if (status is not None or headers is not None) and (
            _is_stream_response_spec(response) or _is_exception_spec(response)
        ):
            raise TypeError(
                "aresponses: status/headers cannot be combined with "
                "StreamResponse or Exception"
            )

        if route is None:
            route = Route(
                method_pattern=method_pattern,
                host_pattern=host_pattern,
                path_pattern=path_pattern,
                body_pattern=body_pattern,
                headers_pattern=headers_pattern,
                match_querystring=match_querystring,
                match_fn=match_fn,
                repeat=repeat,
            )

        self._responses.append(
            _RouteEntry(route=route, response=response, status=status, headers=headers)
        )
        return route

    def add_local_passthrough(self, repeat: float = INFINITY) -> Route:
        return self.add(
            host_pattern=self.LOCALHOST, repeat=repeat, response=self.passthrough
        )

    async def _find_route(
        self, request: BaseRequest
    ) -> tuple[_RouteEntry | None, bool]:
        body_text: str | None = None
        body_mismatch = False

        async def get_body_text() -> str:
            nonlocal body_text
            if body_text is None:
                body_text = _decode(request, await request.read())
            return body_text

        for entry in list(self._responses):
            if type(entry.route).matches is Route.matches:
                matched, route_body_mismatch = await entry.route._matches_with_body(
                    request, get_body_text
                )
                if route_body_mismatch:
                    body_mismatch = True
            else:
                matched = await entry.route.matches(request)

            if not matched:
                continue

            try:
                i = self._responses.index(entry)
            except ValueError:
                continue

            if self._first_unordered_route is None and any(
                earlier.route.repeat != self.INFINITY for earlier in self._responses[:i]
            ):
                self._first_unordered_route = entry.route

            entry.route.repeat -= 1
            entry.route.calls += 1

            response_to_use = _clone_response(entry.response)
            if entry.route.repeat <= 0:
                del self._responses[i]

            return (
                _RouteEntry(
                    route=entry.route,
                    response=response_to_use,
                    status=entry.status,
                    headers=entry.headers,
                ),
                False,
            )

        self._unmatched_requests.append(request)
        return None, body_mismatch

    async def _prepare_response(
        self,
        request: BaseRequest,
        response: ResponseSpec,
        *,
        status: int | None = None,
        headers: LooseHeaders | None = None,
    ) -> StreamResponse:
        """Prepare response, depends on type."""
        _raise_if_exception(response)

        if isinstance(response, type) and issubclass(response, web.HTTPException):
            result: Any = response()
        else:
            result = response(request) if callable(response) else response
        if inspect.isawaitable(result):
            result = await result

        _raise_if_exception(result)

        if isinstance(result, StreamResponse):
            if status is not None or headers is not None:
                raise TypeError(
                    "aresponses: status/headers cannot be combined with StreamResponse"
                )
            return result

        if isinstance(result, (str, bytes)):
            return self.Response(
                body=result,
                status=200 if status is None else status,
                headers=headers,
            )

        if isinstance(result, (dict, list)):
            return json_response(
                data=result,
                status=200 if status is None else status,
                headers=headers,
            )

        raise TypeError(f"aresponses: unsupported response type {type(result)!r}")

    def _get_passthrough_session(self) -> ClientSession:
        if self._passthrough_session is None:
            assert self._direct_request_cls is not None
            self._passthrough_session = ClientSession(
                connector=_DirectTCPConnector(self._old_resolver_mock),
                request_class=self._direct_request_cls,
                auto_decompress=False,
                cookie_jar=DummyCookieJar(),
            )
        return self._passthrough_session

    async def passthrough(self, request: BaseRequest) -> web.Response:
        """Make non-mocked network request"""
        url = URL(f"{request.scheme}://{request.host}{request.raw_path}", encoded=True)
        request_headers = CIMultiDict(
            (k, v)
            for k, v in request.headers.items()
            if k.lower() not in _PASSTHROUGH_REQUEST_STRIP_HEADERS
        )
        session = self._get_passthrough_session()
        async with session.request(
            request.method,
            url,
            headers=request_headers,
            data=await request.read(),
            allow_redirects=False,
        ) as r:
            response_headers = CIMultiDict(
                (k, v)
                for k, v in r.headers.items()
                if k.lower() not in _HOP_BY_HOP_HEADERS
            )
            data = await r.read()
            return self.Response(
                body=data, status=r.status, reason=r.reason, headers=response_headers
            )

    async def __aenter__(self) -> Self:
        await self.start_server(loop=self._loop)

        bound_addr = (
            self.runner.addresses[0]
            if self.runner is not None and self.runner.addresses
            else None
        )
        server_host = str(bound_addr[0]) if bound_addr else self.host.strip("[]")
        server_family = _host_family(server_host)

        self._old_resolver_mock = TCPConnector._resolve_host

        async def _resolver_mock(_self, host, port, traces=None):
            return [
                {
                    "hostname": host,
                    "host": server_host,
                    "port": self.port,
                    "family": server_family,
                    "proto": 0,
                    "flags": 0,
                }
            ]

        TCPConnector._resolve_host = _resolver_mock  # ty: ignore[invalid-assignment]

        self._old_convert_hosts = getattr(
            TCPConnector, "_convert_hosts_to_addr_infos", None
        )
        if self._old_convert_hosts is not None:
            old_convert_hosts = self._old_convert_hosts
            server_addr: tuple[Any, ...] = (
                (server_host, self.port, 0, 0)
                if server_family == socket.AF_INET6
                else (server_host, self.port)
            )

            def _convert_hosts_mock(_self, hosts):
                if (
                    len(hosts) == 1
                    and hosts[0]["host"] == server_host
                    and hosts[0]["port"] == self.port
                ):
                    return [
                        (
                            server_family,
                            socket.SOCK_STREAM,
                            socket.IPPROTO_TCP,
                            "",
                            server_addr,
                        )
                    ]
                return old_convert_hosts(_self, hosts)

            TCPConnector._convert_hosts_to_addr_infos = _convert_hosts_mock  # ty: ignore[invalid-assignment]

        self._old_is_ssl = ClientRequest.is_ssl

        def new_is_ssl(_self):
            return False

        ClientRequest.is_ssl = new_is_ssl  # ty: ignore[invalid-assignment]

        # store whether a request was an SSL request in the internal header
        self._old_init = ClientRequest.__init__

        def new_init(_self, *largs, **kwargs):
            self._old_init(_self, *largs, **kwargs)

            is_ssl = "1" if self._old_is_ssl(_self) else ""
            _self.headers[_SSL_HEADER] = is_ssl

        ClientRequest.__init__ = new_init  # ty: ignore[invalid-assignment]

        old_init = self._old_init
        old_is_ssl = self._old_is_ssl

        class _DirectClientRequest(ClientRequest):
            __init__ = old_init

            def is_ssl(slf) -> bool:
                return old_is_ssl(slf)

        self._direct_request_cls = _DirectClientRequest

        # raise errors from the mock server (e.g. no route matched) in the client
        self._old_start = ClientResponse.start

        async def new_start(_self, connection):
            response = await self._old_start(_self, connection)
            error_id = _self.headers.get(_CLIENT_ERROR_HEADER)
            if error_id is not None:
                error = self._client_errors.pop(error_id, None)
                if error is not None:
                    _self.close()
                    raise _PropagatedError(error)
            return response

        ClientResponse.start = new_start  # ty: ignore[invalid-assignment]

        self._old_request = ClientSession._request

        async def new_request(_self, *args, **kwargs):
            try:
                return await self._old_request(_self, *args, **kwargs)
            except _PropagatedError as wrapper:
                err = wrapper.error
                if err.__cause__ is not None:
                    raise err from err.__cause__
                raise err from None

        ClientSession._request = new_request  # ty: ignore[invalid-assignment]

        return self

    async def __aexit__(self, exc_type, exc_value, traceback) -> None:
        TCPConnector._resolve_host = self._old_resolver_mock
        if self._old_convert_hosts is not None:
            TCPConnector._convert_hosts_to_addr_infos = self._old_convert_hosts
        ClientRequest.is_ssl = self._old_is_ssl
        ClientRequest.__init__ = self._old_init
        ClientResponse.start = self._old_start
        ClientSession._request = self._old_request

        try:
            if self._passthrough_session is not None:
                session = self._passthrough_session
                self._passthrough_session = None
                await session.close()
        finally:
            await self.close()

        if self._strict and exc_type is None:
            self.assert_plan_strictly_followed()

    def assert_no_unused_routes(self, ignore_infinite_repeats: bool = False) -> None:
        """
        Raise if a route has uses left.

        A `repeat=math.inf` route counts as used once it has been called at least
        once, or always with `ignore_infinite_repeats=True`.
        """
        unused = [
            entry.route
            for entry in self._responses
            if not (
                entry.route.repeat == self.INFINITY
                and (ignore_infinite_repeats or entry.route.calls)
            )
        ]
        if unused:
            if len(unused) == 1:
                msg = f"Unused Route: {unused[0]}"
            else:
                routes = "\n".join(f"  {r}" for r in unused)
                msg = f"Unused Routes ({len(unused)}):\n{routes}"
            if self._unmatched_requests:
                unmatched = "\n".join(
                    f"  {_describe(r)}" for r in self._unmatched_requests
                )
                msg += f"\nUnmatched request(s) also received:\n{unmatched}"
            raise UnusedRouteError(msg)

    def assert_called_in_order(self) -> None:
        if self._first_unordered_route is not None:
            raise UnorderedRouteCallError(
                f"Route used out of order: {self._first_unordered_route}"
            )

    def assert_all_requests_matched(self) -> None:
        if self._unmatched_requests:
            requests = "\n".join(f"  {_describe(r)}" for r in self._unmatched_requests)
            raise NoRouteFoundError(f"No match found for request(s):\n{requests}")

    def assert_plan_strictly_followed(self) -> None:
        self.assert_no_unused_routes()
        self.assert_called_in_order()
        self.assert_all_requests_matched()

    @property
    def history(self) -> list[RoutingLog]:
        return self._history


@pytest_asyncio.fixture
async def aresponses() -> AsyncIterator[ResponsesMockServer]:
    async with ResponsesMockServer(loop=asyncio.get_running_loop()) as server:
        yield server
