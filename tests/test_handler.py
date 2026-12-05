"""Unit tests and live shop smoke tests for `src/handler.py`."""

from __future__ import annotations

import gzip
import io
import json
import os
import sys
import unittest
import urllib.error
from datetime import datetime
from email.message import Message
from pathlib import Path
from unittest import mock

# Import `handler` directly from `src/` just like AWS Lambda's Python runtime does.
SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import handler  # noqa: E402


SAMPLE_PRODUCT_JS = {
    "id": 7068284059831,
    "title": "Unisex Softshelljacke Arctic White",
    "price": 6900,
    "variants": [
        {
            "id": 40966407946423,
            "title": "S",
            "option1": "S",
            "available": True,
            "price": 6900,
        },
        {
            "id": 40966407979191,
            "title": "M",
            "option1": "M",
            "available": False,
            "price": 6900,
        },
        {
            "id": 40966408110263,
            "title": "3XL",
            "option1": "3XL",
            "available": True,
            "price": 6900,
        },
    ],
}


def build_sample_html(
    *,
    selected_variant_id: str = "40966407979191",
    selected_available: str = "false",
    selected_title: str = "M",
    sold_out_badge: bool = True,
    button_present: bool = True,
    button_disabled: bool = True,
    button_sold_out_class: bool = True,
    button_text: str = "Ausverkauft",
    include_disabled_hidden_id_input: bool = True,
) -> str:
    badge_markup = (
        '<span class="badge out-of-stock">\n  Ausverkauft\n</span>'
        if sold_out_badge
        else ""
    )
    hidden_input = (
        f'<input type="hidden" name="id" value="{selected_variant_id}" disabled>'
        if include_disabled_hidden_id_input
        else ""
    )
    button_classes = "single-add-to-cart-button button accent" + (
        " sold-out" if button_sold_out_class else ""
    )
    disabled_attr = " disabled" if button_disabled else ""
    button_markup = (
        f"""
        <button type="submit" name="add" id="AddToCart" class="{button_classes}"{disabled_attr}>
          <span class="single-add-to-cart-button--text">{button_text}</span>
          <span class="loading-overlay">
            <svg class="spinner" viewBox="0 0 66 66">
              <use class="spinner-path" href="#icon-thb-loading"></use>
            </svg>
          </span>
        </button>
        """
        if button_present
        else '<button type="submit" id="BuyButtonRenamed">Jetzt kaufen</button>'
    )

    return f"""<!doctype html>
    <html lang="de">
      <body>
        <div class="product-price-container">
          <div id="price-template--main-product">
            <span class="price">
              <ins><span class="amount">69,00 €</span></ins>
              <span class="badges">{badge_markup}</span>
            </span>
          </div>
        </div>

        <variant-selects>
          <span
            id="SelectedVariant-template--main-product"
            data-variant-id="{selected_variant_id}"
            data-available="{selected_available}"
            data-variant-title="{selected_title}"
            data-variant-price="6900"
            hidden
          ></span>
        </variant-selects>

        <form method="post" action="/cart/add">
          {hidden_input}
          {button_markup}
        </form>
      </body>
    </html>
    """


class FakeHttpResponse:
    """Minimal context-manager response compatible with `urllib.request.urlopen`."""

    def __init__(
        self,
        body: bytes,
        content_encoding: str | None = None,
        content_type: str = "text/html; charset=utf-8",
    ) -> None:
        self._body = body
        self.headers = Message()
        self.headers["Content-Type"] = content_type
        if content_encoding:
            self.headers["Content-Encoding"] = content_encoding

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> FakeHttpResponse:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> bool:
        return False


