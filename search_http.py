import json
from typing import Any

import httpx
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

from config import WEB_SEARCH_TIMEOUT_SEC

RETRYABLE_HTTP_STATUS_CODES = {408, 429, 500, 502, 503, 504}


class SearchHTTPError(Exception):
    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


def is_retryable_http_exception(exc: BaseException) -> bool:
    if isinstance(exc, SearchHTTPError):
        return exc.retryable
    return False


def raise_for_retryable_status(response: httpx.Response) -> None:
    status_code = response.status_code
    if status_code in RETRYABLE_HTTP_STATUS_CODES:
        raise SearchHTTPError(
            f"Retryable HTTP status {status_code} for {response.request.url}",
            retryable=True,
        )
    if status_code >= 400:
        raise SearchHTTPError(
            f"HTTP status {status_code} for {response.request.url}",
            retryable=False,
        )


@retry(
    retry=retry_if_exception(is_retryable_http_exception),
    stop=stop_after_attempt(2),
    wait=wait_exponential(multiplier=0.25, max=1.0),
    reraise=True,
)
def http_get_json(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> Any:
    try:
        with httpx.Client(timeout=WEB_SEARCH_TIMEOUT_SEC, follow_redirects=True) as client:
            response = client.get(url, params=params, headers=headers)
            raise_for_retryable_status(response)
            return response.json()
    except (httpx.TimeoutException, httpx.NetworkError) as exc:
        raise SearchHTTPError(f"Network error while GET {url}: {exc}", retryable=True) from exc
    except json.JSONDecodeError as exc:
        raise SearchHTTPError(f"Invalid JSON while GET {url}: {exc}", retryable=False) from exc


@retry(
    retry=retry_if_exception(is_retryable_http_exception),
    stop=stop_after_attempt(2),
    wait=wait_exponential(multiplier=0.25, max=1.0),
    reraise=True,
)
def http_post_json(
    url: str,
    *,
    json_body: dict[str, Any],
    headers: dict[str, str] | None = None,
) -> Any:
    try:
        with httpx.Client(timeout=WEB_SEARCH_TIMEOUT_SEC, follow_redirects=True) as client:
            response = client.post(url, json=json_body, headers=headers)
            raise_for_retryable_status(response)
            return response.json()
    except (httpx.TimeoutException, httpx.NetworkError) as exc:
        raise SearchHTTPError(f"Network error while POST {url}: {exc}", retryable=True) from exc
    except json.JSONDecodeError as exc:
        raise SearchHTTPError(f"Invalid JSON while POST {url}: {exc}", retryable=False) from exc


@retry(
    retry=retry_if_exception(is_retryable_http_exception),
    stop=stop_after_attempt(2),
    wait=wait_exponential(multiplier=0.25, max=1.0),
    reraise=True,
)
def http_get_text(
    url: str,
    *,
    headers: dict[str, str] | None = None,
) -> str:
    try:
        with httpx.Client(timeout=WEB_SEARCH_TIMEOUT_SEC, follow_redirects=True) as client:
            response = client.get(url, headers=headers)
            raise_for_retryable_status(response)
            return response.text
    except (httpx.TimeoutException, httpx.NetworkError) as exc:
        raise SearchHTTPError(f"Network error while GET {url}: {exc}", retryable=True) from exc
