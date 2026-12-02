from time import monotonic, sleep

import httpx


class CollectionError(ValueError):
    """Failure that leaves the previous candidates untouched."""

    def __init__(self, message, *, code=None):
        super().__init__(message)
        self.collection_code = code


class Budget:
    def __init__(self, seconds: float = 30 * 60):
        self.deadline = monotonic() + seconds

    def remaining(self) -> float:
        return self.deadline - monotonic()

    def timeout(self, limit: float) -> float:
        remaining = self.remaining()
        if remaining <= 0:
            raise CollectionError("采集总时限已到", code="collection_budget")
        return min(limit, remaining)

    def wait(self, seconds: float) -> bool:
        if self.remaining() <= seconds:
            return False
        sleep(seconds)
        return True


def request_bounded(
    client: httpx.Client,
    method: str,
    url: str,
    budget: Budget,
    *,
    max_bytes: int,
    headers: dict[str, str] | None = None,
    json_body: dict | None = None,
    timeout: float = 15,
    before_send=None,
) -> tuple[int, httpx.Headers, bytes]:
    request_timeout = budget.timeout(timeout)
    if before_send is not None:
        before_send()
    with client.stream(method, url, headers=headers, json=json_body, timeout=request_timeout) as response:
        body = bytearray()
        for chunk in response.iter_bytes():
            budget.timeout(timeout)
            if len(body) + len(chunk) > max_bytes:
                raise CollectionError("响应超过大小上限")
            body.extend(chunk)
        budget.timeout(timeout)
        return response.status_code, response.headers, bytes(body)


def fetch(
    client: httpx.Client,
    url: str,
    budget: Budget,
    *,
    max_bytes: int,
    headers: dict[str, str] | None = None,
    before_send=None,
) -> tuple[int, httpx.Headers, bytes]:
    try:
        return request_bounded(client, "GET", url, budget, max_bytes=max_bytes, headers=headers,
                               before_send=before_send)
    except httpx.HTTPError as error:
        # HTTP exception details can contain proxy URLs or request credentials.
        raise CollectionError(type(error).__name__) from error
