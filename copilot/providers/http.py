from __future__ import annotations

import hashlib
import json
import time
import urllib.error
import urllib.request
from pathlib import Path

from .base import AuthError, ProviderError

USER_AGENT = "douyin-creator-copilot/0.2"


def _retry_delays(attempt: int) -> float:
    return min(30.0, 2.0 * (2**attempt))


def request(
    method: str,
    url: str,
    headers: dict | None = None,
    body: dict | None = None,
    timeout: int = 60,
    retries: int = 3,
) -> dict:
    data = None
    send_headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if headers:
        send_headers.update(headers)
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        send_headers["Content-Type"] = "application/json"

    last_error: ProviderError | None = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, data=data, headers=send_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                payload = resp.read()
                return json.loads(payload.decode("utf-8")) if payload else {}
        except urllib.error.HTTPError as exc:
            text = exc.read().decode("utf-8", errors="replace")
            try:
                detail = json.loads(text)
            except json.JSONDecodeError:
                detail = {"message": text}
            message = _error_message(detail) or f"HTTP {exc.code}"
            if exc.code in (401, 403):
                raise AuthError(f"{method} {url} -> {exc.code}: {message}", status=exc.code)
            retryable = exc.code == 429 or exc.code >= 500
            last_error = ProviderError(f"{method} {url} -> {exc.code}: {message}", retryable=retryable, status=exc.code)
            if not retryable or attempt >= retries:
                raise last_error from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = ProviderError(f"{method} {url} -> network error: {exc}", retryable=True)
            if attempt >= retries:
                raise last_error from exc
        time.sleep(_retry_delays(attempt))

    raise last_error or ProviderError(f"{method} {url} failed")


ERROR_KEYS = ("error", "message", "msg", "status_msg", "base_resp")


def _error_message(detail) -> str:
    if isinstance(detail, dict):
        for key in ERROR_KEYS:
            value = detail.get(key)
            if isinstance(value, dict):
                nested = _error_message(value)
                if nested:
                    return nested
            elif value:
                return str(value)
        return ""
    return str(detail)


def download(url: str, dest: Path, timeout: int = 600, min_bytes: int = 1024) -> int:
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp, open(dest, "wb") as fh:
            total = 0
            while True:
                chunk = resp.read(1 << 16)
                if not chunk:
                    break
                fh.write(chunk)
                total += len(chunk)
    except urllib.error.HTTPError as exc:
        raise ProviderError(f"download {url} -> HTTP {exc.code}", retryable=exc.code >= 500, status=exc.code) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ProviderError(f"download {url} -> network error: {exc}", retryable=True) from exc
    if total < min_bytes:
        dest.unlink(missing_ok=True)
        raise ProviderError(f"download {url} -> file too small ({total} bytes)", retryable=True)
    return total


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
