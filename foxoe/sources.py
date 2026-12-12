"""Bounded, cached JSON reads. Data-source credentials stay on the appliance."""
import asyncio
import ipaddress
import json
import math
import os
import socket
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx


def system_stats():
    """Read load and optional Linux memory and temperature metrics; use None if absent."""
    result = {"load1": round(os.getloadavg()[0], 2), "memoryPercent": None, "memoryUsedMiB": None, "memoryTotalMiB": None, "temperatureC": None}
    try:
        values = {line.split(':')[0]: int(line.split()[1]) for line in Path('/proc/meminfo').read_text().splitlines() if line.startswith(('MemTotal:', 'MemAvailable:'))}
        total = values['MemTotal']
        used = total - values['MemAvailable']
        result.update(memoryPercent=round(used / total * 100, 1), memoryUsedMiB=round(used / 1024), memoryTotalMiB=round(total / 1024))
    except (OSError, ValueError, KeyError, ZeroDivisionError):
        pass
    try:
        result['temperatureC'] = round(int(Path('/sys/class/thermal/thermal_zone0/temp').read_text()) / 1000, 1)
    except (OSError, ValueError):
        pass
    return result


def sanitize(value, secret="", depth=0):
    """Remove sensitive keys and redact the configured secret in bounded JSON data.

    Lists, strings and nesting are truncated for display. This is a conservative
    presentation filter, not a general guarantee that arbitrary data is secret-free.
    """
    if depth > 20:
        return None
    if isinstance(value, dict):
        return {key: sanitize(item, secret, depth + 1) for key, item in value.items()
                if not any(word in key.lower() for word in ("password", "secret", "token", "authorization", "api_key", "apikey"))}
    if isinstance(value, list):
        return [sanitize(item, secret, depth + 1) for item in value[:200]]
    if isinstance(value, str):
        return value.replace(secret, "[redacted]")[:2000] if secret else value[:2000]
    return value


class Sources:
    """Poll configured JSON endpoints while keeping credentials and cache state local."""
    def __init__(self, controller, client=None):
        """Initialize the cache and four-request capacity, optionally using a test client."""
        self.controller = controller
        self.client = client
        self.cache = {}
        self.next_fetch = {}
        self.semaphore = asyncio.Semaphore(4)

    async def fetch(self, source):
        """Refresh a saved source only if the configuration revision remains current.

        A failed fetch retains the previous successful value and timestamp while
        recording the new error. Draft preview results do not alter this schedule.
        """
        revision = self.controller.config.revision
        entry = await self.preview(source)
        if revision == self.controller.config.revision:
            if entry['error']:
                previous = self.cache.get(source.id, {})
                entry.update(value=previous.get('value'), updatedAt=previous.get('updatedAt'))
            self.cache[source.id] = entry
            self.next_fetch[source.id] = (source.model_dump_json(), time.monotonic() + source.interval)

    async def preview(self, source):
        """Fetch an isolated snapshot without changing saved data or polling."""
        try:
            # Bound the whole operation, including DNS and a slow trickle of body
            # bytes, rather than resetting the deadline for every received chunk.
            async with asyncio.timeout(8):
                return await self._fetch(source)
        except TimeoutError:
            return {"value": None, "error": "source_unavailable", "updatedAt": None}

    async def _fetch(self, source):
        """Fetch and sanitize one bounded response inside the shared concurrency limit.

        Reject link-local destinations, missing credentials and invalid JSON. Return
        a generic error entry without exposing upstream response or exception data.
        """
        async with self.semaphore:
            try:
                if self.client is None:
                    raise ValueError('source_client_not_ready')
                # Local/LAN endpoints are intentional for a self-hosted kiosk.
                # Reject metadata/link-local destinations and never follow a
                # redirect that could carry credentials to another service.
                host = urlsplit(source.url).hostname
                addresses = await asyncio.to_thread(socket.getaddrinfo, host, None)
                if any(ipaddress.ip_address(entry[4][0]).is_link_local for entry in addresses):
                    raise ValueError("unsafe_destination")
                secret = os.environ.get(source.authEnv, "") if source.authEnv else ""
                if source.authEnv and not secret:
                    raise ValueError("missing_credential")
                headers = {"Accept": "application/json"}
                if secret:
                    headers["Authorization"] = "Bearer " + secret
                async with self.client.stream("GET", source.url, headers=headers, follow_redirects=False, timeout=5) as response:
                    response.raise_for_status()
                    data = bytearray()
                    async for chunk in response.aiter_bytes():
                        data.extend(chunk)
                        if len(data) > 262144:
                            raise ValueError("response_too_large")
                    def invalid_constant(value):
                        """Reject JSON extensions such as NaN and Infinity."""
                        raise ValueError('invalid_json_constant')
                    def finite_number(value):
                        """Reject numeric overflow even when the JSON token itself is syntactically valid."""
                        number = float(value)
                        if not math.isfinite(number):
                            raise ValueError('invalid_json_number')
                        return number
                    value = sanitize(json.loads(data, parse_constant=invalid_constant, parse_float=finite_number), secret)
                entry = {"value": value, "error": None, "updatedAt": time.time()}
            except (httpx.HTTPError, OSError, ValueError, RecursionError):
                # Do not return upstream messages, request URLs or credential data.
                entry = {"value": None, "error": "source_unavailable", "updatedAt": None}
            return entry

    async def run(self):
        """Own the HTTP client, discard removed caches and poll changed or due sources."""
        async with httpx.AsyncClient(trust_env=False) as client:
            self.client = client
            while True:
                configured = self.controller.config.sources
                valid = {source.id for source in configured}
                self.cache = {key: value for key, value in self.cache.items() if key in valid}
                self.cache["system"] = {"value": system_stats(), "error": None, "updatedAt": time.time()}
                due = [source for source in configured if self.next_fetch.get(source.id, (None, 0))[0] != source.model_dump_json() or self.next_fetch[source.id][1] <= time.monotonic()]
                if due:
                    await asyncio.gather(*(self.fetch(source) for source in due))
                await asyncio.sleep(2)