class ShopifyParserUnitTests(unittest.TestCase):
    """Unit tests for JSON `.js` parsing, SSR HTML parsing, and combined decision logic."""

    def test_parse_js_sold_out_variant_m(self) -> None:
        result = handler.parse_shopify_product_js(
            json.dumps(SAMPLE_PRODUCT_JS),
            target_variant_id="40966407979191",
            target_size="M",
        )
        self.assertFalse(result.js_available)
        self.assertEqual(result.effective_variant_id, "40966407979191")
        self.assertEqual(result.variant_title, "M")
        self.assertAlmostEqual(result.price_eur, 69.0)
        self.assertFalse(result.matched_by_fallback_size)

    def test_parse_js_available_variant_3xl(self) -> None:
        result = handler.parse_shopify_product_js(
            json.dumps(SAMPLE_PRODUCT_JS),
            target_variant_id="40966408110263",
            target_size="3XL",
        )
        self.assertTrue(result.js_available)
        self.assertEqual(result.effective_variant_id, "40966408110263")
        self.assertEqual(result.variant_title, "3XL")
        self.assertFalse(result.matched_by_fallback_size)

    def test_parse_js_falls_back_to_target_size_when_variant_id_recreated(self) -> None:
        recreated_payload = json.loads(json.dumps(SAMPLE_PRODUCT_JS))
        recreated_payload["variants"][1]["id"] = 99999999123456
        recreated_payload["variants"][1]["available"] = True

        result = handler.parse_shopify_product_js(
            json.dumps(recreated_payload),
            target_variant_id="40966407979191",
            target_size="m",
        )
        self.assertTrue(result.matched_by_fallback_size)
        self.assertEqual(result.requested_variant_id, "40966407979191")
        self.assertEqual(result.effective_variant_id, "99999999123456")
        self.assertEqual(result.variant_title, "M")
        self.assertTrue(result.js_available)

    def test_parse_js_raises_lookup_error_when_variant_and_size_missing(self) -> None:
        with self.assertRaises(LookupError):
            handler.parse_shopify_product_js(
                json.dumps(SAMPLE_PRODUCT_JS),
                target_variant_id="000000",
                target_size="XXS",
            )

    def test_parse_html_sold_out_m(self) -> None:
        html = build_sample_html(
            selected_variant_id="40966407979191",
            selected_available="false",
            selected_title="M",
            sold_out_badge=True,
            button_disabled=True,
            button_sold_out_class=True,
            button_text="Ausverkauft",
        )
        result = handler.parse_shopify_product_html(
            html, expected_variant_id="40966407979191"
        )
        self.assertFalse(result.html_available)
        self.assertTrue(result.selected_variant_matches)
        self.assertFalse(result.selected_variant_available)
        self.assertTrue(result.has_sold_out_badge)
        self.assertEqual(result.badge_texts, ["Ausverkauft"])
        self.assertTrue(result.add_to_cart_button_found)
        self.assertTrue(result.button_disabled)
        self.assertTrue(result.button_has_sold_out_class)
        self.assertEqual(result.button_text, "Ausverkauft")

    def test_parse_html_available_3xl_ignores_disabled_hidden_input(self) -> None:
        html = build_sample_html(
            selected_variant_id="40966408110263",
            selected_available="true",
            selected_title="3XL",
            sold_out_badge=False,
            button_disabled=False,
            button_sold_out_class=False,
            button_text="In den Warenkorb legen",
            include_disabled_hidden_id_input=True,
        )
        result = handler.parse_shopify_product_html(
            html, expected_variant_id="40966408110263"
        )
        self.assertTrue(result.html_available)
        self.assertTrue(result.selected_variant_matches)
        self.assertTrue(result.selected_variant_available)
        self.assertFalse(result.has_sold_out_badge)
        self.assertTrue(result.add_to_cart_button_found)
        self.assertFalse(result.button_disabled)
        self.assertFalse(result.button_has_sold_out_class)
        self.assertEqual(result.button_text, "In den Warenkorb legen")

    def test_shopify_invalid_variant_fallback_to_size_s_is_rejected(self) -> None:
        # Simulates Shopify rendering available size S (40966407946423) when
        # queried with an invalid/stale variant ID (99999999999999).
        fallback_s_html = build_sample_html(
            selected_variant_id="40966407946423",
            selected_available="true",
            selected_title="S",
            sold_out_badge=False,
            button_disabled=False,
            button_sold_out_class=False,
            button_text="In den Warenkorb legen",
        )
        html_result = handler.parse_shopify_product_html(
            fallback_s_html, expected_variant_id="99999999999999"
        )
        self.assertTrue(html_result.selected_variant_found)
        self.assertFalse(html_result.selected_variant_matches)
        self.assertFalse(html_result.html_available)

        js_result = handler.JsCheckResult(
            product_title="Unisex Softshelljacke Arctic White",
            requested_variant_id="99999999999999",
            effective_variant_id="99999999999999",
            variant_title="M",
            price_cents=6900,
            price_eur=69.0,
            js_available=True,
            matched_by_fallback_size=False,
        )
        decision = handler.evaluate_availability(js_result, html_result)
        self.assertFalse(decision.is_available)
        self.assertEqual(decision.reason, "html_selected_variant_mismatch")
        self.assertTrue(decision.signals_contradict)

    def test_theme_update_renamed_button_falls_back_safely_when_js_available(self) -> None:
        renamed_button_html = build_sample_html(
            selected_variant_id="40966407979191",
            selected_available="true",
            selected_title="M",
            sold_out_badge=False,
            button_present=False,
        )
        html_result = handler.parse_shopify_product_html(
            renamed_button_html, expected_variant_id="40966407979191"
        )
        self.assertFalse(html_result.add_to_cart_button_found)
        self.assertFalse(html_result.html_available)

        js_result = handler.JsCheckResult(
            product_title="Unisex Softshelljacke Arctic White",
            requested_variant_id="40966407979191",
            effective_variant_id="40966407979191",
            variant_title="M",
            price_cents=6900,
            price_eur=69.0,
            js_available=True,
            matched_by_fallback_size=False,
        )
        with self.assertLogs(handler.logger, level="WARNING") as captured_logs:
            decision = handler.evaluate_availability(js_result, html_result)

        self.assertTrue(decision.is_available)
        self.assertEqual(decision.reason, "js_available_with_theme_fallback")
        self.assertIsNotNone(decision.warning_note)
        self.assertTrue(
            any("availability_signal_mismatch" in line for line in captured_logs.output)
        )

    def test_contradiction_with_sold_out_badge_blocks_availability(self) -> None:
        contradictory_html = build_sample_html(
            selected_variant_id="40966407979191",
            selected_available="true",
            selected_title="M",
            sold_out_badge=True,
            button_disabled=False,
            button_sold_out_class=False,
            button_text="In den Warenkorb legen",
        )
        html_result = handler.parse_shopify_product_html(
            contradictory_html, expected_variant_id="40966407979191"
        )
        js_result = handler.JsCheckResult(
            product_title="Unisex Softshelljacke Arctic White",
            requested_variant_id="40966407979191",
            effective_variant_id="40966407979191",
            variant_title="M",
            price_cents=6900,
            price_eur=69.0,
            js_available=True,
            matched_by_fallback_size=False,
        )
        decision = handler.evaluate_availability(js_result, html_result)
        self.assertFalse(decision.is_available)
        self.assertEqual(decision.reason, "html_sold_out_badge_present")
        self.assertTrue(decision.signals_contradict)


