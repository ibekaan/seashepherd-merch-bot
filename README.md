# Sea Shepherd Merch Verfügbarkeits-Bot

Serverloser AWS-Monitoring-Bot, der regelmäßig prüft, ob die **Sea Shepherd Unisex Softshelljacke Arctic White** in **Größe M** (`variant=40966407979191`) im offiziellen deutschen Shop (`shop.sea-shepherd.de`) wieder verfügbar ist, und sofort eine E-Mail-Benachrichtigung über **Amazon SNS** versendet.

---

## Architektur & Überblick

```
EventBridge Scheduler (stündlich 06:00–22:00 Uhr, Europe/Berlin)
        │
        ▼
AWS Lambda (Python 3.13, arm64) ──► HTTPS GET .js + SSR HTML (shop.sea-shepherd.de)
        │
        ├── Ausverkauft ──► Strukturiertes JSON-Log nach CloudWatch Logs
        │
        ├── Verfügbar!  ──► Amazon SNS Topic ──► E-Mail an Abonnenten
        │
        └── 3× Fehler   ──► CloudWatch Alarm ──► Amazon SNS Topic (Fehler-Warnung)
```

- **Laufzeitumgebung:** AWS Lambda `python3.13` (`arm64`), **null externe Pip-Dependencies** (reine Python-Standardbibliothek + `boto3` aus der Lambda-Runtime).
- **Infrastruktur:** Vollständig deklarativ verwaltet über Terraform (`terraform/`).

---

## Funktionsweise der Verfügbarkeitsprüfung

Shopify-Shops weisen bei reinen HTML- oder URL-Checks mehrere Fallstricke auf (z. B. stiller Fallback auf Größe `S` bei veralteter Variant-ID oder versteckte `<input name="id" disabled>`-Felder). Daher kombiniert [`src/handler.py`](src/handler.py) zwei unabhängige Prüfungen:

1. **Shopify `.js` Produkt-JSON (`.../unisex-softshelljacke-arctic-white.js`):**
   - Sucht primär nach `variant.id == TARGET_VARIANT_ID` (`40966407979191`).
   - **Selbstheilender Größen-Fallback:** Sollte Sea Shepherd die Varianten in Shopify neu anlegen (neue Variant-ID), fällt der Bot automatisch auf `option1 / title == TARGET_SIZE` (`M`) zurück und aktualisiert die geprüfte `variant_id` sowie den Produktlink (`?variant=<neue_id>`).
   - Liest `available`, Produkttitel und aktuellen Preis (`price / 100.0` EUR) aus.

2. **Server-Side-Rendered (SSR) HTML-Prüfung (`?variant=<id>`):**
   Ein spezialisierter `html.parser.HTMLParser` wertet drei unabhängige DOM-Signale aus:
   - **`SelectedVariant`-Guard (`<span id="SelectedVariant-...">`):** Stellt sicher, dass `data-variant-id` exakt der angefragten Variante entspricht (verhindert Fehlalarme durch Shopifys Fallback auf die verfügbare Größe `S`) und `data-available="true"` gesetzt ist.
   - **Preis-Badge (`.product-price-container .badges`):** Prüft, ob ein `<span class="badge out-of-stock">Ausverkauft</span>` vorhanden ist.
   - **Warenkorb-Button (`<button id="AddToCart">`):** Prüft gezielt das `<button>`-Element (ignoriert `<input name="id" disabled>`) auf `disabled`, die Klasse `sold-out` sowie den Buttontext (`"In den Warenkorb legen"` vs. `"Ausverkauft"`).

3. **Kombinierte Auswertung:**
   - Melden sowohl `.js` als auch SSR-HTML Verfügbarkeit, wird sofort per SNS benachrichtigt.
   - Widersprechen sich beide Signale, schreibt die Funktion ein detailliertes `WARNING`-JSON-Log nach CloudWatch. Bei eindeutigen Negativsignalen (`js_available == False`, Varianten-Mismatch oder Ausverkauft-Badge/Button) wird **keine** Mail ausgelöst. Falls in Zukunft lediglich der Button-Selektor im Shopify-Theme umbenannt wird, während `.js` `available=True` meldet und kein Ausverkauft-Badge existiert, wird dennoch mit einem technischen Hinweis benachrichtigt, damit kein Restock verloren geht.

---

## Projektstruktur

```text
.
├── src/
│   └── handler.py          # AWS Lambda Handler & Shopify JSON/HTML-Parser
├── tests/
│   └── test_handler.py     # Unit-Tests + Live-Smoke-Tests gegen shop.sea-shepherd.de
├── terraform/              # AWS Infrastruktur (Lambda, IAM, EventBridge, SNS, Logs)
├── .gitignore
└── README.md
```

---

## Konfiguration (Environment-Variablen)

