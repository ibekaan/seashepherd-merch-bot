"""AWS Lambda handler for monitoring Sea Shepherd merch availability.

Checks both the Shopify product `.js` JSON endpoint and the server-side rendered
product HTML page to reliably detect when a target size/variant is back in stock,
then publishes an email notification via Amazon SNS.
"""

from __future__ import annotations

import gzip
import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from datetime import datetime
from html.parser import HTMLParser
from typing import Any, Callable
from zoneinfo import ZoneInfo

try:
    import boto3  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - allows running tests locally without boto3
    boto3 = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)
if not logger.handlers and not logging.getLogger().handlers:
    logging.basicConfig(level=logging.INFO)
logger.setLevel(logging.INFO)

DEFAULT_PRODUCT_URL = (
    "https://shop.sea-shepherd.de/products/"
    "unisex-softshelljacke-arctic-white?variant=40966407979191"
)
DEFAULT_PRODUCT_JS_URL = (
    "https://shop.sea-shepherd.de/products/unisex-softshelljacke-arctic-white.js"
)
DEFAULT_TARGET_VARIANT_ID = "40966407979191"
DEFAULT_TARGET_SIZE = "M"
DEFAULT_REQUEST_TIMEOUT_SECONDS = 15.0

MAX_SNS_SUBJECT_LENGTH = 100
BERLIN_TZ = ZoneInfo("Europe/Berlin")

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 "
        "SeaShepherdMerchBot/1.0"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8"
    ),
    "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
    "Accept-Encoding": "gzip",
}

VOID_HTML_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
        "use",
        "path",
    }
)

RETRYABLE_HTTP_STATUSES = frozenset({429, 500, 502, 503, 504})


def log_structured(level: int, event_name: str, **fields: Any) -> None:
    """Emit a single-line JSON log entry suitable for CloudWatch Logs Insights."""
    payload: dict[str, Any] = {
        "timestamp": datetime.now(BERLIN_TZ).isoformat(),
        "level": logging.getLevelName(level),
        "event": event_name,
        **fields,
    }
    logger.log(level, json.dumps(payload, ensure_ascii=False, sort_keys=True))


@dataclass(frozen=True)
class JsCheckResult:
    """Parsed availability and metadata from Shopify's `.js` product endpoint."""

    product_title: str
    requested_variant_id: str
    effective_variant_id: str
    variant_title: str
    price_cents: int
    price_eur: float
    js_available: bool
    matched_by_fallback_size: bool


@dataclass(frozen=True)
class HtmlCheckResult:
    """Parsed availability signals from Shopify's SSR product HTML page."""

    expected_variant_id: str
    selected_variant_found: bool
    selected_variant_id: str | None
    selected_variant_title: str | None
    selected_variant_matches: bool
    selected_variant_available: bool
    price_container_found: bool
    has_sold_out_badge: bool
    badge_texts: list[str]
    add_to_cart_button_found: bool
    button_disabled: bool
    button_has_sold_out_class: bool
    button_text: str
    html_available: bool


@dataclass(frozen=True)
class CombinedDecision:
    """Combined decision across `.js` JSON and SSR HTML checks."""

    is_available: bool
    reason: str
    signals_contradict: bool
    warning_note: str | None


def update_url_variant(url: str, variant_id: str) -> str:
    """Return `url` with its `variant` query parameter set to `variant_id`."""
    parsed = urllib.parse.urlsplit(url)
    query_pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    updated_pairs: list[tuple[str, str]] = []
    replaced = False
    for key, value in query_pairs:
        if key == "variant":
            if not replaced:
                updated_pairs.append(("variant", str(variant_id)))
                replaced = True
        else:
            updated_pairs.append((key, value))
    if not replaced:
        updated_pairs.append(("variant", str(variant_id)))
    new_query = urllib.parse.urlencode(updated_pairs)
    return urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, new_query, parsed.fragment)
    )


