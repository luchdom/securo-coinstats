import io
import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import OpenerDirector

import coinstats


class Response(io.BytesIO):
    def getcode(self):
        return 200


def row(coin_id, count, price):
    return {"coin": {"identifier": coin_id}, "count": count, "price": {"USD": price}}


def page(*rows):
    return Response(json.dumps({"result": rows}).encode())


class CoinStatsSyncTest(unittest.TestCase):
    def setUp(self):
        self.opener = Mock(spec=OpenerDirector)
        opener_patch = patch.object(coinstats, "build_opener", return_value=self.opener)
        opener_patch.start()
        self.addCleanup(opener_patch.stop)
        self.context = SimpleNamespace(
            secrets={"api_key": " fixture-key ", "share_token": "fixture-share"},
            config={},
        )

    def sync(self):
        return coinstats.plugin.sync({}, self.context)

    @patch.object(coinstats, "PAGE_SIZE", 2)
    def test_combines_all_pages_into_one_holding(self):
        self.opener.open.side_effect = [
            page(row("bitcoin", 0.1, 1000), row("unpriced", 10, None)),
            page(row("ethereum", 2, 575.2)),
        ]
        self.assertEqual(
            self.sync(),
            {
                "state": {},
                "data": {
                    "contract": 1,
                    "holdings": [
                        {
                            "external_id": "portfolio-total",
                            "name": "CoinStats Portfolio",
                            "type": "crypto",
                            "currency": "USD",
                            "current_value": "1250.400000",
                        }
                    ],
                },
            },
        )
        self.assertEqual(self.opener.open.call_count, 2)
        for index, call in enumerate(self.opener.open.call_args_list, start=1):
            (request,) = call.args
            parts = urlsplit(request.full_url)
            self.assertEqual(
                (parts.scheme, parts.netloc, parts.path),
                ("https", "openapiv1.coinstats.app", "/portfolio/coins"),
            )
            self.assertEqual(
                parse_qs(parts.query), {"page": [str(index)], "limit": ["2"]}
            )
            self.assertEqual(request.get_method(), "GET")
            self.assertEqual(request.get_header("X-api-key"), "fixture-key")
            self.assertEqual(request.get_header("Sharetoken"), "fixture-share")

    def test_rounds_directly_to_securo_precision(self):
        self.opener.open.return_value = Response(
            b'{"result":[{"coin":{"identifier":"coin"},"count":2e-7,"price":{"USD":2.5}}]}'
        )
        self.assertEqual(
            self.sync()["data"]["holdings"][0]["current_value"], "0.000001"
        )

    def test_private_portfolio_uses_owned_id_with_existing_api_key(self):
        self.context.secrets["portfolio_id"] = " private/id "
        self.opener.open.return_value = page(row("bitcoin", 2, 10))
        (holding,) = self.sync()["data"]["holdings"]
        self.assertEqual(holding["current_value"], "20.000000")
        (request,) = self.opener.open.call_args.args
        parts = urlsplit(request.full_url)
        self.assertEqual(
            (parts.scheme, parts.netloc, parts.path),
            ("https", "api.coinstats.app", "/v1/portfolio/coins"),
        )
        self.assertEqual(
            parse_qs(parts.query),
            {
                "page": ["1"],
                "limit": ["100"],
                "portfolioId": ["private/id"],
            },
        )
        self.assertEqual(request.get_header("X-api-key"), "fixture-key")
        self.assertFalse(request.has_header("Sharetoken"))

    def test_private_portfolio_works_with_api_key_and_id_only(self):
        self.context.secrets = {"api_key": "fixture-key", "portfolio_id": "private-id"}
        self.opener.open.return_value = page(row("bitcoin", 2, 10))
        self.assertEqual(
            self.sync()["data"]["holdings"][0]["current_value"], "20.000000"
        )

    def test_display_name_identifies_the_holding_and_its_wallet(self):
        self.context.config["portfolio_name"] = " Binance "
        self.opener.open.return_value = page(row("bitcoin", 2, 10))
        (holding,) = self.sync()["data"]["holdings"]
        self.assertEqual(
            (holding["name"], holding["account_name"]), ("Binance", "Binance")
        )

    def test_invalid_display_name_fails_before_sending_a_request(self):
        self.context.config["portfolio_name"] = "Broker\x00name"
        with self.assertRaisesRegex(coinstats.SyncError, "printable"):
            self.sync()
        self.opener.open.assert_not_called()

    def test_missing_scope_prevents_an_unscoped_request(self):
        self.context.secrets = {"api_key": "fixture-key"}
        with self.assertRaisesRegex(coinstats.NeedsAuth, "portfolio ID or share token"):
            self.sync()
        self.opener.open.assert_not_called()

    def test_empty_portfolio_reports_a_zero_for_the_same_holding(self):
        for response in (page(), page(row("bitcoin", 0, None))):
            self.opener.open.return_value = response
            (holding,) = self.sync()["data"]["holdings"]
            self.assertEqual(holding["external_id"], "portfolio-total")
            self.assertEqual(holding["current_value"], "0.000000")

    def test_all_nonzero_balances_unpriced_is_a_failure(self):
        self.opener.open.return_value = page(
            row("bitcoin", 4, None), row("ethereum", 2, 0)
        )
        with self.assertRaisesRegex(coinstats.SyncError, "without usable USD quotes"):
            self.sync()

    @patch.object(coinstats, "PAGE_SIZE", 1)
    def test_repeated_coin_aborts_sync(self):
        self.opener.open.side_effect = [
            page(row("bitcoin", 1, 2)),
            page(row(" BITCOIN ", 1, 2)),
        ]
        with self.assertRaisesRegex(coinstats.SyncError, "repeated"):
            self.sync()

    @patch.object(coinstats, "PAGE_SIZE", 1)
    @patch.object(coinstats, "MAX_PAGES", 2)
    def test_page_limit_aborts_sync(self):
        self.opener.open.side_effect = [
            page(row("bitcoin", 1, 2)),
            page(row("ethereum", 2, 2)),
        ]
        with self.assertRaisesRegex(coinstats.SyncError, "complete portfolio"):
            self.sync()

    def test_aborts_on_bad_response(self):
        for body in (b"invalid JSON", b'{"result":null}', b'{"result":[NaN]}', b"\xff"):
            with self.subTest(body=body):
                self.opener.open.return_value = Response(body)
                with self.assertRaises(coinstats.SyncError):
                    self.sync()

        for bad_row in (row(123, 1, 2), row("bitcoin", "1", 2), row("bitcoin", -1, 2)):
            with self.subTest(bad_row=bad_row):
                self.opener.open.return_value = page(bad_row)
                with self.assertRaises(coinstats.SyncError):
                    self.sync()

    def test_bounds_precision_and_checks_rounded_value_range(self):
        self.opener.open.return_value = Response(
            b'{"result":[{"coin":{"identifier":"coin"},"count":1e1000000,"price":{"USD":1}}]}'
        )
        with self.assertRaisesRegex(coinstats.SyncError, "precision"):
            self.sync()
        self.opener.open.return_value = Response(
            b'{"result":[{"coin":{"identifier":"coin"},"count":1,"price":{"USD":999999999.9999995}}]}'
        )
        with self.assertRaisesRegex(coinstats.SyncError, "value range"):
            self.sync()

    @patch.object(coinstats, "MAX_RESPONSE_BYTES", 10)
    def test_rejects_oversized_page(self):
        self.opener.open.return_value = page(row("bitcoin", 1, 2))
        with self.assertRaisesRegex(coinstats.SyncError, "response size limit"):
            self.sync()

    def test_http_errors_report_safe_messages(self):
        for status, expected in (
            (401, coinstats.NeedsAuth),
            (403, coinstats.NeedsAuth),
            (404, coinstats.NeedsAuth),
            (429, coinstats.RateLimited),
            (302, coinstats.SyncError),
            (503, coinstats.SyncError),
        ):
            with self.subTest(status=status):
                self.opener.open.side_effect = HTTPError(
                    coinstats.PORTFOLIO_URL,
                    status,
                    "fixture-share",
                    {},
                    io.BytesIO(b"fixture-key"),
                )
                with self.assertRaises(expected) as error:
                    self.sync()
                self.assertNotIn("fixture-share", str(error.exception))
                self.assertNotIn("fixture-key", str(error.exception))

    def test_connection_failure_is_reported_without_details(self):
        self.opener.open.side_effect = TimeoutError("fixture-key")
        with self.assertRaisesRegex(
            coinstats.SyncError, r"^Could not read the CoinStats portfolio\.$"
        ):
            self.sync()

    def test_missing_or_invalid_credentials_never_reach_coinstats(self):
        for token in (" ", "invalid\nheader"):
            with self.subTest(token=token):
                self.context.secrets["share_token"] = token
                with self.assertRaises(coinstats.NeedsAuth):
                    self.sync()
        self.opener.open.assert_not_called()