class HttpAndLambdaHandlerTests(unittest.TestCase):
    """Tests for HTTP gzip/retry logic, SNS publishing, and `lambda_handler` overrides."""

    def test_fetch_url_text_decompresses_gzip_and_retries_transient_errors(self) -> None:
        compressed = gzip.compress("Größe M verfügbar".encode("utf-8"))
        http_503 = urllib.error.HTTPError(
            url="https://example.com",
            code=503,
            msg="Service Unavailable",
            hdrs=Message(),
            fp=io.BytesIO(b""),
        )
        sleeps: list[float] = []

        with mock.patch(
            "urllib.request.urlopen",
            side_effect=[
                http_503,
                urllib.error.URLError("temporary DNS failure"),
                FakeHttpResponse(compressed, content_encoding="gzip"),
            ],
        ) as mock_urlopen:
            body = handler.fetch_url_text(
                "https://example.com/product",
                timeout_seconds=5.0,
                max_attempts=3,
                base_backoff_seconds=0.5,
                sleep_fn=sleeps.append,
            )

        self.assertEqual(body, "Größe M verfügbar")
        self.assertEqual(mock_urlopen.call_count, 3)
        self.assertEqual(sleeps, [0.5, 1.0])

    def test_fetch_url_text_does_not_retry_http_404(self) -> None:
        http_404 = urllib.error.HTTPError(
            url="https://example.com/missing",
            code=404,
            msg="Not Found",
            hdrs=Message(),
            fp=io.BytesIO(b""),
        )
        self.addCleanup(http_404.close)
        with mock.patch("urllib.request.urlopen", side_effect=http_404) as mock_urlopen:
            with self.assertRaises(urllib.error.HTTPError):
                handler.fetch_url_text("https://example.com/missing", max_attempts=3)
        self.assertEqual(mock_urlopen.call_count, 1)

    def test_publish_sns_requires_topic_arn_when_not_dry_run(self) -> None:
        with self.assertRaises(ValueError):
            handler.publish_sns_notification("", "Betreff", "Nachricht")

    def test_sns_subject_respects_100_char_limit_and_ascii_safety(self) -> None:
        short_subject = handler.format_sns_subject(
            "Unisex Softshelljacke Arctic White", "M"
        )
        self.assertLessEqual(len(short_subject), 100)
        self.assertTrue(short_subject.isascii())
        self.assertIn("Groesse M", short_subject)

        very_long_title = (
            "Sea Shepherd Spezial Übergangs- Kapuzenjacke Für Stürmische Nordsee-Einsätze "
            "Mit Wärmefutter Und Kapuze Edition 2026"
        )
        long_subject = handler.format_sns_subject(very_long_title, "XXL")
        self.assertLessEqual(len(long_subject), 100)
        self.assertTrue(long_subject.isascii())
        self.assertIn("(Groesse XXL)", long_subject)

    def test_lambda_handler_publishes_sns_when_available_and_not_dry_run(self) -> None:
        js_payload = json.loads(json.dumps(SAMPLE_PRODUCT_JS))
        js_payload["variants"][1]["available"] = True  # Make M available!
        available_m_html = build_sample_html(
            selected_variant_id="40966407979191",
            selected_available="true",
            selected_title="M",
            sold_out_badge=False,
            button_disabled=False,
            button_sold_out_class=False,
            button_text="In den Warenkorb legen",
        )

        mock_sns_client = mock.MagicMock()
        mock_sns_client.publish.return_value = {"MessageId": "msg-12345"}
        mock_boto3 = mock.MagicMock()
        mock_boto3.client.return_value = mock_sns_client

        def fake_fetch(url: str, timeout_seconds: float = 15.0) -> str:
            if url.endswith(".js"):
                return json.dumps(js_payload)
            return available_m_html

        env = {"SNS_TOPIC_ARN": "arn:aws:sns:eu-central-1:123456789012:sea-shepherd"}
        with (
            mock.patch.object(handler, "fetch_url_text", side_effect=fake_fetch),
            mock.patch.object(handler, "boto3", mock_boto3),
            mock.patch.dict(os.environ, env, clear=False),
        ):
            response = handler.lambda_handler({"dry_run": False})

        self.assertTrue(response["is_available"])
        self.assertTrue(response["sns_published"])
        self.assertEqual(response["sns_message_id"], "msg-12345")
        self.assertLessEqual(len(response["email_subject"]), 100)
        self.assertIn("69,00 EUR", response["email_body"])
        self.assertIn("variant=40966407979191", response["email_body"])

        mock_boto3.client.assert_called_once_with("sns")
        publish_kwargs = mock_sns_client.publish.call_args.kwargs
        self.assertEqual(
            publish_kwargs["TopicArn"],
            "arn:aws:sns:eu-central-1:123456789012:sea-shepherd",
        )
        self.assertLessEqual(len(publish_kwargs["Subject"]), 100)
        self.assertIn("Unisex Softshelljacke Arctic White", publish_kwargs["Message"])

    def test_lambda_handler_dry_run_skips_sns_and_updates_recreated_variant_url(
        self,
    ) -> None:
        js_payload = json.loads(json.dumps(SAMPLE_PRODUCT_JS))
        js_payload["variants"][1]["id"] = 55555555555555
        js_payload["variants"][1]["available"] = True

        recreated_m_html = build_sample_html(
            selected_variant_id="55555555555555",
            selected_available="true",
            selected_title="M",
            sold_out_badge=False,
            button_disabled=False,
            button_sold_out_class=False,
            button_text="In den Warenkorb legen",
        )

        fetched_urls: list[str] = []

        def fake_fetch(url: str, timeout_seconds: float = 15.0) -> str:
            fetched_urls.append(url)
            if url.endswith(".js"):
                return json.dumps(js_payload)
            return recreated_m_html

        mock_boto3 = mock.MagicMock()
        env_without_sns = {
            k: v for k, v in os.environ.items() if k != "SNS_TOPIC_ARN"
        }
        with (
            mock.patch.object(handler, "fetch_url_text", side_effect=fake_fetch),
            mock.patch.object(handler, "boto3", mock_boto3),
            mock.patch.dict(os.environ, env_without_sns, clear=True),
        ):
            response = handler.lambda_handler({"dry_run": True})

        self.assertTrue(response["is_available"])
        self.assertTrue(response["matched_by_fallback_size"])
        self.assertEqual(response["effective_variant_id"], "55555555555555")
        self.assertIn("variant=55555555555555", fetched_urls[1])
        self.assertIn("variant=55555555555555", response["product_url"])
        self.assertIn("variant=55555555555555", response["email_body"])
        self.assertFalse(response["sns_published"])
        mock_boto3.client.assert_not_called()

    def test_build_notification_email_uses_berlin_timezone(self) -> None:
        js_result = handler.JsCheckResult(
            product_title="Unisex Softshelljacke Arctic White",
            requested_variant_id="40966407979191",
            effective_variant_id="40966407979191",
            variant_title="M",
            price_cents=6900,
            price_eur=69.0,
            js_available=True,
            matched_by_fallback_size=False,
        )
        fixed_dt = datetime(2026, 12, 5, 10, 30, 0, tzinfo=handler.BERLIN_TZ)
        subject, body = handler.build_notification_email(
            js_result=js_result,
            product_url=handler.DEFAULT_PRODUCT_URL,
            now=fixed_dt,
        )
        self.assertLessEqual(len(subject), 100)
        self.assertIn("05.12.2026 10:30:00 CET", body)


