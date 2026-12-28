import asyncio
import contextlib
import inspect
import itertools
import json
import logging
import math
import re
import socket
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from copy import copy, deepcopy
from dataclasses import dataclass
from typing import Any, NamedTuple, Self

import aiohttp.client
import aiohttp.http_parser
import pytest_asyncio
from aiohttp import (
    ClientConnectorError,
    ClientOSError,
    ClientSession,
    DummyCookieJar,
    HttpVersion11,
    ServerDisconnectedError,
    web,
)
from aiohttp.client_reqrep import ClientRequest, ClientResponse
from aiohttp.connector import TCPConnector
from aiohttp.test_utils import BaseTestServer
from aiohttp.tracing import Trace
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
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)

# encodings aiohttp's HttpParser automatically decompresses on incoming requests
_AUTO_DECOMPRESSED_ENCODINGS = frozenset(
    {"gzip", "deflate", "br"}
    | ({"zstd"} if hasattr(aiohttp.http_parser, "HAS_ZSTD") else set())
)

# auto-generated aiohttp client request headers to avoid injecting when absent
_AUTO_REQUEST_HEADERS = ("Accept", "Accept-Encoding", "Content-Type", "User-Agent")

# longest part of a request body shown in an error
_MAX_BODY_SHOWN = 200

_CLIENT_ERROR_IDS = itertools.count()
_POOL_IDS = itertools.count()


class _PropagatedError(Exception):
    """Bypasses aiohttp's retry/OSError wrapping until unwrapped at _request."""

    def __init__(self, error: BaseException) -> None:
        self.error = error


def _raise_if_not_the_mocks(error: BaseException) -> None:
    """Re-raise what must not be handed to the client: Ctrl-C, exit, and the
    cancellation of the server's own task. pytest.fail/skip and the like are
    BaseExceptions too, but belong to the test that made the request."""
    if isinstance(error, (KeyboardInterrupt, SystemExit)):
        raise error
    task = asyncio.current_task()
    if isinstance(error, asyncio.CancelledError) and task and task.cancelling():
        raise error


def _needs_propagation_wrapper(error: BaseException) -> bool:
    if isinstance(error, ServerDisconnectedError):
        return True
    if isinstance(error, ClientConnectorError):
        return False
    if isinstance(error, ClientOSError):
        return True
    if isinstance(error, OSError):
        return not (error.errno is None and isinstance(error, TimeoutError))
    return False


def _hop_by_hop_names(headers: Any) -> frozenset[str]:
    extra: set[str] = set()
    for value in headers.getall("Connection", ()):
        for token in value.split(","):
            name = token.strip().lower()
            if name:
                extra.add(name)
    return _HOP_BY_HOP_HEADERS | extra if extra else _HOP_BY_HOP_HEADERS


@dataclass
class _AiohttpOriginals:
    create_connection: Any
    is_ssl: Any
    connection_key: Any
    init: Any
    start: Any
    request: Any
    send_request_exception: Any
    build_client_middlewares: Any
    direct_request_cls: type[ClientRequest]
    direct_response_cls: type[ClientResponse]


_ACTIVE_SERVERS: list["ResponsesMockServer"] = []
_ORIGINALS: _AiohttpOriginals | None = None
_PATCH_LOCK = threading.Lock()


