import asyncio
import inspect
import itertools
import logging
import math
import re
import socket
from collections.abc import AsyncIterator, Callable
from copy import copy
from typing import Any, NamedTuple, Self

import pytest_asyncio
from aiohttp import ClientSession, web
from aiohttp.client_reqrep import ClientRequest, ClientResponse
from aiohttp.connector import TCPConnector
from aiohttp.test_utils import BaseTestServer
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
ResponseSpec = str | bytes | dict | list | StreamResponse | Handler

# marks a mock response the patched client should turn into a stored exception
_CLIENT_ERROR_HEADER = "AResponsesClientError"

# headers describing the passthrough connection itself, not the content
_HOP_BY_HOP_HEADERS = {
    "connection",
    "content-encoding",  # the body is already decoded
    "content-length",
    "keep-alive",
    "transfer-encoding",
}


# longest part of a request body shown in an error
_MAX_BODY_SHOWN = 200


class RawResponse(StreamResponse):
    """
    Allow complete control over the response

    Useful for mocking invalid responses
    """

    def __init__(self, body: bytes):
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
        match_querystring: bool = False,
        repeat: float = 1,
    ):
        self.method_pattern = method_pattern
        self.host_pattern = host_pattern
        self.path_pattern = path_pattern
        self.body_pattern = body_pattern
        self.match_querystring = match_querystring
        self.repeat = repeat
        self.calls = 0

    def _matches_except_body(self, request: BaseRequest) -> bool:
        path_to_match = request.path_qs if self.match_querystring else request.path

        if not _text_matches_pattern(self.host_pattern, request.host):
            return False

        if not _text_matches_pattern(self.path_pattern, path_to_match):
            return False

        return _text_matches_pattern(self.method_pattern, request.method.lower())

    async def matches(self, request: BaseRequest) -> bool:
        if not self._matches_except_body(request):
            return False

        return self.body_pattern == ANY or _text_matches_pattern(
            self.body_pattern, _decode(request, await request.read())
        )

    def __str__(self):
        return (
            f"method={self.method_pattern} host_pattern={self.host_pattern} "
            f"path={self.path_pattern} body={self.body_pattern} "
            f"match_querystring={self.match_querystring}"
        )

    def __repr__(self):
        return (
            f"Route(method={self.method_pattern!r}, "
            f"host_pattern={self.host_pattern!r}, "
            f"path={self.path_pattern!r}, "
            f"body={self.body_pattern!r}, "
            f"match_querystring={self.match_querystring!r})"
        )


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
    INFINITY = math.inf
    LOCALHOST = re.compile(r"^(127(\.\d{1,3}){3}|localhost|\[::1\])(:\d+)?$")

    def __init__(self, *, host: str = "127.0.0.1", **kwargs: Any):
        self._responses: list[tuple[Route, ResponseSpec]] = []
        self._unmatched_requests: list[BaseRequest] = []
        self._first_unordered_route: Route | None = None
        self._history: list[RoutingLog] = []
        self._client_errors: dict[str, Exception] = {}
        self._client_error_ids = itertools.count()
        super().__init__(host=host, **kwargs)

    async def _make_runner(self, debug: bool = True, **kwargs: Any) -> ServerRunner:
        def request_factory(message, payload, protocol, writer, task):
            # no upload size limit (aiohttp's default is 1 MiB)
            return BaseRequest(
                message,
                payload,
                protocol,
                writer,
                task,
                asyncio.get_running_loop(),
                client_max_size=0,
            )

        srv = Server(
            self._handler,
            loop=self._loop,
            debug=True,
            request_factory=request_factory,
            **kwargs,
        )
        return ServerRunner(srv, debug=debug, **kwargs)

    async def _handler(self, request: BaseRequest) -> StreamResponse:
        route = response = None
        error: Exception | None = None
        try:
            route, spec = await self._find_route(request)
            if route is None:
                error = await self._unmatched_error(request)
            else:
                response = await self._prepare_response(request, spec)
        except Exception as e:  # noqa: BLE001 - re-raised in the client
            # a bug in the mock (or simulated failure): raise it in the test
            logger.warning("aresponses: mock handler raised %r", e)
            error = e
        # ensures the request content is loaded even if the handler didn't
        # need it. This makes it available in`aresponses.history`
        await request.read()
        self._history.append(RoutingLog(request, route, response))
        if error is not None:
            return self._client_error_response(error)
        assert response is not None
        return response

    async def _unmatched_error(self, request: BaseRequest) -> UnmatchedRequestError:
        routes = "\n".join(f"  {route}" for route, _ in self._responses) or "  (none)"
        message = (
            f"aresponses: no route matched {_describe(request)}\n"
            f"Remaining routes:\n{routes}"
        )
        if any(route._matches_except_body(request) for route, _ in self._responses):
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
        match_querystring: bool = False,
        repeat: float = 1,
    ) -> None:
        """
        Adds a route and response to the mock server.

        When the route is hit `repeat` times it will be removed from the routing table.

        :param host_pattern: exact string or compiled regex for the host
        :param path_pattern: exact string or compiled regex for the path
        :param method_pattern: exact string or compiled regex for the http method
        :param response: a string, dict/list (json), Response, or a (async) callable
            taking the request and returning a Response
        :param route: A Route object.  Overrides all args except for `response`.
                        Useful for custom matching.
        :param body_pattern: exact string or compiled regex for the request body
        :param match_querystring: whether `path_pattern` should include the querystring
        :param repeat: number of times the route may be used. `math.inf` for unlimited
        """
        if isinstance(host_pattern, str):
            host_pattern = host_pattern.lower()

        if isinstance(method_pattern, str):
            method_pattern = method_pattern.lower()

        if route is None:
            route = Route(
                method_pattern=method_pattern,
                host_pattern=host_pattern,
                path_pattern=path_pattern,
                body_pattern=body_pattern,
                match_querystring=match_querystring,
                repeat=repeat,
            )

        self._responses.append((route, response))

    def add_local_passthrough(self, repeat: float = INFINITY) -> None:
        self.add(host_pattern=self.LOCALHOST, repeat=repeat, response=self.passthrough)

    async def _find_route(
        self, request: BaseRequest
    ) -> tuple[Route | None, ResponseSpec]:
        for i, (route, response) in enumerate(self._responses):
            if not await route.matches(request):
                continue

            route.repeat -= 1
            route.calls += 1

            if route.repeat <= 0:
                del self._responses[i]
            else:
                self._responses[i] = (route, copy(response))

            if i > 0 and self._first_unordered_route is None:
                self._first_unordered_route = route

            return route, response

        self._unmatched_requests.append(request)
        return None, ""

    async def _prepare_response(
        self, request: BaseRequest, response: ResponseSpec
    ) -> StreamResponse:
        """Prepare response, depends on type."""
        result = response(request) if callable(response) else response
        if inspect.isawaitable(result):
            result = await result

        if isinstance(result, StreamResponse):
            return result

        if isinstance(result, (str, bytes)):
            return self.Response(body=result)

        if isinstance(result, (dict, list)):
            return json_response(data=result)

        raise TypeError(f"aresponses: unsupported response type {type(result)!r}")

    async def passthrough(self, request: BaseRequest) -> web.Response:
        """Make non-mocked network request"""

        class DirectTcpConnector(TCPConnector):
            async def _create_connection(slf, *args, **kwargs):  # type: ignore[override]
                return await self._old_create_connection(slf, *args, **kwargs)

        class DirectClientRequest(ClientRequest):
            __init__ = self._old_init

            def is_ssl(slf) -> bool:
                return self._old_is_ssl(slf)

        scheme = "https" if request.headers["AResponsesIsSSL"] else "http"
        url = URL(f"{scheme}://{request.host}{request.raw_path}", encoded=True)

        headers = request.headers.copy()
        del headers["AResponsesIsSSL"]

        async with (
            ClientSession(
                connector=DirectTcpConnector(), request_class=DirectClientRequest
            ) as session,
            session.request(
                request.method,
                url,
                headers=headers,
                data=await request.read(),
            ) as r,
        ):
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
        # no listening socket: each connection is a socket pair, one end served
        # here, so socket blockers (e.g. Home Assistant's pytest-socket) don't apply
        self._loop = loop = asyncio.get_running_loop()
        self.runner = runner = await self._make_runner(handler_cancellation=True)
        await runner.setup()
        server = runner.server
        assert server is not None

        self._old_create_connection = TCPConnector._create_connection

        async def _connect_to_mock(connector, *_):  # (req, traces, timeout)
            ours, theirs = socket.socketpair()
            accept = loop.connect_accepted_socket(server, theirs)
            # the client may run on another loop (the aioresponses drop-in does)
            await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(accept, loop))
            _, proto = await connector._loop.create_connection(
                connector._factory, sock=ours
            )
            return proto

        TCPConnector._create_connection = _connect_to_mock  # ty: ignore[invalid-assignment]

        self._old_is_ssl = ClientRequest.is_ssl

        def new_is_ssl(_self):
            return False

        ClientRequest.is_ssl = new_is_ssl  # ty: ignore[invalid-assignment]

        # store whether a request was an SSL request in the `AResponsesIsSSL` header
        self._old_init = ClientRequest.__init__

        def new_init(_self, *largs, **kwargs):
            self._old_init(_self, *largs, **kwargs)

            is_ssl = "1" if self._old_is_ssl(_self) else ""
            _self.headers["AResponsesIsSSL"] = is_ssl

        ClientRequest.__init__ = new_init  # ty: ignore[invalid-assignment]

        # raise errors from the mock server (e.g. no route matched) in the client
        self._old_start = ClientResponse.start

        async def new_start(_self, connection):
            response = await self._old_start(_self, connection)
            error_id = _self.headers.get(_CLIENT_ERROR_HEADER)
            if error_id is not None:
                _self.close()
                raise self._client_errors.pop(error_id)
            return response

        ClientResponse.start = new_start  # ty: ignore[invalid-assignment]

        return self

    async def __aexit__(self, exc_type, exc_value, traceback) -> None:
        TCPConnector._create_connection = self._old_create_connection
        ClientRequest.is_ssl = self._old_is_ssl
        ClientRequest.__init__ = self._old_init
        ClientResponse.start = self._old_start

        await self.close()

    def assert_no_unused_routes(self, ignore_infinite_repeats: bool = False) -> None:
        """
        Raise if a route has uses left.

        A `repeat=math.inf` route counts as used once it has been called at least
        once, or always with `ignore_infinite_repeats=True`.
        """
        for route, _ in self._responses:
            if route.repeat == self.INFINITY and (
                ignore_infinite_repeats or route.calls
            ):
                continue
            raise UnusedRouteError(f"Unused Route: {route}")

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