@unittest.skipIf(
    os.environ.get("SKIP_LIVE_SHOP_TESTS") == "1",
    "Skipped live shop smoke tests because SKIP_LIVE_SHOP_TESTS=1",
)
class LiveSeaShepherdShopSmokeTests(unittest.TestCase):
    """Live smoke tests verifying real Shopify `.js` and SSR HTML responses."""

    def test_live_size_m_currently_sold_out(self) -> None:
        result = handler.lambda_handler(
            {
                "variant_id": "40966407979191",
                "target_size": "M",
                "dry_run": True,
            }
        )
        self.assertEqual(result["effective_variant_id"], "40966407979191")
        self.assertEqual(result["variant_title"], "M")
        self.assertFalse(result["js_available"])
        self.assertFalse(result["html_available"])
        self.assertFalse(result["is_available"])
        self.assertFalse(result["sns_published"])
        self.assertIsNotNone(result["email_subject"])
        self.assertLessEqual(len(result["email_subject"]), 100)

    def test_live_size_3xl_currently_available(self) -> None:
        result = handler.lambda_handler(
            {
                "variant_id": "40966408110263",
                "target_size": "3XL",
                "dry_run": True,
            }
        )
        self.assertEqual(result["effective_variant_id"], "40966408110263")
        self.assertEqual(result["variant_title"], "3XL")
        self.assertTrue(result["js_available"])
        self.assertTrue(result["html_available"])
        self.assertTrue(result["is_available"])
        self.assertEqual(result["decision_reason"], "confirmed_js_and_html")
        self.assertFalse(result["sns_published"])
        self.assertIsNotNone(result["email_subject"])
        self.assertLessEqual(len(result["email_subject"]), 100)
        self.assertIn("variant=40966408110263", result["email_body"])


if __name__ == "__main__":
    unittest.main()
