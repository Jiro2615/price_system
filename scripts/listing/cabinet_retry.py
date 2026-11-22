"""Bounded retries for Cabinet reads and same-path overwrite uploads only."""
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import math
import time

import requests

RETRY_DELAYS = (2.0, 5.0, 10.0)
TRANSIENT_HTTP = {408, 429, 500, 502, 503, 504}
MAX_RETRY_AFTER = 60.0


def _delay(response, default):
    headers = getattr(response, 'headers', {}) or {}
    raw = headers.get('Retry-After', '')
    delay = default
    if isinstance(raw, str) and raw.strip():
        try:
            requested = float(raw)
        except ValueError:
            try:
                stamp = parsedate_to_datetime(raw)
                requested = (stamp - datetime.now(timezone.utc)).total_seconds()
            except (ValueError, TypeError, OverflowError):
                return default
        if math.isfinite(requested):
            delay = max(default, requested)
    # Do not retry earlier than a long server-requested cooldown or wait forever.
    return delay if delay <= MAX_RETRY_AFTER else None


def cabinet_request_with_retry(operation, *, name, sleep=None):
    """Four total attempts. Never wrap an entire listing or folder creation."""
    sleep = sleep or time.sleep
    for attempt in range(len(RETRY_DELAYS) + 1):
        response = None
        error = None
        try:
            response = operation()
        except requests.exceptions.SSLError:
            raise
        except (requests.Timeout, requests.ConnectionError) as exc:
            error = exc
        transient = error is not None or int(response.status_code) in TRANSIENT_HTTP
        if not transient or attempt == len(RETRY_DELAYS):
            if error is not None:
                raise error
            return response
        delay = _delay(response, RETRY_DELAYS[attempt])
        if delay is None:
            return response
        reason = type(error).__name__ if error is not None else f'HTTP {response.status_code}'
        # No headers, response bodies, credentials or product payloads in logs.
        print(f'R-Cabinet {name}: {reason}; {delay:g}秒後に再試行 {attempt + 1}/3', flush=True)
        if response is not None and callable(getattr(response, 'close', None)):
            response.close()
        sleep(delay)
