"""Keep credentials on their configured origin, including SDK downloads."""

from urllib.parse import urljoin

import httpx

from ..request_retry import RequestRefused


def check_destination(origin, destination):
    start, end = httpx.URL(origin), httpx.URL(destination)
    if start.host == end.host and (
        (start.scheme, start.port) == (end.scheme, end.port)
        or (start.scheme, start.port, end.scheme, end.port)
        == ("http", None, "https", None)
    ):
        return
    raise RequestRefused(
        "The service tried to send a request to a different origin. Set the final service address directly."
    )


def guard_client(client):
    # SDK copies share the HTTP transport. A request hook also sees absolute
    # batch result URLs, which are not redirects.
    transport = getattr(client, "_client", None)
    if isinstance(transport, (httpx.Client, httpx.AsyncClient)):
        origin = str(client.base_url)

        def check(request):
            check_destination(origin, request.url)

        async def check_async(request):
            check(request)

        transport.event_hooks["request"].append(
            check_async if isinstance(transport, httpx.AsyncClient) else check
        )
    return client


def check_redirect(response, **kwargs):
    if response.is_redirect:
        check_destination(
            response.url, urljoin(response.url, response.headers["Location"])
        )
