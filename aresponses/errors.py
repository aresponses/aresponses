from aiohttp import ServerDisconnectedError


class AresponsesAssertionError(AssertionError):
    pass


class NoRouteFoundError(AresponsesAssertionError):
    pass


class UnusedRouteError(AresponsesAssertionError):
    pass


class UnorderedRouteCallError(AresponsesAssertionError):
    pass


class UnmatchedRequestError(ServerDisconnectedError):
    """
    Raised by the aiohttp client when a request matches no route.

    Subclasses `ServerDisconnectedError`, the error aresponses has always caused
    for unmatched requests, so existing error handling still applies.
    """