def _install_patches() -> _AiohttpOriginals:
    global _ORIGINALS
    if _ORIGINALS is not None:
        return _ORIGINALS

    orig_create_connection = TCPConnector._create_connection
    orig_is_ssl = ClientRequest.is_ssl
    orig_init = ClientRequest.__init__
    orig_start = ClientResponse.start
    orig_request = ClientSession._request
    orig_send_request_exception = Trace.send_request_exception
    orig_build_middlewares = getattr(aiohttp.client, "build_client_middlewares", None)
    orig_connection_key = ClientRequest.connection_key

    class _DirectClientRequest(ClientRequest):
        connection_key = orig_connection_key
        __init__ = orig_init

        def is_ssl(slf) -> bool:
            return orig_is_ssl(slf)

    class _DirectClientResponse(ClientResponse):
        start = orig_start

    async def _connect_to_mock(connector, *_):  # (req, traces, timeout)
        return await _ACTIVE_SERVERS[-1]._connect(connector)

    TCPConnector._create_connection = _connect_to_mock  # ty: ignore[invalid-assignment]

    def _connection_key_mock(_self):
        # one pool per mock: a connection kept alive from before the mock, or
        # from another mock, must not carry this mock's requests (nor ours later)
        key = orig_connection_key.fget(_self)
        pool = hash((key.proxy_headers_hash, _ACTIVE_SERVERS[-1]._pool_id))
        if hasattr(key, "_replace"):  # a NamedTuple since aiohttp 3.10
            return key._replace(proxy_headers_hash=pool)
        import attr  # aiohttp 3.9: an attrs class

        return attr.evolve(key, proxy_headers_hash=pool)

    ClientRequest.connection_key = property(_connection_key_mock)  # ty: ignore[invalid-assignment]

    def _is_ssl_mock(_self):
        return False

    ClientRequest.is_ssl = _is_ssl_mock  # ty: ignore[invalid-assignment]

    def _init_mock(_self, *largs, **kwargs):
        orig_init(_self, *largs, **kwargs)
        is_ssl = "1" if orig_is_ssl(_self) else ""
        _self.headers[_SSL_HEADER] = is_ssl

    ClientRequest.__init__ = _init_mock  # ty: ignore[invalid-assignment]

    async def _start_mock(_self, connection):
        response = await orig_start(_self, connection)
        error_id = _self.headers.get(_CLIENT_ERROR_HEADER)
        if error_id is not None:
            for server in reversed(list(_ACTIVE_SERVERS)):
                error = server._client_errors.pop(error_id, None)
                if error is not None:
                    _self.close()
                    if _needs_propagation_wrapper(error):
                        raise _PropagatedError(error)
                    raise error
        return response

    ClientResponse.start = _start_mock  # ty: ignore[invalid-assignment]

    async def _request_mock(_self, *args, **kwargs):
        try:
            return await orig_request(_self, *args, **kwargs)
        except _PropagatedError as wrapper:
            propagated = wrapper.error
        raise propagated

    ClientSession._request = _request_mock  # ty: ignore[invalid-assignment]

    async def _send_request_exception_mock(trace_self, method, url, headers, exception):
        if isinstance(exception, _PropagatedError):
            exception = exception.error
        return await orig_send_request_exception(
            trace_self, method, url, headers, exception
        )

    Trace.send_request_exception = _send_request_exception_mock  # ty: ignore[invalid-assignment]

    if orig_build_middlewares is not None:

        def _build_middlewares_mock(handler, middlewares):
            if not middlewares:
                return orig_build_middlewares(handler, middlewares)

            propagated: list[BaseException] = []

            async def _unwrap_handler(req):
                try:
                    return await handler(req)
                except _PropagatedError as wrapper:
                    err = wrapper.error
                    propagated.append(err)
                raise err

            chain = orig_build_middlewares(_unwrap_handler, middlewares)

            async def _rewrap_handler(req):
                try:
                    return await chain(req)
                except Exception as exc:
                    if any(exc is e for e in propagated):
                        raise _PropagatedError(exc) from None
                    raise

            return _rewrap_handler

        aiohttp.client.build_client_middlewares = _build_middlewares_mock  # ty: ignore[invalid-assignment]

    _ORIGINALS = _AiohttpOriginals(
        create_connection=orig_create_connection,
        is_ssl=orig_is_ssl,
        connection_key=orig_connection_key,
        init=orig_init,
        start=orig_start,
        request=orig_request,
        send_request_exception=orig_send_request_exception,
        build_client_middlewares=orig_build_middlewares,
        direct_request_cls=_DirectClientRequest,
        direct_response_cls=_DirectClientResponse,
    )
    return _ORIGINALS


def _uninstall_patches() -> None:
    global _ORIGINALS
    if _ORIGINALS is None:
        return
    originals = _ORIGINALS
    _ORIGINALS = None

    TCPConnector._create_connection = originals.create_connection
    ClientRequest.is_ssl = originals.is_ssl
    ClientRequest.connection_key = originals.connection_key
    ClientRequest.__init__ = originals.init
    ClientResponse.start = originals.start
    ClientSession._request = originals.request
    Trace.send_request_exception = originals.send_request_exception
    if originals.build_client_middlewares is not None:
        aiohttp.client.build_client_middlewares = originals.build_client_middlewares


