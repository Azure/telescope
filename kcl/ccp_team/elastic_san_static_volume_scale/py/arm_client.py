"""Call Azure Resource Manager under the Elastic SAN throttles.

ArmClient retries throttled and transient failures and paces writes and List
calls, so its callers send as many requests concurrently as they like.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import time
from collections import deque
from typing import Any, Awaitable, Callable

import aiohttp


ARM_ENDPOINT = "https://management.azure.com"
# Microsoft.ElasticSan; request() adds it to a bare resource ID.
API_VERSION = "2023-01-01"

# Microsoft.ElasticSan throttles writes per subscription at roughly 3,600 per
# hour plus a short burst window. Stay under both: 3,000 per hour (the extra
# 10 s keeps the oldest write safely outside the service's own hour) and 10 per
# second.
WRITE_WINDOWS = ((3_000, 3_610.0), (10, 1.0))
# List calls have their own bucket (List_ObservationWindow_00:05:00), measured
# at about 100 per 5 minutes.
LIST_WINDOWS = ((90, 300.0),)
# Attempts per request, the first one included. Neither count is tuned.
# A read that runs out of attempts fails the whole run, so it gets 24: when ARM
# names no Retry-After, that is 10 minutes of backoff, two of the 5-minute List
# windows.
READ_ATTEMPTS = 24
# A volume write that runs out is only logged, and the next reconcile round
# sends it again. Every attempt also takes a slot of the write limiter, so a
# write gets 8: 2 minutes of backoff.
WRITE_ATTEMPTS = 8
RETRYABLE_STATUSES = (429, 500, 502, 503, 504)


class ArmError(RuntimeError):
    def __init__(self, status: int, method: str, url: str, body: str):
        super().__init__(f"ARM {method} {url} returned {status}: {body[:500]}")
        self.status = status


class RateLimiter:
    """Admits one call at a time once every sliding window has room for it.

    Each window is (limit, seconds): at most `limit` calls in any stretch of
    `seconds`.
    """

    def __init__(
        self,
        windows: tuple[tuple[int, float], ...],
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self.windows = windows
        # Per window, the admission times that are still inside it.
        self.admitted: list[deque[float]] = [deque() for _ in windows]
        self.clock = clock
        self.sleep = sleep
        self.lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self.lock:
            while True:
                now = self.clock()
                wait = 0.0
                for (limit, seconds), admitted in zip(self.windows, self.admitted):
                    while admitted and now - admitted[0] >= seconds:
                        admitted.popleft()
                    if len(admitted) >= limit:
                        wait = max(wait, admitted[0] + seconds - now)
                if wait == 0:
                    for admitted in self.admitted:
                        admitted.append(now)
                    return
                if wait >= 60:
                    print(f"[rate-limit] waiting {wait:.0f}s", flush=True)
                await self.sleep(wait)


class ArmClient:
    def __init__(
        self,
        write_limiter: RateLimiter | None = None,
        list_limiter: RateLimiter | None = None,
    ):
        self.write_limiter = write_limiter or RateLimiter(WRITE_WINDOWS)
        self.list_limiter = list_limiter or RateLimiter(LIST_WINDOWS)
        self.token = ""
        self.token_expires_on = 0.0
        self.token_lock = asyncio.Lock()
        self.session: aiohttp.ClientSession | None = None

    async def __aenter__(self) -> ArmClient:
        self.session = aiohttp.ClientSession(
            # The limiters pace the requests; the connection cap only bounds
            # how many slow responses can be open at once.
            connector=aiohttp.TCPConnector(limit=500, ttl_dns_cache=300),
            # A hung request fails after 15 minutes instead of stalling the run.
            timeout=aiohttp.ClientTimeout(total=900),
        )
        return self

    async def __aexit__(self, *_: object) -> None:
        if self.session:
            await self.session.close()

    async def access_token(self) -> str:
        async with self.token_lock:
            # Refresh 5 minutes early so a token never expires mid-request.
            if self.token_expires_on - time.time() <= 300:
                completed = await asyncio.to_thread(
                    subprocess.run,
                    [
                        "az",
                        "account",
                        "get-access-token",
                        "--resource",
                        ARM_ENDPOINT,
                        "--output",
                        "json",
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                )
                payload = json.loads(completed.stdout)
                self.token = payload["accessToken"]
                self.token_expires_on = float(payload["expires_on"])
            return self.token

    async def _send_request_once(
        self, method: str, url: str, payload: dict[str, Any] | None
    ) -> tuple[int, dict[str, str], str]:
        """One HTTP round trip: (status, lower-cased headers, body text)."""
        if not self.session:
            raise RuntimeError("ArmClient must be used as an async context manager")
        async with self.session.request(
            method,
            url,
            json=payload,
            headers={"Authorization": f"Bearer {await self.access_token()}"},
        ) as response:
            headers = {key.casefold(): value for key, value in response.headers.items()}
            return response.status, headers, await response.text()

    async def request(
        self,
        method: str,
        resource_id_or_url: str,
        payload: dict[str, Any] | None = None,
        is_list: bool = False,
    ) -> dict[str, Any]:
        """Call ARM, retrying throttled and transient failures.

        Every attempt, retries included, takes a slot from the write limiter
        if it is a PUT or DELETE, and from the List limiter if `is_list`, so
        callers never pace requests themselves.
        """
        url = resource_id_or_url
        if not url.startswith("https://"):
            url = f"{ARM_ENDPOINT}{url}?api-version={API_VERSION}"
        attempts = READ_ATTEMPTS if method == "GET" else WRITE_ATTEMPTS
        for attempt in range(1, attempts + 1):
            if method != "GET":
                await self.write_limiter.acquire()
            elif is_list:
                await self.list_limiter.acquire()
            status, headers, text = await self._send_request_once(method, url, payload)
            if 200 <= status < 300:
                return json.loads(text) if text else {}
            if status not in RETRYABLE_STATUSES or attempt == attempts:
                raise ArmError(status, method, url, text)
            if "retry-after" in headers:
                delay = float(headers["retry-after"])
            elif "x-ms-retry-after-ms" in headers:
                delay = float(headers["x-ms-retry-after-ms"]) / 1_000
            else:
                delay = min(2**attempt, 30)
            print(
                f"[arm-retry] {method} status={status} "
                f"attempt={attempt}/{attempts} delay={delay:.3f}s",
                flush=True,
            )
            await asyncio.sleep(delay)
        raise AssertionError("unreachable")

    async def list_all(self, resource_id: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        next_url: str | None = resource_id
        while next_url:
            page = await self.request("GET", next_url, is_list=True)
            items.extend(page.get("value", []))
            next_url = page.get("nextLink")
        return items

    async def wait_succeeded(
        self, resource_id: str, timeout_seconds: int = 1_800
    ) -> dict[str, Any]:
        """Return the resource once its provisioningState is Succeeded.

        The default of 30 minutes is untuned: a run that created a SAN, a
        volume group and 100 volumes took under 6 minutes in all.
        """
        deadline = time.monotonic() + timeout_seconds
        while True:
            resource = await self.request("GET", resource_id)
            state = resource.get("properties", {}).get("provisioningState")
            if state == "Succeeded":
                return resource
            if state in ("Failed", "Canceled"):
                raise RuntimeError(f"{resource_id} reached {state}")
            if time.monotonic() >= deadline:
                raise TimeoutError(f"timed out waiting for {resource_id}")
            await asyncio.sleep(10)