def fetch_url_text(
    url: str,
    timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS,
    max_attempts: int = 3,
    base_backoff_seconds: float = 1.0,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> str:
    """Fetch a URL as UTF-8 text with gzip support and exponential retry backoff."""
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")

    last_error: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        request = urllib.request.Request(url, headers=DEFAULT_HEADERS, method="GET")
        try:
            with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
                raw_bytes: bytes = response.read()
                content_encoding = (
                    response.headers.get("Content-Encoding", "") or ""
                ).lower()
                if "gzip" in content_encoding or raw_bytes.startswith(b"\x1f\x8b"):
                    raw_bytes = gzip.decompress(raw_bytes)

                charset = response.headers.get_content_charset() or "utf-8"
                return raw_bytes.decode(charset, errors="replace")
        except urllib.error.HTTPError as exc:
            last_error = exc
            status_code = exc.code
            if status_code not in RETRYABLE_HTTP_STATUSES or attempt >= max_attempts:
                log_structured(
                    logging.ERROR,
                    "http_fetch_failed",
                    url=url,
                    status_code=status_code,
                    attempt=attempt,
                    max_attempts=max_attempts,
                )
                raise
            exc.close()
            delay = base_backoff_seconds * (2 ** (attempt - 1))
            log_structured(
                logging.WARNING,
                "http_fetch_retry",
                url=url,
                status_code=status_code,
                attempt=attempt,
                max_attempts=max_attempts,
                backoff_seconds=delay,
            )
            sleep_fn(delay)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = exc
            if attempt >= max_attempts:
                log_structured(
                    logging.ERROR,
                    "network_fetch_failed",
                    url=url,
                    error=str(exc),
                    attempt=attempt,
                    max_attempts=max_attempts,
                )
                raise
            delay = base_backoff_seconds * (2 ** (attempt - 1))
            log_structured(
                logging.WARNING,
                "network_fetch_retry",
                url=url,
                error=str(exc),
                attempt=attempt,
                max_attempts=max_attempts,
                backoff_seconds=delay,
            )
            sleep_fn(delay)

    assert last_error is not None  # pragma: no cover
    raise last_error  # pragma: no cover


def parse_shopify_product_js(
    raw_json: str,
    target_variant_id: str,
    target_size: str,
) -> JsCheckResult:
    """Parse Shopify `.js` JSON and locate the target variant by ID or size fallback."""
    data = json.loads(raw_json)
    if not isinstance(data, dict):
        raise ValueError("Shopify .js payload must be a JSON object")

    variants = data.get("variants")
    if not isinstance(variants, list) or not variants:
        raise ValueError("Shopify .js payload contains no variants")

    requested_id = str(target_variant_id).strip()
    normalized_size = str(target_size).strip().casefold()

    matched_variant: dict[str, Any] | None = None
    matched_by_fallback = False

    for candidate in variants:
        if isinstance(candidate, dict) and str(candidate.get("id", "")) == requested_id:
            matched_variant = candidate
            break

    if matched_variant is None and normalized_size:
        for candidate in variants:
            if not isinstance(candidate, dict):
                continue
            option1 = str(candidate.get("option1") or "").strip().casefold()
            title = str(candidate.get("title") or "").strip().casefold()
            if option1 == normalized_size or title == normalized_size:
                matched_variant = candidate
                matched_by_fallback = True
                break

    if matched_variant is None:
        raise LookupError(
            f"Neither variant_id={requested_id!r} nor target_size={target_size!r} "
            f"found in Shopify .js variants"
        )

    effective_id = str(matched_variant["id"])
    product_title = str(data.get("title") or "Sea Shepherd Artikel").strip()
    variant_title = str(
        matched_variant.get("option1")
        or matched_variant.get("title")
        or target_size
    ).strip()

    raw_price = matched_variant.get("price", data.get("price", 0))
    price_cents = int(raw_price) if raw_price is not None else 0

    return JsCheckResult(
        product_title=product_title,
        requested_variant_id=requested_id,
        effective_variant_id=effective_id,
        variant_title=variant_title,
        price_cents=price_cents,
        price_eur=price_cents / 100.0,
        js_available=bool(matched_variant.get("available", False)),
        matched_by_fallback_size=matched_by_fallback,
    )


class ShopifyProductHtmlParser(HTMLParser):
    """Stdlib HTMLParser extracting variant guard, price badges, and AddToCart state."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._stack: list[tuple[str, frozenset[str], str | None]] = []

        self.selected_variant_found: bool = False
        self.selected_variant_id: str | None = None
        self.selected_variant_title: str | None = None
        self.selected_variant_available: bool = False

        self.price_container_found: bool = False
        self.has_sold_out_badge: bool = False
        self.badge_texts: list[str] = []
        self._current_badge_chunks: list[str] | None = None

        self.add_to_cart_button_found: bool = False
        self.button_disabled: bool = False
        self.button_has_sold_out_class: bool = False
        self._button_label_chunks: list[str] = []
        self._button_fallback_chunks: list[str] = []

    def _has_ancestor_class(self, class_name: str) -> bool:
        return any(class_name in classes for _, classes, _ in self._stack)

    def _inside_add_to_cart_button(self) -> bool:
        return any(
            tag == "button" and elem_id == "AddToCart"
            for tag, _, elem_id in self._stack
        )

    def _inside_button_text_span(self) -> bool:
        return self._inside_add_to_cart_button() and any(
            tag == "span" and "single-add-to-cart-button--text" in classes
            for tag, classes, _ in self._stack
        )

    def _inside_price_badges(self) -> bool:
        return self._has_ancestor_class(
            "product-price-container"
        ) and self._has_ancestor_class("badges")

    def handle_starttag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        tag_lower = tag.lower()
        attr_map: dict[str, str | None] = {k.lower(): v for k, v in attrs}
        elem_id = attr_map.get("id")
        classes = frozenset((attr_map.get("class") or "").split())

        # 1. SelectedVariant-<section_id> guard span
        if elem_id and elem_id.startswith("SelectedVariant"):
            self.selected_variant_found = True
            self.selected_variant_id = (
                str(attr_map["data-variant-id"]).strip()
                if attr_map.get("data-variant-id") is not None
                else None
            )
            self.selected_variant_title = (
                str(attr_map["data-variant-title"]).strip()
                if attr_map.get("data-variant-title") is not None
                else None
            )
            raw_available = (attr_map.get("data-available") or "").strip().lower()
            self.selected_variant_available = raw_available == "true"

        # 2. Price container & sold-out badge tracking
        if "product-price-container" in classes:
            self.price_container_found = True

        if self._has_ancestor_class("product-price-container") and (
            "badges" in classes or self._has_ancestor_class("badges")
        ):
            if "out-of-stock" in classes:
                self.has_sold_out_badge = True
            if "badge" in classes:
                self._current_badge_chunks = []

        # 3. <button id="AddToCart"> (explicitly restricted to <button> tags)
        if tag_lower == "button" and elem_id == "AddToCart":
            self.add_to_cart_button_found = True
            self.button_disabled = "disabled" in attr_map
            self.button_has_sold_out_class = "sold-out" in classes

        if tag_lower not in VOID_HTML_TAGS:
            self._stack.append((tag_lower, classes, elem_id))

    def handle_startendtag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        # Process attributes (e.g. if a self-closing span were ever used), without pushing to stack.
        tag_lower = tag.lower()
        self.handle_starttag(tag_lower, attrs)
        if tag_lower not in VOID_HTML_TAGS and self._stack:
            self._stack.pop()

    def handle_data(self, data: str) -> None:
        if self._inside_price_badges():
            if self._current_badge_chunks is not None:
                self._current_badge_chunks.append(data)
            elif "ausverkauft" in data.casefold():
                self.has_sold_out_badge = True

        if self._inside_button_text_span():
            self._button_label_chunks.append(data)
        elif self._inside_add_to_cart_button():
            self._button_fallback_chunks.append(data)

    def handle_endtag(self, tag: str) -> None:
        tag_lower = tag.lower()
        if tag_lower in VOID_HTML_TAGS:
            return

        # Finalize badge text if closing a `.badge` element inside `.badges`
        for idx in range(len(self._stack) - 1, -1, -1):
            open_tag, open_classes, _ = self._stack[idx]
            if open_tag == tag_lower:
                if (
                    "badge" in open_classes
                    and self._current_badge_chunks is not None
                ):
                    badge_text = " ".join(
                        "".join(self._current_badge_chunks).split()
                    )
                    if badge_text:
                        self.badge_texts.append(badge_text)
                        if "ausverkauft" in badge_text.casefold():
                            self.has_sold_out_badge = True
                    self._current_badge_chunks = None
                del self._stack[idx:]
                break

    @property
    def button_text(self) -> str:
        primary = " ".join("".join(self._button_label_chunks).split())
        if primary:
            return primary
        return " ".join("".join(self._button_fallback_chunks).split())


def parse_shopify_product_html(
    raw_html: str, expected_variant_id: str
) -> HtmlCheckResult:
    """Parse SSR HTML and compute `html_available` with strict variant & button checks."""
    parser = ShopifyProductHtmlParser()
    parser.feed(raw_html)
    parser.close()

    expected_id = str(expected_variant_id).strip()
    selected_matches = (
        parser.selected_variant_found and parser.selected_variant_id == expected_id
    )
    button_text = parser.button_text
    button_says_sold_out = "ausverkauft" in button_text.casefold()

    html_available = (
        selected_matches
        and parser.selected_variant_available
        and not parser.has_sold_out_badge
        and parser.add_to_cart_button_found
        and not parser.button_disabled
        and not parser.button_has_sold_out_class
        and not button_says_sold_out
    )

    return HtmlCheckResult(
        expected_variant_id=expected_id,
        selected_variant_found=parser.selected_variant_found,
        selected_variant_id=parser.selected_variant_id,
        selected_variant_title=parser.selected_variant_title,
        selected_variant_matches=selected_matches,
        selected_variant_available=parser.selected_variant_available,
        price_container_found=parser.price_container_found,
        has_sold_out_badge=parser.has_sold_out_badge,
        badge_texts=parser.badge_texts,
        add_to_cart_button_found=parser.add_to_cart_button_found,
        button_disabled=parser.button_disabled,
        button_has_sold_out_class=parser.button_has_sold_out_class,
        button_text=button_text,
        html_available=html_available,
    )


def evaluate_availability(
    js_result: JsCheckResult, html_result: HtmlCheckResult
) -> CombinedDecision:
    """Combine `.js` and SSR HTML results into a final availability decision."""
    signals_contradict = js_result.js_available != html_result.html_available

    if signals_contradict:
        log_structured(
            logging.WARNING,
            "availability_signal_mismatch",
            js_available=js_result.js_available,
            html_available=html_result.html_available,
            js_check=asdict(js_result),
            html_check=asdict(html_result),
        )

    notes: list[str] = []
    if js_result.matched_by_fallback_size:
        notes.append(
            f"Hinweis: Die Varianten-ID im Shop hat sich geaendert "
            f"(alt: {js_result.requested_variant_id}, neu: {js_result.effective_variant_id}) "
            f"und wurde automatisch ueber Groesse {js_result.variant_title} zugeordnet."
        )

    if not js_result.js_available:
        return CombinedDecision(
            is_available=False,
            reason="js_unavailable",
            signals_contradict=signals_contradict,
            warning_note="\n".join(notes) if notes else None,
        )

    # Guard against Shopify silently rendering fallback variant (e.g. size S) on invalid ID
    if html_result.selected_variant_found and not html_result.selected_variant_matches:
        return CombinedDecision(
            is_available=False,
            reason="html_selected_variant_mismatch",
            signals_contradict=signals_contradict,
            warning_note="\n".join(notes) if notes else None,
        )

    if (
        html_result.selected_variant_found
        and not html_result.selected_variant_available
    ):
        return CombinedDecision(
            is_available=False,
            reason="html_selected_variant_unavailable",
            signals_contradict=signals_contradict,
            warning_note="\n".join(notes) if notes else None,
        )

    if html_result.has_sold_out_badge:
        return CombinedDecision(
            is_available=False,
            reason="html_sold_out_badge_present",
            signals_contradict=signals_contradict,
            warning_note="\n".join(notes) if notes else None,
        )

    if html_result.add_to_cart_button_found and (
        html_result.button_disabled
        or html_result.button_has_sold_out_class
        or "ausverkauft" in html_result.button_text.casefold()
    ):
        return CombinedDecision(
            is_available=False,
            reason="html_add_to_cart_button_sold_out",
            signals_contradict=signals_contradict,
            warning_note="\n".join(notes) if notes else None,
        )

    if html_result.html_available:
        return CombinedDecision(
            is_available=True,
            reason="confirmed_js_and_html",
            signals_contradict=False,
            warning_note="\n".join(notes) if notes else None,
        )

    # Theme-update fallback: `.js` reports available=True, no sold-out badge or disabled button,
    # and SelectedVariant did not contradict, but e.g. `#AddToCart` was renamed in the theme.
    notes.append(
        "Technischer Hinweis: Der Shopify-.js-Endpunkt meldet 'verfuegbar' und auf der "
        "Produktseite ist kein Ausverkauft-Badge vorhanden, aber einzelne erwartete "
        "HTML-Selektoren (z. B. #AddToCart / SelectedVariant) wurden im Theme nicht wie "
        "gewohnt gefunden. Bitte direkt auf der Produktseite pruefen."
    )
    return CombinedDecision(
        is_available=True,
        reason="js_available_with_theme_fallback",
        signals_contradict=True,
        warning_note="\n".join(notes),
    )


def _to_ascii_clean(text: str) -> str:
    """Convert German umlauts to ASCII equivalents and strip control/non-ASCII chars."""
    replacements = {
        "ä": "ae",
        "ö": "oe",
        "ü": "ue",
        "Ä": "Ae",
        "Ö": "Oe",
        "Ü": "Ue",
        "ß": "ss",
        "–": "-",
        "—": "-",
    }
    for src, dst in replacements.items():
        text = text.replace(src, dst)
    cleaned_chars = [
        ch if 32 <= ord(ch) <= 126 else " "
        for ch in text
    ]
    return " ".join("".join(cleaned_chars).split())


def format_sns_subject(product_title: str, size: str) -> str:
    """Build an SNS-compliant ASCII email subject guaranteed to be <= 100 chars."""
    clean_size = _to_ascii_clean(size) or "M"
    clean_title = _to_ascii_clean(product_title) or "Sea Shepherd Jacke"

    prefix = "Sea Shepherd: "
    suffix = f" (Groesse {clean_size}) wieder verfuegbar!"
    full_subject = f"{prefix}{clean_title}{suffix}"
    if len(full_subject) <= MAX_SNS_SUBJECT_LENGTH:
        return full_subject

    available_for_title = MAX_SNS_SUBJECT_LENGTH - len(prefix) - len(suffix)
    if available_for_title >= 8:
        shortened_title = clean_title[: available_for_title - 3].rstrip() + "..."
        return f"{prefix}{shortened_title}{suffix}"

    fallback = f"Sea Shepherd Jacke (Groesse {clean_size}) ist wieder verfuegbar!"
    return fallback[:MAX_SNS_SUBJECT_LENGTH].rstrip()


def format_price_german(price_cents: int) -> str:
    """Format integer Euro cents as German price string, e.g. `69,00 EUR`."""
    euros = price_cents / 100.0
    return f"{euros:,.2f} EUR".replace(",", "X").replace(".", ",").replace("X", ".")


def build_notification_email(
    js_result: JsCheckResult,
    product_url: str,
    warning_note: str | None = None,
    now: datetime | None = None,
) -> tuple[str, str]:
    """Generate `(subject, body)` for the SNS availability notification email."""
    timestamp = (now or datetime.now(BERLIN_TZ)).astimezone(BERLIN_TZ)
    formatted_time = timestamp.strftime("%d.%m.%Y %H:%M:%S %Z")
    formatted_price = format_price_german(js_result.price_cents)

    subject = format_sns_subject(js_result.product_title, js_result.variant_title)

    lines = [
        "Gute Nachrichten!",
        "",
        f"Der ueberwachte Sea Shepherd Artikel ist in Groesse {js_result.variant_title} wieder verfuegbar:",
        "",
        f"Artikel:      {js_result.product_title}",
        f"Groesse:      {js_result.variant_title}",
        f"Preis:        {formatted_price}",
        f"Varianten-ID: {js_result.effective_variant_id}",
        f"Geprueft am:  {formatted_time}",
        "",
        "Direktlink zum Produkt:",
        product_url,
    ]

    if warning_note:
        lines.extend(["", "---", warning_note])

    lines.extend(
        [
            "",
            "Viele Gruesse",
            "Sea Shepherd Merch Verfuegbarkeits-Bot",
        ]
    )
    return subject, "\n".join(lines)


def publish_sns_notification(
    topic_arn: str,
    subject: str,
    message: str,
) -> str:
    """Publish email notification to AWS SNS and return the SNS `MessageId`."""
    if not topic_arn:
        raise ValueError(
            "SNS_TOPIC_ARN environment variable must be set when publishing notifications"
        )
    if len(subject) > MAX_SNS_SUBJECT_LENGTH:
        subject = subject[:MAX_SNS_SUBJECT_LENGTH].rstrip()

    if boto3 is None:
        raise RuntimeError("boto3 is not available in this Python environment")

    sns_client = boto3.client("sns")
    response = sns_client.publish(
        TopicArn=topic_arn,
        Subject=subject,
        Message=message,
    )
    return str(response.get("MessageId", ""))


def _parse_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def lambda_handler(event: dict[str, Any] | None, context: Any = None) -> dict[str, Any]:
    """AWS Lambda entrypoint for checking product availability and sending SNS alerts."""
    payload = event if isinstance(event, dict) else {}

    configured_product_url = str(
        payload.get("product_url")
        or os.environ.get("PRODUCT_URL")
        or DEFAULT_PRODUCT_URL
    ).strip()
    product_js_url = str(
        payload.get("product_js_url")
        or os.environ.get("PRODUCT_JS_URL")
        or DEFAULT_PRODUCT_JS_URL
    ).strip()
    target_variant_id = str(
        payload.get("variant_id")
        or os.environ.get("TARGET_VARIANT_ID")
        or DEFAULT_TARGET_VARIANT_ID
    ).strip()
    target_size = str(
        payload.get("target_size")
        or os.environ.get("TARGET_SIZE")
        or DEFAULT_TARGET_SIZE
    ).strip()
    dry_run = _parse_bool(payload.get("dry_run", False))
    sns_topic_arn = str(os.environ.get("SNS_TOPIC_ARN") or "").strip()
    timeout_seconds = float(
        os.environ.get("REQUEST_TIMEOUT_SECONDS") or DEFAULT_REQUEST_TIMEOUT_SECONDS
    )

    log_structured(
        logging.INFO,
        "availability_check_started",
        product_js_url=product_js_url,
        configured_product_url=configured_product_url,
        target_variant_id=target_variant_id,
        target_size=target_size,
        dry_run=dry_run,
    )

    # Step 1: Fetch & evaluate Shopify `.js` endpoint
    raw_js = fetch_url_text(product_js_url, timeout_seconds=timeout_seconds)
    js_result = parse_shopify_product_js(
        raw_js,
        target_variant_id=target_variant_id,
        target_size=target_size,
    )

    if js_result.matched_by_fallback_size:
        log_structured(
            logging.WARNING,
            "variant_id_updated_via_size_fallback",
            requested_variant_id=js_result.requested_variant_id,
            effective_variant_id=js_result.effective_variant_id,
            target_size=target_size,
        )

    # Keep `variant=<effective_variant_id>` synchronized in the SSR HTML URL and email link
    effective_product_url = update_url_variant(
        configured_product_url, js_result.effective_variant_id
    )

    # Step 2: Fetch & evaluate SSR HTML product page
    raw_html = fetch_url_text(effective_product_url, timeout_seconds=timeout_seconds)
    html_result = parse_shopify_product_html(
        raw_html, expected_variant_id=js_result.effective_variant_id
    )

    # Step 3: Combine signals
    decision = evaluate_availability(js_result, html_result)

    checked_at = datetime.now(BERLIN_TZ)
    email_subject: str | None = None
    email_body: str | None = None
    sns_published = False
    sns_message_id: str | None = None

    if decision.is_available or dry_run:
        email_subject, email_body = build_notification_email(
            js_result=js_result,
            product_url=effective_product_url,
            warning_note=decision.warning_note,
            now=checked_at,
        )

    if decision.is_available and not dry_run:
        sns_message_id = publish_sns_notification(
            topic_arn=sns_topic_arn,
            subject=email_subject or "",
            message=email_body or "",
        )
        sns_published = True
        log_structured(
            logging.INFO,
            "sns_notification_sent",
            sns_message_id=sns_message_id,
            effective_variant_id=js_result.effective_variant_id,
            variant_title=js_result.variant_title,
        )

    result: dict[str, Any] = {
        "checked_at": checked_at.isoformat(),
        "is_available": decision.is_available,
        "decision_reason": decision.reason,
        "signals_contradict": decision.signals_contradict,
        "dry_run": dry_run,
        "product_title": js_result.product_title,
        "target_size": target_size,
        "variant_title": js_result.variant_title,
        "requested_variant_id": js_result.requested_variant_id,
        "effective_variant_id": js_result.effective_variant_id,
        "matched_by_fallback_size": js_result.matched_by_fallback_size,
        "price_eur": js_result.price_eur,
        "product_url": effective_product_url,
        "product_js_url": product_js_url,
        "js_available": js_result.js_available,
        "html_available": html_result.html_available,
        "html_details": asdict(html_result),
        "sns_published": sns_published,
        "sns_message_id": sns_message_id,
        "email_subject": email_subject,
        "email_body": email_body,
    }

    log_structured(
        logging.INFO,
        "availability_check_completed",
        is_available=decision.is_available,
        decision_reason=decision.reason,
        js_available=js_result.js_available,
        html_available=html_result.html_available,
        effective_variant_id=js_result.effective_variant_id,
        variant_title=js_result.variant_title,
        dry_run=dry_run,
        sns_published=sns_published,
    )

    return result