class _DirectTCPConnector(TCPConnector):
    def __init__(self, create_connection: Any, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._direct_create_connection = create_connection

    def _create_connection(self, *args: Any, **kwargs: Any) -> Any:  # type: ignore[override]
        return self._direct_create_connection(self, *args, **kwargs)

    def _close(self, *args: Any, **kwargs: Any) -> Any:  # type: ignore[override]
        if not args and not kwargs:
            # aiohttp 3.9's close() does not wait for SSL transport shutdown
            for conns in self._conns.values():
                for proto, _ in conns:
                    if proto.transport is not None and proto.transport.get_extra_info(
                        "sslcontext"
                    ):
                        proto.transport.abort()
        return super()._close(*args, **kwargs)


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


def _clone_response(response: Any) -> Any:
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
        host = request.host.lower()
        hosts: tuple[str, ...] = (host,)
        if "xn--" in host:  # match "exämple.com" as well as its "xn--" wire form
            with contextlib.suppress(UnicodeError, ValueError):
                url = URL(f"http://{host}")  # yarl decodes IDNA 2008, like it encodes
                port = f":{url.explicit_port}" if url.explicit_port else ""
                hosts = (host, f"{url.host}{port}")
        if not any(_text_matches_pattern(self.host_pattern, h) for h in hosts):
            return False

        if not self.match_querystring:
            paths: tuple[str, ...] = (request.path,)
        elif request.query_string:
            paths = (request.path_qs,)
        else:  # a client that puts "?" in the path sends it as %3F; 3.0 matched that
            paths = (request.path_qs, request.path)
        if not any(_text_matches_pattern(self.path_pattern, p) for p in paths):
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
class _Shaped:
    """A response spec with the `status`/`headers` given to `add()`."""

    response: ResponseSpec
    status: int | None
    headers: LooseHeaders | None


class RoutingLog(NamedTuple):
    request: BaseRequest
    route: Route | None
    response: StreamResponse | None


def _describe(request: BaseRequest) -> str:
    return f"{request.method} {request.host}{request.path_qs}"


def _decode(request: BaseRequest, body: bytes) -> str:
    try:
        return body.decode(request.charset or "utf-8", "replace")
    except LookupError:
        return body.decode("utf-8", "replace")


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
        # (route, response) pairs, as in 3.0: test suites unpack and rewrite this list
        self._responses: list[tuple[Route, ResponseSpec | _Shaped]] = []
        self._unmatched_requests: list[BaseRequest] = []
        self._first_unordered_route: Route | None = None
        self._history: list[RoutingLog] = []
        self._client_errors: dict[str, BaseException] = {}
        self._passthrough_session: ClientSession | None = None
        self._originals: _AiohttpOriginals | None = None
        self._entered = False
        self._pool_id = next(_POOL_IDS)
        super().__init__(host=host.strip("[]"), **kwargs)

    async def _connect(self, connector: TCPConnector) -> Any:
        """Open a socket pair: one end served here, the other is the client's."""
        loop, runner = self._loop, self.runner
        assert loop is not None
        assert runner is not None
        server = runner.server
        assert server is not None
        ours, theirs = socket.socketpair()
        started = False
        server_transport: asyncio.BaseTransport | None = None

        async def _accept() -> asyncio.BaseTransport:
            nonlocal started
            started = True
            try:
                transport, _ = await loop.connect_accepted_socket(server, theirs)
                return transport
            except BaseException:
                theirs.close()
                raise

        try:
            # the client may run on another loop (the aioresponses drop-in does)
            try:
                accept_fut = asyncio.run_coroutine_threadsafe(_accept(), loop)
            except BaseException:
                theirs.close()
                raise
            try:
                server_transport = await asyncio.wrap_future(accept_fut)
            except BaseException:
                accept_fut.cancel()

                def _cleanup(fut: Any) -> None:
                    if not started:
                        theirs.close()
                    elif not fut.cancelled() and fut.exception() is None:
                        with contextlib.suppress(RuntimeError):
                            loop.call_soon_threadsafe(fut.result().close)

                accept_fut.add_done_callback(_cleanup)
                raise
            _, proto = await connector._loop.create_connection(
                connector._factory, sock=ours
            )
            return proto
        except BaseException:
            ours.close()
            if server_transport is not None:
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(server_transport.close)
            raise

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
        changes: dict[str, Any] = {}
        if _SSL_HEADER in request.headers:
            changes["scheme"] = "https" if request.headers[_SSL_HEADER] else "http"
            changes["headers"] = request.headers.copy()
            del changes["headers"][_SSL_HEADER]
        if request.raw_path.startswith(("http://", "https://")):  # sent via proxy=
            # aiohttp's `host` drops the target's port here; route on the target
            target = URL(request.raw_path, encoded=True)
            host = (target.raw_host or "").rstrip(".")
            host = f"[{host}]" if ":" in host else host
            port = (
                f":{target.explicit_port}"
                if target.explicit_port and not target.is_default_port()
                else ""
            )
            changes["host"] = f"{host}{port}"
            rel_url = target.relative()
            if not rel_url.raw_path:
                rel_url = rel_url.with_path("/")
            changes["rel_url"] = rel_url
        if changes:
            request = request.clone(**changes)

        expect = request.headers.get("Expect")
        if expect is not None and request.version == HttpVersion11:
            if expect.lower() == "100-continue":
                await request.writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
                if hasattr(request.writer, "output_size"):
                    request.writer.output_size = 0
            else:
                raise web.HTTPExpectationFailed(text=f"Unknown Expect: {expect}")

        route = response = None
        error: BaseException | None = None
        try:
            found, body_mismatch = await self._find_route(request)
            if found is None:
                error = await self._unmatched_error(request, show_body=body_mismatch)
            else:
                route, spec = found
                response = await self._prepare_response(request, spec)
        except web.HTTPException as http_exc:
            response = http_exc
        except BaseException as e:  # noqa: BLE001 - re-raised in the client
            _raise_if_not_the_mocks(e)
            # a bug in the mock (or simulated failure): raise it in the test
            logger.warning("aresponses: mock handler raised %r", e)
            error = e
        # ensures the request content is loaded even if the handler didn't
        # need it. This makes it available in `aresponses.history`
        with contextlib.suppress(web.HTTPRequestEntityTooLarge):
            await request.read()
        self._history.append(RoutingLog(request, route, response))
        if error is not None:
            if request.writer.output_size > 0:
                raise error
            return self._client_error_response(error)
        assert response is not None
        if isinstance(response, web.HTTPException):
            raise response
        return response

    async def _unmatched_error(
        self, request: BaseRequest, *, show_body: bool = False
    ) -> UnmatchedRequestError:
        routes = "\n".join(f"  {r}" for r, _ in self._responses) or "  (none)"
        message = (
            f"aresponses: no route matched {_describe(request)}\n"
            f"Remaining routes:\n{routes}"
        )
        remaining_routes = {r for r, _ in self._responses}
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

    def _client_error_response(self, error: BaseException) -> web.Response:
        """A response the patched client turns back into `error`."""
        error_id = str(next(_CLIENT_ERROR_IDS))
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

        spec: ResponseSpec | _Shaped = response
        if status is not None or headers is not None:
            spec = _Shaped(response, status, headers)
        self._responses.append((route, spec))
        return route

    def add_local_passthrough(self, repeat: float = INFINITY) -> Route:
        return self.add(
            host_pattern=self.LOCALHOST, repeat=repeat, response=self.passthrough
        )

    async def _find_route(
        self, request: BaseRequest
    ) -> tuple[tuple[Route, ResponseSpec | _Shaped] | None, bool]:
        body_text: str | None = None
        body_mismatch = False

        async def get_body_text() -> str:
            nonlocal body_text
            if body_text is None:
                body_text = _decode(request, await request.read())
            return body_text

        for entry in list(self._responses):
            route, response = entry
            if type(route).matches is Route.matches:
                matched, route_body_mismatch = await route._matches_with_body(
                    request, get_body_text
                )
                if route_body_mismatch:
                    body_mismatch = True
            else:
                matched = await route.matches(request)

            if not matched:
                continue

            try:
                i = self._responses.index(entry)
            except ValueError:
                continue

            if self._first_unordered_route is None and any(
                r.repeat != self.INFINITY for r, _ in self._responses[:i]
            ):
                self._first_unordered_route = route

            route.repeat -= 1
            route.calls += 1

            if route.repeat <= 0:
                del self._responses[i]

            return (route, _clone_response(response)), False

        self._unmatched_requests.append(request)
        return None, body_mismatch

    async def _prepare_response(
        self,
        request: BaseRequest,
        response: ResponseSpec | _Shaped,
    ) -> StreamResponse:
        """Prepare response, depends on type."""
        status = headers = None
        if isinstance(response, _Shaped):
            response, status, headers = (
                response.response,
                response.status,
                response.headers,
            )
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
            parsed_headers = CIMultiDict(headers) if headers is not None else None
            if parsed_headers is not None and "content-type" in parsed_headers:
                return self.Response(
                    body=json.dumps(result).encode("utf-8"),
                    status=200 if status is None else status,
                    headers=parsed_headers,
                )
            return json_response(
                data=result,
                status=200 if status is None else status,
                headers=parsed_headers,
            )

        raise TypeError(f"aresponses: unsupported response type {type(result)!r}")

    def _get_passthrough_session(self) -> ClientSession:
        if self._passthrough_session is None:
            assert self._originals is not None
            self._passthrough_session = ClientSession(
                connector=_DirectTCPConnector(self._originals.create_connection),
                request_class=self._originals.direct_request_cls,
                response_class=self._originals.direct_response_cls,
                auto_decompress=False,
                cookie_jar=DummyCookieJar(),
            )
        return self._passthrough_session

    async def passthrough(self, request: BaseRequest) -> StreamResponse:
        """Make non-mocked network request"""
        # raw_path_qs, not str(): yarl writes a relative "//x" as "////x"
        target = request.rel_url.raw_path_qs
        url = URL(f"{request.scheme}://{request.host}{target}", encoded=True)
        strip_request_headers = _hop_by_hop_names(request.headers) | {"expect"}
        # aresponses' own routing headers (e.g. the aioresponses drop-in's call id)
        strip_request_headers |= {
            k.lower() for k in request.headers if k.lower().startswith("aresponses")
        }
        if (
            request.headers.get("Content-Encoding", "").lower()
            in _AUTO_DECOMPRESSED_ENCODINGS
        ):
            strip_request_headers |= {"content-encoding"}
        request_headers = CIMultiDict(
            (k, v)
            for k, v in request.headers.items()
            if k.lower() not in strip_request_headers
        )
        skip_auto_headers = tuple(
            h for h in _AUTO_REQUEST_HEADERS if h not in request_headers
        )
        body = await request.read()
        session = self._get_passthrough_session()
        async with session.request(
            request.method,
            url,
            headers=request_headers,
            skip_auto_headers=skip_auto_headers,
            data=body or None,
            allow_redirects=False,
        ) as r:
            strip_response_headers = _hop_by_hop_names(r.headers)
            if request.method.upper() == "HEAD":
                strip_response_headers -= {"content-length"}
            response_headers = CIMultiDict(
                (k, v)
                for k, v in r.headers.items()
                if k.lower() not in strip_response_headers
            )
            if r.content_length is None and request.method != "HEAD":
                # no declared length (server-sent events, long polling): pass on
                # each chunk as it arrives rather than waiting for the end
                stream = StreamResponse(
                    status=r.status, reason=r.reason, headers=response_headers
                )
                await stream.prepare(request)
                async for chunk in r.content.iter_any():
                    await stream.write(chunk)
                await stream.write_eof()
                return stream
            data = await r.read()
            return self.Response(
                body=data, status=r.status, reason=r.reason, headers=response_headers
            )

    async def __aenter__(self) -> Self:
        if self._entered:
            raise RuntimeError("ResponsesMockServer cannot be entered more than once")
        self._entered = True
        # no listening socket: each connection is a socket pair, one end served
        # here, so socket blockers (e.g. Home Assistant's pytest-socket) don't apply
        self._loop = asyncio.get_running_loop()
        try:
            self.runner = await self._make_runner(handler_cancellation=True)
            await self.runner.setup()
        except BaseException:
            await self.close()
            raise

        with _PATCH_LOCK:
            _ACTIVE_SERVERS.append(self)
            self._originals = _install_patches()

        return self

    async def __aexit__(self, exc_type, exc_value, traceback) -> None:
        with _PATCH_LOCK:
            if self in _ACTIVE_SERVERS:
                _ACTIVE_SERVERS.remove(self)
            if not _ACTIVE_SERVERS:
                _uninstall_patches()

        self._client_errors.clear()

        try:
            await self.close()  # first: a handler still running may open the session
        finally:
            if self._passthrough_session is not None:
                session = self._passthrough_session
                self._passthrough_session = None
                await session.close()

        if self._strict and exc_type is None:
            self.assert_plan_strictly_followed()

    def assert_no_unused_routes(self, ignore_infinite_repeats: bool = False) -> None:
        """
        Raise if a route has uses left.

        A `repeat=math.inf` route counts as used once it has been called at least
        once, or always with `ignore_infinite_repeats=True`.
        """
        unused = [
            r
            for r, _ in self._responses
            if not (r.repeat == self.INFINITY and (ignore_infinite_repeats or r.calls))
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
