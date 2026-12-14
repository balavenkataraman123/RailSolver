"""HTTP helper: disk cache, per-host rate limiting, retry with exponential backoff."""
import hashlib
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlparse

import socket

import requests
import urllib3.util.connection

# Python's HTTP stack tries IPv6 first and, on networks where IPv6 is broken, waits
# ~2 minutes per request before falling back (curl/browsers switch within ms).
# Use IPv4 unless RAILSIM_ALLOW_IPV6=1.
if os.environ.get("RAILSIM_ALLOW_IPV6") != "1":
    urllib3.util.connection.allowed_gai_family = lambda: socket.AF_INET
CONNECT_TIMEOUT = 10  # seconds to establish a connection; the read timeout is separate

CACHE_DIR = Path(os.environ.get("RAILSIM_CACHE", Path.home() / ".cache" / "railsim"))
USER_AGENT = "railsim/0.1 (rail trip-time simulator)"
_last_call: dict[str, float] = {}
_local = threading.local()
SERVICE_NAMES = {
    "router.project-osrm.org": "OSRM driving directions",
    "api.open-meteo.com": "Open-Meteo elevation",
    "api.opentopodata.org": "OpenTopoData elevation",
}


def service_name(host):
    if host in SERVICE_NAMES:
        return f"{SERVICE_NAMES[host]} ({host})"
    if "overpass" in host:
        return f"Overpass rail data ({host})"
    return host


def _reason(r):
    """Short human-readable reason from an error response body (often HTML)."""
    text = re.sub(r"<[^>]+>", " ", r.text or "")
    text = re.sub(r"\s+", " ", text).strip()
    return text[:200]


_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="railsim-http")


class _BadReply(Exception):
    pass


class Cancelled(Exception):
    """Raised inside a build when its cancel check returns a reason."""


def set_cancel_check(fn):
    """fn() -> None to continue, or a message string to stop. Applies to the current thread."""
    _local.check = fn


def check_cancel():
    fn = getattr(_local, "check", None)
    reason = fn() if fn else None
    if reason:
        raise Cancelled(reason)


def _sleep(seconds):
    end = time.time() + seconds
    while (left := end - time.time()) > 0:
        check_cancel()
        time.sleep(min(0.25, left))


def fetch_json(url, params=None, data=None, min_interval=0.0, retries=6, timeout=300):
    """GET (or POST when `data` is given) and return parsed JSON, caching on disk."""
    key = hashlib.sha256(json.dumps([url, params, data], sort_keys=True).encode()).hexdigest()
    path = CACHE_DIR / key[:2] / f"{key}.json"
    check_cancel()
    if path.exists():
        return json.loads(path.read_text())

    host = urlparse(url).netloc
    delay = 2.0
    last_err = None
    for _ in range(retries):
        wait = _last_call.get(host, 0) + min_interval - time.time()
        if wait > 0:
            _sleep(wait)
        try:
            headers = {"User-Agent": USER_AGENT}
            if data is not None:
                fut = _pool.submit(requests.post, url, data=data, headers=headers, timeout=(CONNECT_TIMEOUT, timeout))
            else:
                fut = _pool.submit(requests.get, url, params=params, headers=headers, timeout=(CONNECT_TIMEOUT, timeout))
            while True:  # wait, but stay cancellable (an abandoned request just finishes in the background)
                check_cancel()
                try:
                    r = fut.result(timeout=0.25)
                    break
                except TimeoutError:
                    continue
            _last_call[host] = time.time()
            if r.status_code in (429, 500, 502, 503, 504):
                why = "rate limited (too many requests)" if r.status_code == 429 else "server busy or failing"
                last_err = f"HTTP {r.status_code}, {why}: {_reason(r)}"
            else:
                if r.status_code >= 400:
                    raise RuntimeError(f"{service_name(host)} rejected the request: HTTP {r.status_code}: {_reason(r)}")
                try:
                    result = r.json()
                except ValueError:
                    raise _BadReply(f"reply was not JSON: {_reason(r)}")
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(result))
                return result
        except requests.Timeout:
            last_err = f"no reply within {timeout} s"
            _last_call[host] = time.time()
        except requests.ConnectionError as e:
            last_err = f"could not connect ({type(e).__name__}); check your internet connection"
            _last_call[host] = time.time()
        except (requests.RequestException, _BadReply) as e:
            last_err = str(e)
            _last_call[host] = time.time()
        _sleep(delay)
        delay = min(delay * 2, 60)
    raise RuntimeError(f"{service_name(host)} failed after {retries} attempts. Last error: {last_err}")