| Variable | Pflicht | Default | Beschreibung |
| :--- | :---: | :--- | :--- |
| `PRODUCT_URL` | Nein | `https://shop.sea-shepherd.de/products/unisex-softshelljacke-arctic-white?variant=40966407979191` | SSR-Produktseite der Zielvariante |
| `PRODUCT_JS_URL` | Nein | `https://shop.sea-shepherd.de/products/unisex-softshelljacke-arctic-white.js` | Shopify JSON-Endpunkt des Produkts |
| `TARGET_VARIANT_ID` | Nein | `40966407979191` | Primäre Shopify Variant-ID (Größe M) |
| `TARGET_SIZE` | Nein | `M` | Fallback-Größe bei Varianten-Neuanlage |
| `SNS_TOPIC_ARN` | Ja (produktiv) | – | ARN des SNS-Topics für E-Mail-Versand |
| `REQUEST_TIMEOUT_SECONDS` | Nein | `15` | HTTP-Timeout pro Anfrage in Sekunden |

---

## Lokale Tests ausführen

Die Test-Suite benötigt keine Drittanbieter-Pakete und enthält neben Mock-basierten Unit-Tests auch einen Live-Smoke-Test gegen den echten Shop (Größe `M` = ausverkauft, Größe `3XL` = verfügbar):

```bash
python3 -m unittest discover -s tests -v
```

Um ausschließlich die Offline-Unit-Tests ohne Netzwerkzugriff auszuführen:

```bash
SKIP_LIVE_SHOP_TESTS=1 python3 -m unittest discover -s tests -v
```

---

## Deployment mit Terraform

Das Deployment erfolgt über das AWS-Profil **`ibekaan-private-1-Admin`**:

```bash
export AWS_PROFILE=ibekaan-private-1-Admin

cd terraform
terraform init
terraform plan
terraform apply
```

### WICHTIG: SNS E-Mail-Abonnement bestätigen!

Nach dem ersten `terraform apply` versendet AWS SNS automatisch eine **Subscription-Confirmation-E-Mail** (`AWS Notification - Subscription Confirmation`) an beide hinterlegten Empfängeradressen:

- `dinah.bekaan@gmail.com`
- `ibekaan95@gmail.com`

> **Hinweis:** Beide Empfänger müssen einmalig auf **„Confirm subscription“** in dieser Bestätigungs-E-Mail klicken (bitte auch den **Spam-/Werbung-Ordner** in Gmail prüfen!). Solange ein Abonnement im Status `PendingConfirmation` steht, stellt AWS SNS keine Verfügbarkeits-E-Mails an diese Adresse zu.

---

## Manuelles Testen in AWS

Der Lambda-Handler unterstützt optionale Event-Overrides (`variant_id`, `target_size`, `product_url`, `product_js_url`, `dry_run`), um die Funktion jederzeit gefahrlos in AWS zu testen:

### 1. Dry-Run-Test mit Größe M (kein E-Mail-Versand)

```bash
aws lambda invoke \
  --profile ibekaan-private-1-Admin \
  --function-name "$(terraform -chdir=terraform output -raw lambda_function_name)" \
  --cli-binary-format raw-in-base64-out \
  --payload '{"dry_run": true}' \
  /tmp/lambda-out-m.json && cat /tmp/lambda-out-m.json
```

### 2. Dry-Run-Test mit einer aktuell verfügbaren Größe (3XL) inkl. E-Mail-Vorschau

Prüft den kompletten Positiv-Pfad gegen den Live-Shop und gibt `email_subject` sowie `email_body` in der JSON-Antwort zurück, **ohne** eine SNS-Mail zu versenden:

```bash
aws lambda invoke \
  --profile ibekaan-private-1-Admin \
  --function-name "$(terraform -chdir=terraform output -raw lambda_function_name)" \
  --cli-binary-format raw-in-base64-out \
  --payload '{"variant_id": "40966408110263", "target_size": "3XL", "dry_run": true}' \
  /tmp/lambda-out-3xl.json && cat /tmp/lambda-out-3xl.json
```

### 3. End-to-End E-Mail-Test über SNS (sendet echte Test-Mail für 3XL)

Nachdem die SNS-Abos bestätigt wurden, lässt sich der reale E-Mail-Versand einmalig mit Größe `3XL` (`dry_run: false`) testen:

```bash
aws lambda invoke \
  --profile ibekaan-private-1-Admin \
  --function-name "$(terraform -chdir=terraform output -raw lambda_function_name)" \
  --cli-binary-format raw-in-base64-out \
  --payload '{"variant_id": "40966408110263", "target_size": "3XL", "dry_run": false}' \
  /tmp/lambda-out-e2e.json && cat /tmp/lambda-out-e2e.json
```
