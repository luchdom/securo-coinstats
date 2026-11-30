"""Sync one CoinStats portfolio through Securo's holdings contract."""

from __future__ import annotations

import json
import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, OpenerDirector, Request, build_opener

PORTFOLIO_URL = "https://openapiv1.coinstats.app/portfolio/coins"
OWNED_PORTFOLIO_URL = "https://api.coinstats.app/v1/portfolio/coins"
PAGE_SIZE = 100
MAX_PAGES = 20
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
REQUEST_TIMEOUT = 10
VALUE_QUANTUM = Decimal("0.000001")
VALUE_LIMIT = Decimal(1000000000)
IDENTIFIER = re.compile(r"[a-z0-9][a-z0-9._:-]{0,159}\Z")


class NeedsAuth(Exception):
    """Securo asks the user for new credentials."""


class RateLimited(Exception):
    """Securo retries on its regular schedule."""


class SyncError(Exception):
    """The provider did not return a portfolio total Securo can save."""


class _JsonNumber(str):
    """Preserve the original JSON number for exact Decimal parsing."""


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _secret(context, key: str, label: str) -> str:
    value = context.secrets.get(key)
    if isinstance(value, str):
        value = value.strip()
        if value and value.isascii() and value.isprintable():
            return value
    raise NeedsAuth(f"Enter a valid CoinStats {label}.")


def _reject_constant(_value: str) -> None:
    raise ValueError("Invalid JSON number")


def _page(
    opener: OpenerDirector,
    page: int,
    url: str,
    selection: dict[str, str],
    headers: dict[str, str],
) -> list:
    query = urlencode({**selection, "page": page, "limit": PAGE_SIZE})
    request = Request(f"{url}?{query}", method="GET")
    for name, value in headers.items():
        request.add_unredirected_header(name, value)
    try:
        with opener.open(request, timeout=REQUEST_TIMEOUT) as response:
            if response.getcode() != 200:
                raise SyncError("CoinStats returned an unexpected HTTP response.")
            body = response.read(MAX_RESPONSE_BYTES + 1)
    except HTTPError as error:
        status = error.code
        error.close()
        if status in (401, 403, 404):
            raise NeedsAuth(
                f"CoinStats denied access (HTTP {status}). Check the API key and portfolio selection."
            ) from None
        if status == 429:
            raise RateLimited("CoinStats reached its API rate limit.") from None
        raise SyncError(f"CoinStats returned HTTP {status}.") from None
    except (OSError, HTTPException):
        raise SyncError("Could not read the CoinStats portfolio.") from None

    if len(body) > MAX_RESPONSE_BYTES:
        raise SyncError("A CoinStats portfolio page exceeded the response size limit.")
    try:
        payload = json.loads(
            body.decode("utf-8"),
            parse_int=_JsonNumber,
            parse_float=_JsonNumber,
            parse_constant=_reject_constant,
        )
    except (ValueError, RecursionError):
        raise SyncError("CoinStats returned invalid JSON.") from None
    rows = payload.get("result") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or len(rows) > PAGE_SIZE:
        raise SyncError("CoinStats returned an invalid portfolio page.")
    return rows


def _number(value: object) -> Decimal:
    if not isinstance(value, _JsonNumber) or len(value) > 96:
        raise SyncError("CoinStats returned an invalid quantity or USD quote.")
    try:
        number = Decimal(value)
    except InvalidOperation:
        raise SyncError(
            "CoinStats returned an invalid quantity or USD quote."
        ) from None
    parts = number.as_tuple()
    if number.is_signed() or not isinstance(parts.exponent, int):
        raise SyncError("CoinStats returned an invalid quantity or USD quote.")
    if number.is_zero():
        return Decimal(0)

    # Keep the My Investments limits of 60 digits and 30 fractional places.
    # Check the exponent before doing arithmetic on the number.
    scale = max(0, -parts.exponent)
    for digit in reversed(parts.digits):
        if digit or scale == 0:
            break
        scale -= 1
    whole_digits = max(0, number.adjusted() + 1)
    if scale > 30 or whole_digits + scale > 60:
        raise SyncError(
            "A CoinStats quantity or USD quote exceeded the supported precision."
        )
    return number


def _portfolio_total(
    url: str, selection: dict[str, str], headers: dict[str, str]
) -> Decimal:
    opener = build_opener(_NoRedirects())
    total = Decimal(0)
    unpriced_balance = False
    seen: set[str] = set()
    for page in range(1, MAX_PAGES + 1):
        rows = _page(opener, page, url, selection, headers)
        for row in rows:
            coin = row.get("coin") if isinstance(row, dict) else None
            raw_id = coin.get("identifier") if isinstance(coin, dict) else None
            identifier = raw_id.strip().lower() if type(raw_id) is str else ""
            if not IDENTIFIER.fullmatch(identifier):
                raise SyncError(
                    "CoinStats returned a portfolio entry without a valid coin ID."
                )
            if identifier in seen:
                raise SyncError(
                    "CoinStats repeated a portfolio entry across the retrieved pages."
                )
            seen.add(identifier)

            quantity = _number(row.get("count"))
            if quantity == 0:
                continue
            prices = row.get("price")
            usd = prices.get("USD") if isinstance(prices, dict) else None
            price = _number(usd) if usd is not None else Decimal(0)
            if price == 0:
                unpriced_balance = True
            total += quantity * price

        if len(rows) < PAGE_SIZE:
            if unpriced_balance and total == 0:
                raise SyncError(
                    "CoinStats returned balances without usable USD quotes."
                )
            return total
    raise SyncError(
        "CoinStats did not return a complete portfolio within the page limit."
    )


class CoinStatsPlugin:
    def sync(self, _params, context) -> dict:
        headers = {"X-API-KEY": _secret(context, "api_key", "API key")}
        portfolio_name = context.config.get("portfolio_name", "").strip()
        if portfolio_name and (
            len(portfolio_name) > 95 or not portfolio_name.isprintable()
        ):
            raise SyncError(
                "Enter a printable CoinStats portfolio name up to 95 characters."
            )
        # Securo preserves saved secret fields on reconnect. A saved ID selects private access.
        if context.secrets.get("portfolio_id") is not None:
            url = OWNED_PORTFOLIO_URL
            selection = {
                "portfolioId": _secret(context, "portfolio_id", "portfolio ID")
            }
        else:
            url = PORTFOLIO_URL
            selection = {}
            headers["sharetoken"] = _secret(
                context, "share_token", "portfolio ID or share token"
            )
        with localcontext() as arithmetic:
            arithmetic.prec = 100
            total = _portfolio_total(url, selection, headers)
            if total >= VALUE_LIMIT - VALUE_QUANTUM / 2:
                raise SyncError(
                    "The CoinStats portfolio total exceeds Securo's supported value range."
                )
            value = total.quantize(VALUE_QUANTUM, rounding=ROUND_HALF_UP)
        holding = {
            "external_id": "portfolio-total",
            "name": portfolio_name or "CoinStats Portfolio",
            "type": "crypto",
            "currency": "USD",
            "current_value": format(value, "f"),
        }
        if portfolio_name:
            holding["account_name"] = portfolio_name
        return {"state": {}, "data": {"contract": 1, "holdings": [holding]}}


plugin = CoinStatsPlugin()
