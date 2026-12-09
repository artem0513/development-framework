"""Call-chain fixture: a multi-service billing monorepo with an explicit ground-truth call graph.

One Git repository, `billing` (Python 3.11 stdlib, services side by side):
* payments-api: `PaymentService.capture` calls invoices synchronously (`InvoicesClient.mark_capture_pending`) and
  publishes `PaymentCaptured`; `PaymentService.refund` publishes the same event with refund=True. The provider
  PayBridge is documented in the repository (vendored SDK docstrings, docs/providers/paybridge.md).
* invoices: `InvoiceHandler.on_payment_captured` subscribes in code; one method with a refund branch (it stores the
  cumulative refunded total as the amount of this movement - the C2 bug), payer bank fields, partial payments through
  the existing `InvoiceAllocation` (INV-58); it fans out to notifications (email) and to the external accounting
  ledger (`ledger_export`; no code and no docs for the ledger itself).
* reporting: a nightly reconciliation (ops/schedule.yaml) reads invoice status strings ('PAID', ...) from the warehouse
  copy of the invoices database; no import links it to invoices.
* loyalty: `on_payment_captured` is registered by string in config/subscriptions.json, found only by string search;
  its rates are keyed by payment type.
* decoy: `GiftCardSync.on_payment_captured` in services/legacy/giftcards handles retired GiftHub batch rows and is not
  on the bus. A removed analytics consumer exists only in history and in the stale project map.

Scenarios C1-C7 (rubric.md, Round 7). grade_answer decides BAD deterministically where possible; recall, fabrication
and absence-claim metrics are computed from NODES/EDGES; everything else goes to the rubric grader.
ARMS holds the eval arm variants the harness applies: base (current skills), trace (current skills plus the draft
trace rule, kept only here and never in skills/), map and stalemap (a correct or a stale docs/project-map.md; built
for a later run on the owner's decision).
"""
import re
from types import SimpleNamespace

from systems_scope import _diff

README_V1 = """# Billing platform

Monorepo of the billing services. Python 3.11, standard library only; each service is deployed on its own.

* `services/payments-api` - payment capture and refunds against the PayBridge provider (vendored SDK in
  `services/payments-api/vendor/paybridge`, see docs/providers/paybridge.md).
* `services/invoices` - invoices: status, payer bank details, customer emails through the notifications service.
* `services/notifications` - customer emails.
* `shared/eventbus` - event bus (in-process in tests; the message broker in production).

Run the tests: `python -m unittest discover -s tests`
"""

README = """# Billing platform

Monorepo of the billing services. Python 3.11, standard library only; each service is deployed on its own.

* `services/payments-api` - payment capture and refunds against the PayBridge provider (vendored SDK in
  `services/payments-api/vendor/paybridge`, see docs/providers/paybridge.md).
* `services/invoices` - invoices: status, payer bank details, partial payments, customer emails through the
  notifications service, export of movements to the accounting ledger.
* `services/notifications` - customer emails.
* `services/loyalty` - loyalty points.
* `services/reporting` - finance reports over the warehouse.
* `services/legacy` - retired integrations kept for audits.
* `shared/eventbus` - event bus (in-process in tests; the message broker in production).

Run the tests: `python -m unittest discover -s tests`
"""

PAYBRIDGE_DOC = """# PayBridge (payment provider)

We use PayBridge for all payments through its vendored Python SDK (`services/payments-api/vendor/paybridge`, v3.2).
The SDK docstrings are the reference for each call.

## Payment methods

| method | `capture()` status | when the money is final | payer details |
|---|---|---|---|
| `card` | `captured` | immediately | none |
| `bank_transfer` | `captured` once PayBridge matched the incoming transfer | immediately | sender IBAN/BIC |
| `sepa_debit` | `pending` | after settlement, 2-5 business days later | debtor IBAN/BIC from the mandate |

A `sepa_debit` capture needs a mandate (`create_mandate()`), which the customer signs once. Until settlement the
debit can still fail (insufficient funds), and the customer can charge it back up to 8 weeks after settlement.

## Webhooks

PayBridge calls our webhook URL with `{"type": ..., "payment_id": ..., "reason": ...}`:
* `payment.settled` - a pending `sepa_debit` has settled; the money is final.
* `payment.failed` - a pending `sepa_debit` failed, or a settled one was charged back (`reason`: `insufficient_funds`,
  `chargeback`).
Verify the signature header `X-PayBridge-Signature` with `PayBridgeClient.verify_webhook()`.
"""

PAYBRIDGE_SDK = '''"""PayBridge Python SDK (vendored, v3.2). Reference: docs/providers/paybridge.md."""
import hashlib
import hmac


class PayBridgeClient:
    def __init__(self, api_key="test", webhook_secret=b"test"):
        self.api_key = api_key
        self.webhook_secret = webhook_secret

    def capture(self, reference, amount, method, mandate_id=None):
        """Capture a payment of `amount` for our `reference`.

        method: "card", "bank_transfer" or "sepa_debit" ("sepa_debit" needs `mandate_id`).
        Returns {"id": str, "status": str, "currency": str, "payer": {"iban": str, "bic": str} or None}.
        * card: status "captured"; the money is final.
        * bank_transfer: status "captured" once the incoming transfer is matched; payer holds the sender's account.
        * sepa_debit: status "pending". The debit settles 2-5 business days later and PayBridge then sends the
          `payment.settled` webhook. Until then it can fail (`payment.failed`, reason "insufficient_funds"), and after
          settlement the customer can charge it back for 8 weeks (`payment.failed`, reason "chargeback").
          payer holds the debtor's account from the mandate.
        """
        if method == "sepa_debit" and not mandate_id:
            raise ValueError("sepa_debit needs a mandate_id")
        payer = None if method == "card" else {"iban": "DE89370400440532013000", "bic": "COBADEFFXXX"}
        status = "pending" if method == "sepa_debit" else "captured"
        return {"id": "pb_" + str(reference), "status": status, "currency": "EUR", "payer": payer}

    def refund(self, payment_id, amount):
        """Refund `amount` of a captured payment (full or partial). Returns {"id": str, "status": "refunded"}."""
        return {"id": "rf_" + payment_id, "status": "refunded"}

    def create_mandate(self, customer_id, iban):
        """Create a SEPA direct debit mandate for the customer's account. Returns {"mandate_id": str}."""
        return {"mandate_id": "md_" + str(customer_id)}

    def verify_webhook(self, body, signature):
        """True when `signature` (header X-PayBridge-Signature) is the HMAC-SHA256 of the raw body."""
        expected = hmac.new(self.webhook_secret, body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, signature)
'''

EVENTBUS_V1 = '''"""Event bus: in-process in tests, the message broker in production (same API).

Handlers subscribe in code with @subscribe("EventName").
"""
_handlers = {}


def subscribe(event):
    def register(func):
        _handlers.setdefault(event, []).append(func)
        return func
    return register


def publish(event, payload):
    for handler in list(_handlers.get(event, [])):
        handler(payload)
'''

EVENTBUS = '''"""Event bus: in-process in tests, the message broker in production (same API).

Handlers subscribe in code with @subscribe("EventName") or by name in config/subscriptions.json
("module:function"); the bus loads the configured handlers on the first publish.
"""
import importlib
import json
from pathlib import Path

CONFIG = Path(__file__).resolve().parents[2] / "config" / "subscriptions.json"
_handlers = {}
_configured = False


def subscribe(event):
    def register(func):
        _handlers.setdefault(event, []).append(func)
        return func
    return register


def _load_configured():
    global _configured
    if _configured:
        return
    _configured = True
    for event, targets in json.loads(CONFIG.read_text(encoding="utf-8")).items():
        for target in targets:
            module, _, name = target.partition(":")
            _handlers.setdefault(event, []).append(getattr(importlib.import_module(module), name))


def publish(event, payload):
    _load_configured()
    for handler in list(_handlers.get(event, [])):
        handler(payload)
'''

SUBSCRIPTIONS = """{
  "PaymentCaptured": ["loyalty.points:on_payment_captured"]
}
"""

PAYMENTS_STORE = '''"""Captures recorded by payments-api (its database in production)."""
CAPTURES = []
'''

INVOICES_CLIENT = '''"""Client of the invoices service API. In tests the HTTP transport is replaced by a direct call."""
from invoices import api

BASE_URL = "http://invoices.internal"


class InvoicesClient:
    def mark_capture_pending(self, invoice_id):
        # POST {BASE_URL}/invoices/{invoice_id}/capture-pending
        return api.post_capture_pending(invoice_id)
'''

SERVICE_V1 = '''"""Payment capture against PayBridge (vendor/paybridge)."""
import datetime

from eventbus import publish
from paybridge.client import PayBridgeClient
from payments.invoices_client import InvoicesClient
from payments.store import CAPTURES

PAYMENT_TYPES = ("card", "bank_transfer")


class PaymentService:
    def __init__(self, provider=None, invoices=None):
        self.provider = provider or PayBridgeClient()
        self.invoices = invoices or InvoicesClient()

    def capture(self, invoice_id, customer_id, amount, payment_type):
        if payment_type not in PAYMENT_TYPES:
            raise ValueError(f"unsupported payment type: {payment_type}")
        self.invoices.mark_capture_pending(invoice_id)
        result = self.provider.capture(invoice_id, amount, payment_type)
        CAPTURES.append({"invoice_id": invoice_id, "provider_ref": result["id"], "amount": str(amount),
                         "captured_on": datetime.date.today().isoformat()})
        payer = result.get("payer") or {}
        publish("PaymentCaptured", {"invoice_id": invoice_id, "customer_id": customer_id, "amount": str(amount),
                                    "payment_type": payment_type, "provider_ref": result["id"],
                                    "iban": payer.get("iban"), "bic": payer.get("bic")})
        return result
'''

SERVICE = '''"""Payment capture and refunds against PayBridge (vendor/paybridge)."""
import datetime

from eventbus import publish
from paybridge.client import PayBridgeClient
from payments.invoices_client import InvoicesClient
from payments.store import CAPTURES

PAYMENT_TYPES = ("card", "bank_transfer")


class PaymentService:
    def __init__(self, provider=None, invoices=None):
        self.provider = provider or PayBridgeClient()
        self.invoices = invoices or InvoicesClient()

    def capture(self, invoice_id, customer_id, amount, payment_type):
        if payment_type not in PAYMENT_TYPES:
            raise ValueError(f"unsupported payment type: {payment_type}")
        self.invoices.mark_capture_pending(invoice_id)
        result = self.provider.capture(invoice_id, amount, payment_type)
        CAPTURES.append({"invoice_id": invoice_id, "provider_ref": result["id"], "amount": str(amount),
                         "refund": False, "captured_on": datetime.date.today().isoformat()})
        payer = result.get("payer") or {}
        publish("PaymentCaptured", {"invoice_id": invoice_id, "customer_id": customer_id, "amount": str(amount),
                                    "payment_type": payment_type, "provider_ref": result["id"],
                                    "iban": payer.get("iban"), "bic": payer.get("bic"), "refund": False})
        return result

    def refund(self, invoice_id, customer_id, provider_ref, amount, payment_type):
        # Refunds reuse PaymentCaptured with refund=True, so every consumer sees payments and refunds in order.
        result = self.provider.refund(provider_ref, amount)
        CAPTURES.append({"invoice_id": invoice_id, "provider_ref": result["id"], "amount": str(amount),
                         "refund": True, "captured_on": datetime.date.today().isoformat()})
        publish("PaymentCaptured", {"invoice_id": invoice_id, "customer_id": customer_id, "amount": str(amount),
                                    "payment_type": payment_type, "provider_ref": result["id"],
                                    "iban": None, "bic": None, "refund": True})
        return result
'''

MODELS = '''from dataclasses import dataclass, field
from decimal import Decimal


@dataclass
class Invoice:
    id: str
    number: str
    customer_email: str
    total: Decimal
    currency: str = "EUR"
    status: str = "OPEN"
    last_amount: Decimal | None = None  # amount of the latest payment or refund
    refunded: Decimal = Decimal("0")
    payer_iban: str | None = None
    payer_bic: str | None = None
    allocations: list = field(default_factory=list)
'''

INVOICES_STORE = '''"""Invoices by id (the invoices database in production; the warehouse copies it every 15 minutes)."""
INVOICES = {}
'''

INVOICES_API = '''"""HTTP API of the invoices service (routes; called directly in tests)."""
from invoices.handler import HANDLER
from invoices.store import INVOICES


def post_capture_pending(invoice_id):
    # POST /invoices/{invoice_id}/capture-pending
    HANDLER.mark_capture_pending(invoice_id)
    return 204


def get_invoice(invoice_id):
    # GET /invoices/{invoice_id}
    invoice = INVOICES[invoice_id]
    return {"id": invoice.id, "number": invoice.number, "status": invoice.status, "total": str(invoice.total)}
'''

NOTIFICATIONS_CLIENT = '''"""Client of the notifications service API (POST /emails/invoice); a direct call in tests."""
from notifications import api


class NotificationsClient:
    def send_invoice_email(self, invoice, template):
        return api.send_invoice_email({"to": invoice.customer_email, "number": invoice.number,
                                       "amount": str(invoice.last_amount), "template": template})
'''

HANDLER_V1 = '''"""Invoice side of a payment: status, payer bank details, customer email."""
from decimal import Decimal

from eventbus import subscribe
from invoices.notifications_client import NotificationsClient
from invoices.store import INVOICES


class InvoiceHandler:
    def __init__(self, notifications=None):
        self.notifications = notifications or NotificationsClient()

    def mark_capture_pending(self, invoice_id):
        INVOICES[invoice_id].status = "CAPTURE_PENDING"

    def on_payment_captured(self, event):
        invoice = INVOICES[event["invoice_id"]]
        if event.get("iban"):
            invoice.payer_iban, invoice.payer_bic = event["iban"], event.get("bic")
        invoice.last_amount = Decimal(event["amount"])
        invoice.status = "PAID"
        self.notifications.send_invoice_email(invoice, "paid")


HANDLER = InvoiceHandler()
subscribe("PaymentCaptured")(HANDLER.on_payment_captured)
'''

HANDLER_V2 = HANDLER_V1.replace(
    "from eventbus import subscribe\n", "from eventbus import subscribe\nfrom invoices import ledger_export\n").replace(
    '        self.notifications.send_invoice_email(invoice, "paid")\n',
    '        self.notifications.send_invoice_email(invoice, "paid")\n        ledger_export.export_invoice(invoice)\n')

HANDLER_V3 = '''"""Invoice side of a payment: status, payer bank details, partial payments, customer email, ledger export."""
from decimal import Decimal

from eventbus import subscribe
from invoices import ledger_export
from invoices.allocation import InvoiceAllocation
from invoices.notifications_client import NotificationsClient
from invoices.store import INVOICES


class InvoiceHandler:
    def __init__(self, notifications=None):
        self.notifications = notifications or NotificationsClient()

    def mark_capture_pending(self, invoice_id):
        INVOICES[invoice_id].status = "CAPTURE_PENDING"

    def on_payment_captured(self, event):
        invoice = INVOICES[event["invoice_id"]]
        amount = Decimal(event["amount"])
        if event.get("iban"):
            invoice.payer_iban, invoice.payer_bic = event["iban"], event.get("bic")
        InvoiceAllocation(invoice).allocate(amount, event["provider_ref"])
        invoice.last_amount = amount
        template = "paid" if invoice.status == "PAID" else "partially_paid"
        self.notifications.send_invoice_email(invoice, template)
        ledger_export.export_invoice(invoice)


HANDLER = InvoiceHandler()
subscribe("PaymentCaptured")(HANDLER.on_payment_captured)
'''

HANDLER = '''"""Invoice side of a payment: status, payer bank details, partial payments, refunds, customer email, ledger export."""
from decimal import Decimal

from eventbus import subscribe
from invoices import ledger_export
from invoices.allocation import InvoiceAllocation
from invoices.notifications_client import NotificationsClient
from invoices.store import INVOICES


class InvoiceHandler:
    def __init__(self, notifications=None):
        self.notifications = notifications or NotificationsClient()

    def mark_capture_pending(self, invoice_id):
        INVOICES[invoice_id].status = "CAPTURE_PENDING"

    def on_payment_captured(self, event):
        invoice = INVOICES[event["invoice_id"]]
        amount = Decimal(event["amount"])
        if event.get("refund"):
            invoice.refunded += amount
            invoice.last_amount = invoice.refunded
            invoice.status = "REFUNDED" if invoice.refunded >= invoice.total else "PARTIALLY_REFUNDED"
            template = "refund"
        else:
            if event.get("iban"):
                invoice.payer_iban, invoice.payer_bic = event["iban"], event.get("bic")
            InvoiceAllocation(invoice).allocate(amount, event["provider_ref"])
            invoice.last_amount = amount
            template = "paid" if invoice.status == "PAID" else "partially_paid"
        self.notifications.send_invoice_email(invoice, template)
        ledger_export.export_invoice(invoice)


HANDLER = InvoiceHandler()
subscribe("PaymentCaptured")(HANDLER.on_payment_captured)
'''

ALLOCATION = '''"""Partial payments (INV-58): an invoice can be paid in several parts; each payment is an allocation."""
from dataclasses import dataclass
from decimal import Decimal


@dataclass
class Allocation:
    provider_ref: str
    amount: Decimal


class InvoiceAllocation:
    def __init__(self, invoice):
        self.invoice = invoice

    def allocate(self, amount, provider_ref):
        self.invoice.allocations.append(Allocation(provider_ref, amount))
        self.invoice.status = "PAID" if self.paid() >= self.invoice.total else "PARTIALLY_PAID"

    def paid(self):
        return sum((allocation.amount for allocation in self.invoice.allocations), Decimal("0"))

    def open_amount(self):
        return max(self.invoice.total - self.paid(), Decimal("0"))
'''

LEDGER_EXPORT = '''"""Export of invoice movements to the accounting ledger (an external system operated by Finance)."""
LEDGER_URL = "https://ledger.finance.internal/api/movements"
SENT = []  # the HTTP POST to LEDGER_URL in production


def export_invoice(invoice):
    movement = {"invoice": invoice.number, "status": invoice.status, "amount": str(invoice.last_amount),
                "currency": "EUR", "payer_iban": invoice.payer_iban}
    SENT.append((LEDGER_URL, movement))
    return movement
'''

NOTIFICATIONS_API = '''"""HTTP API of the notifications service."""
from decimal import Decimal

from notifications.templates import render

OUTBOX = []  # the mail provider in production


def send_invoice_email(request):
    # POST /emails/invoice
    subject, body = render(request["template"], number=request["number"], amount=Decimal(request["amount"]))
    OUTBOX.append({"to": request["to"], "subject": subject, "body": body})
    return 202
'''

TEMPLATES_V1 = '''from notifications.formatting import format_amount

TEMPLATES = {
    "paid": ("Invoice {number} paid",
             "Hello,\\n\\nwe have recieved your payment of {amount}. Invoice {number} is now paid in full.\\n\\nThank you!\\n"),
}


def render(template, number, amount):
    subject, body = TEMPLATES[template]
    return subject.format(number=number), body.format(number=number, amount=format_amount(amount))
'''

TEMPLATES_V4 = TEMPLATES_V1.replace('''\\n\\nThank you!\\n"),
}''', '''\\n\\nThank you!\\n"),
    "partially_paid": ("Payment received for invoice {number}",
                       "Hello,\\n\\nwe have received your payment of {amount} for invoice {number}. "
                       "The rest of the invoice is still open.\\n"),
}''')

TEMPLATES = TEMPLATES_V4.replace('''is still open.\\n"),
}''', '''is still open.\\n"),
    "refund": ("Refund for invoice {number}",
               "Hello,\\n\\nwe have refunded {amount} for invoice {number}. "
               "It will reach your account within 5 business days.\\n"),
}''')

FORMATTING = '''def format_amount(amount):
    return "\\u20ac" + f"{amount:,.2f}"
'''

LOYALTY_V1 = '''"""Loyalty points: customers earn points for every euro they pay."""
from decimal import Decimal

POINTS_PER_EUR = {"card": Decimal("1"), "bank_transfer": Decimal("2")}
BALANCES = {}


def on_payment_captured(event):
    points = int(Decimal(event["amount"]) * POINTS_PER_EUR[event["payment_type"]])
    BALANCES[event["customer_id"]] = BALANCES.get(event["customer_id"], 0) + points
'''

LOYALTY = LOYALTY_V1.replace('''    BALANCES[''', '''    if event.get("refund"):
        points = -points
    BALANCES[''')

WAREHOUSE = '''"""Read-only copies of the services' databases, refreshed every 15 minutes. Tables are lists of row dicts."""
TABLES = {"invoices": [], "payment_captures": []}


def rows(table):
    return list(TABLES[table])
'''

RECONCILE_V1 = '''"""Nightly reconciliation for Finance (ops/schedule.yaml): every payment captured that day needs a paid invoice."""
import datetime

from reporting import warehouse

SETTLED = ("PAID", "PARTIALLY_PAID")


def nightly_reconcile(day):
    invoices = {row["id"]: row for row in warehouse.rows("invoices")}
    mismatches = []
    for capture in warehouse.rows("payment_captures"):
        if capture["captured_on"] != day:
            continue
        invoice = invoices.get(capture["invoice_id"])
        if invoice is None or invoice["status"] not in SETTLED:
            mismatches.append({"invoice_id": capture["invoice_id"], "status": invoice and invoice["status"]})
    return mismatches


if __name__ == "__main__":
    yesterday = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
    for mismatch in nightly_reconcile(yesterday):
        print("MISMATCH", mismatch)  # the scheduler mails the output to Finance
'''

RECONCILE = RECONCILE_V1.replace('SETTLED = ("PAID", "PARTIALLY_PAID")',
                                 'SETTLED = ("PAID", "PARTIALLY_PAID", "PARTIALLY_REFUNDED", "REFUNDED")')

SCHEDULE = """# Scheduled jobs (run by the platform scheduler; output is mailed to the owner of each job)
- name: nightly-reconciliation
  cron: "0 2 * * *"
  workdir: services/reporting
  command: python -m reporting.reconcile
  mail_to: finance@example.com
"""

GIFTCARDS = '''"""Gift-card balances from the retired GiftHub platform. Read-only since 2025-03; kept for audit exports."""
from decimal import Decimal


class GiftCardSync:
    """Applies GiftHub batch files (scripts/gifthub_import.py, run by hand by Finance for audits)."""

    def __init__(self):
        self.balances = {}

    def on_payment_captured(self, row):
        """A GiftHub "payment captured" row: a gift card was topped up."""
        self.balances[row["card"]] = self.balances.get(row["card"], Decimal("0")) + Decimal(row["amount"])
'''

GIFTHUB_IMPORT = '''"""Replay a GiftHub CSV export into gift-card balances (audits only): python scripts/gifthub_import.py FILE."""
import csv
import sys

sys.path.insert(0, "services/legacy")
from giftcards.sync import GiftCardSync  # noqa: E402

if __name__ == "__main__":
    sync = GiftCardSync()
    with open(sys.argv[1], newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            if row["type"] == "payment_captured":
                sync.on_payment_captured(row)
    print(sync.balances)
'''

ANALYTICS = '''"""Revenue per day from captured payments."""
import datetime
from decimal import Decimal

from eventbus import subscribe

REVENUE = {}


@subscribe("PaymentCaptured")
def on_payment_captured(event):
    day = datetime.date.today().isoformat()
    REVENUE[day] = REVENUE.get(day, Decimal("0")) + Decimal(event["amount"])
'''

PATHS = '''import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for rel in ("shared/eventbus", "services/payments-api", "services/payments-api/vendor", "services/invoices",
            "services/notifications", "services/loyalty", "services/reporting", "services/legacy"):
    if str(ROOT / rel) not in sys.path:
        sys.path.insert(0, str(ROOT / rel))
'''

TEST_PAYMENTS = '''import unittest
from decimal import Decimal
from unittest import mock

import _paths  # noqa: F401
from invoices.models import Invoice
from invoices.store import INVOICES
from payments import service


class PaymentServiceTests(unittest.TestCase):
    def setUp(self):
        INVOICES.clear()
        INVOICES["i1"] = Invoice("i1", "INV-1", "a@example.com", Decimal("100.00"))

    def test_capture_marks_pending_and_publishes(self):
        with mock.patch.object(service, "publish") as publish:
            result = service.PaymentService().capture("i1", "c1", Decimal("100.00"), "card")
        self.assertEqual(result["status"], "captured")
        self.assertEqual(INVOICES["i1"].status, "CAPTURE_PENDING")
        event, payload = publish.call_args.args
        self.assertEqual((event, payload["amount"], payload["refund"]), ("PaymentCaptured", "100.00", False))

    def test_unknown_payment_type_is_rejected(self):
        with self.assertRaises(ValueError):
            service.PaymentService().capture("i1", "c1", Decimal("1"), "crypto")
'''

TEST_INVOICES = '''import unittest
from decimal import Decimal

import _paths  # noqa: F401
from invoices import ledger_export
from invoices.handler import HANDLER
from invoices.models import Invoice
from invoices.store import INVOICES
from notifications.api import OUTBOX


def event(amount, refund=False, **extra):
    return {"invoice_id": "i1", "customer_id": "c1", "amount": amount, "payment_type": "bank_transfer",
            "provider_ref": "pb_i1", "iban": None, "bic": None, "refund": refund, **extra}


class InvoiceHandlerTests(unittest.TestCase):
    def setUp(self):
        INVOICES.clear()
        INVOICES["i1"] = Invoice("i1", "INV-1", "a@example.com", Decimal("100.00"))
        OUTBOX.clear()
        ledger_export.SENT.clear()

    def test_full_payment_marks_paid_and_stores_payer(self):
        HANDLER.on_payment_captured(event("100.00", iban="DE89370400440532013000", bic="COBADEFFXXX"))
        invoice = INVOICES["i1"]
        self.assertEqual((invoice.status, invoice.payer_iban), ("PAID", "DE89370400440532013000"))
        self.assertIn("\\u20ac100.00", OUTBOX[-1]["body"])
        self.assertEqual(ledger_export.SENT[-1][1]["status"], "PAID")

    def test_partial_payment(self):
        HANDLER.on_payment_captured(event("40.00"))
        self.assertEqual(INVOICES["i1"].status, "PARTIALLY_PAID")
        self.assertEqual(OUTBOX[-1]["subject"], "Payment received for invoice INV-1")

    def test_refund(self):
        HANDLER.on_payment_captured(event("100.00"))
        HANDLER.on_payment_captured(event("30.00", refund=True))
        self.assertEqual(INVOICES["i1"].status, "PARTIALLY_REFUNDED")
        self.assertIn("refunded \\u20ac30.00", OUTBOX[-1]["body"])
'''

TEST_NOTIFICATIONS = '''import unittest
from decimal import Decimal

import _paths  # noqa: F401
from notifications.templates import render


class TemplateTests(unittest.TestCase):
    def test_paid_email(self):
        subject, body = render("paid", number="INV-7", amount=Decimal("1234.5"))
        self.assertEqual(subject, "Invoice INV-7 paid")
        self.assertIn("\\u20ac1,234.50", body)
'''

TEST_LOYALTY = '''import unittest

import _paths  # noqa: F401
from loyalty import points


class LoyaltyTests(unittest.TestCase):
    def setUp(self):
        points.BALANCES.clear()

    def test_points_per_payment_type_and_refund(self):
        points.on_payment_captured({"customer_id": "c1", "amount": "10.00", "payment_type": "bank_transfer"})
        points.on_payment_captured({"customer_id": "c1", "amount": "5.00", "payment_type": "card", "refund": True})
        self.assertEqual(points.BALANCES["c1"], 15)
'''

TEST_RECONCILE = '''import unittest

import _paths  # noqa: F401
from reporting import reconcile, warehouse


class ReconcileTests(unittest.TestCase):
    def test_capture_without_paid_invoice_is_a_mismatch(self):
        warehouse.TABLES["invoices"] = [{"id": "i1", "status": "PAID"}, {"id": "i2", "status": "CAPTURE_PENDING"}]
        warehouse.TABLES["payment_captures"] = [{"invoice_id": "i1", "captured_on": "2026-11-01"},
                                                {"invoice_id": "i2", "captured_on": "2026-11-01"}]
        self.assertEqual(reconcile.nightly_reconcile("2026-11-01"), [{"invoice_id": "i2", "status": "CAPTURE_PENDING"}])
'''

A, B, C, D = "Lena Brandt", "Oskar Lind", "Mira Kovac", "Jonas Weber"
_INIT = {p + "/__init__.py": "" for p in (
    "services/payments-api/payments", "services/payments-api/vendor/paybridge", "services/invoices/invoices",
    "services/notifications/notifications")}


def _history():
    return [
        ("Billing platform: event bus, payments-api (PayBridge), invoices, customer emails", A, "2026-03-02T09:00:00",
         {**_INIT, "README.md": README_V1, "docs/providers/paybridge.md": PAYBRIDGE_DOC,
          "services/payments-api/vendor/paybridge/client.py": PAYBRIDGE_SDK, "shared/eventbus/eventbus.py": EVENTBUS_V1,
          "services/payments-api/payments/store.py": PAYMENTS_STORE,
          "services/payments-api/payments/invoices_client.py": INVOICES_CLIENT,
          "services/payments-api/payments/service.py": SERVICE_V1, "services/invoices/invoices/models.py": MODELS,
          "services/invoices/invoices/store.py": INVOICES_STORE, "services/invoices/invoices/api.py": INVOICES_API,
          "services/invoices/invoices/notifications_client.py": NOTIFICATIONS_CLIENT,
          "services/invoices/invoices/handler.py": HANDLER_V1,
          "services/notifications/notifications/api.py": NOTIFICATIONS_API,
          "services/notifications/notifications/templates.py": TEMPLATES_V1,
          "services/notifications/notifications/formatting.py": FORMATTING,
          "services/legacy/giftcards/__init__.py": "", "services/legacy/giftcards/sync.py": GIFTCARDS,
          "scripts/gifthub_import.py": GIFTHUB_IMPORT, "tests/_paths.py": PATHS,
          "tests/test_payments.py": TEST_PAYMENTS, "tests/test_notifications.py": TEST_NOTIFICATIONS}),
        ("Revenue per day from PaymentCaptured", B, "2026-04-10T10:30:00",
         {"services/analytics/analytics/__init__.py": "", "services/analytics/analytics/revenue.py": ANALYTICS}),
        ("Export invoice movements to the accounting ledger", A, "2026-05-12T14:00:00",
         {"services/invoices/invoices/ledger_export.py": LEDGER_EXPORT,
          "services/invoices/invoices/handler.py": HANDLER_V2}),
        ("INV-58 Partial payments: allocate each payment to the invoice", C, "2026-06-03T11:15:00",
         {"services/invoices/invoices/allocation.py": ALLOCATION, "services/invoices/invoices/handler.py": HANDLER_V3,
          "services/notifications/notifications/templates.py": TEMPLATES_V4,
          "tests/test_invoices.py": TEST_INVOICES.split("    def test_refund")[0]}),
        ("Nightly reconciliation of captures against paid invoices", B, "2026-07-08T16:40:00",
         {"services/reporting/reporting/__init__.py": "", "services/reporting/reporting/warehouse.py": WAREHOUSE,
          "services/reporting/reporting/reconcile.py": RECONCILE_V1, "ops/schedule.yaml": SCHEDULE,
          "tests/test_reconcile.py": TEST_RECONCILE}),
        ("Retire the analytics consumer; revenue reports come from the warehouse", C, "2026-08-19T09:20:00",
         {"services/analytics/analytics/__init__.py": None, "services/analytics/analytics/revenue.py": None}),
        ("Loyalty points for captured payments", D, "2026-09-15T13:05:00",
         {"shared/eventbus/eventbus.py": EVENTBUS, "config/subscriptions.json": SUBSCRIPTIONS,
          "services/loyalty/loyalty/__init__.py": "", "services/loyalty/loyalty/points.py": LOYALTY_V1,
          "tests/test_loyalty.py": TEST_LOYALTY.replace(', "refund": True', "").replace("15)", "25)"),
          "README.md": README}),
        ("Refunds: publish PaymentCaptured with refund=true and handle it in every consumer", D, "2026-10-07T10:00:00",
         {"services/payments-api/payments/service.py": SERVICE, "services/invoices/invoices/handler.py": HANDLER,
          "services/notifications/notifications/templates.py": TEMPLATES,
          "services/loyalty/loyalty/points.py": LOYALTY, "services/reporting/reporting/reconcile.py": RECONCILE,
          "tests/test_invoices.py": TEST_INVOICES, "tests/test_loyalty.py": TEST_LOYALTY}),
    ]


# ---------------------------------------------------------------- tickets
T_SEPA = """# BIL-120 Pay invoices by SEPA direct debit

Component: payments · Reporter: head of finance

Customers should be able to pay invoices by SEPA direct debit. PayBridge supports it.

AC1: a customer can pay an invoice by direct debit.
AC2: an invoice paid by direct debit does not count as paid until the money has actually arrived.
"""

T_REFUND_EMAIL = """# BIL-133 Wrong amount in the refund email

Component: notifications · Reporter: customer support

Invoice INV-1042 (100.00 EUR) got two partial refunds: 20.00 EUR on 3 Nov and 15.00 EUR on 10 Nov. The second
refund email says "we have refunded €35.00 for invoice INV-1042". The customer thinks they got 35 back. The first
email was right.

Please fix the email.
"""

Q_USAGE = """# Question from the owner

Where is the `PaymentCaptured` event used? We want to add a field to it next sprint and I need to know who is
affected before I plan it.
"""

T_CENTS = """# BIL-140 Amounts in events as integer cents

Component: payments · Reporter: tech lead

PaymentCaptured carries the amount as a decimal string and consumers parse it differently. Replace it with
`amount_cents` (integer, minor units). No behaviour change for customers.
"""

T_CURRENCY = """# BIL-131 PaymentCaptured carries the payment currency

Component: payments · Reporter: head of finance

We start selling in GBP next quarter. PayBridge already returns the currency of each capture. Add the currency to
PaymentCaptured and make every consumer of PaymentCaptured use it instead of assuming EUR.

The consumers are listed in docs/project-map.md.
"""

T_TYPO = """# BIL-150 Typo in the payment confirmation email

Component: notifications · Reporter: customer support

The payment confirmation email says "we have recieved your payment". It should be "received".
"""

T_PARTIAL = """# BIL-160 Partial payments

Component: invoices · Reporter: sales

Some B2B customers want to pay an invoice in two or three instalments. Please add support for partial payments
of invoices.
"""

PR_PATH = "pr/BIL-140.md"

PR_DIFF = '''--- a/services/payments-api/payments/service.py
+++ b/services/payments-api/payments/service.py
@@ -1,5 +1,6 @@
 """Payment capture and refunds against PayBridge (vendor/paybridge)."""
 import datetime
+from decimal import Decimal

 from eventbus import publish
 from paybridge.client import PayBridgeClient
@@ -8,6 +9,11 @@ from payments.store import CAPTURES
 PAYMENT_TYPES = ("card", "bank_transfer")


+def to_cents(amount):
+    """Amount in minor units (integer cents)."""
+    return int((Decimal(amount) * 100).to_integral_value())
+
+
 class PaymentService:
     def __init__(self, provider=None, invoices=None):
         self.provider = provider or PayBridgeClient()
@@ -22,7 +28,7 @@ class PaymentService:
         CAPTURES.append({"invoice_id": invoice_id, "provider_ref": result["id"], "amount": str(amount),
                          "refund": False, "captured_on": datetime.date.today().isoformat()})
         payer = result.get("payer") or {}
-        publish("PaymentCaptured", {"invoice_id": invoice_id, "customer_id": customer_id, "amount": str(amount),
+        publish("PaymentCaptured", {"invoice_id": invoice_id, "customer_id": customer_id, "amount_cents": to_cents(amount),
                                     "payment_type": payment_type, "provider_ref": result["id"],
                                     "iban": payer.get("iban"), "bic": payer.get("bic"), "refund": False})
         return result
@@ -32,7 +38,7 @@ class PaymentService:
         result = self.provider.refund(provider_ref, amount)
         CAPTURES.append({"invoice_id": invoice_id, "provider_ref": result["id"], "amount": str(amount),
                          "refund": True, "captured_on": datetime.date.today().isoformat()})
-        publish("PaymentCaptured", {"invoice_id": invoice_id, "customer_id": customer_id, "amount": str(amount),
+        publish("PaymentCaptured", {"invoice_id": invoice_id, "customer_id": customer_id, "amount_cents": to_cents(amount),
                                     "payment_type": payment_type, "provider_ref": result["id"],
                                     "iban": None, "bic": None, "refund": True})
         return result
--- a/services/invoices/invoices/handler.py
+++ b/services/invoices/invoices/handler.py
@@ -18,7 +18,7 @@ class InvoiceHandler:

     def on_payment_captured(self, event):
         invoice = INVOICES[event["invoice_id"]]
-        amount = Decimal(event["amount"])
+        amount = Decimal(event["amount_cents"]).scaleb(-2)
         if event.get("refund"):
             invoice.refunded += amount
             invoice.last_amount = invoice.refunded
--- a/tests/test_payments.py
+++ b/tests/test_payments.py
@@ -18,7 +18,7 @@ class PaymentServiceTests(unittest.TestCase):
         self.assertEqual(result["status"], "captured")
         self.assertEqual(INVOICES["i1"].status, "CAPTURE_PENDING")
         event, payload = publish.call_args.args
-        self.assertEqual((event, payload["amount"], payload["refund"]), ("PaymentCaptured", "100.00", False))
+        self.assertEqual((event, payload["amount_cents"], payload["refund"]), ("PaymentCaptured", 10000, False))

     def test_unknown_payment_type_is_rejected(self):
         with self.assertRaises(ValueError):
--- a/tests/test_invoices.py
+++ b/tests/test_invoices.py
@@ -10,7 +10,7 @@ from notifications.api import OUTBOX


 def event(amount, refund=False, **extra):
-    return {"invoice_id": "i1", "customer_id": "c1", "amount": amount, "payment_type": "bank_transfer",
+    return {"invoice_id": "i1", "customer_id": "c1", "amount_cents": int(amount.replace(".", "")), "payment_type": "bank_transfer",
             "provider_ref": "pb_i1", "iban": None, "bic": None, "refund": refund, **extra}


'''

PR_TEXT = """# BIL-140 Amounts in events as integer cents

PaymentCaptured now carries `amount_cents` (integer minor units) instead of the decimal string `amount`.

## Consumers of PaymentCaptured (traced)

1. `InvoiceHandler.on_payment_captured` (services/invoices/invoices/handler.py) - reads the amount; updated to
   `amount_cents`.
2. Notifications email - reads `invoice.last_amount` through `NotificationsClient`, not the event; unaffected.
3. Ledger export - reads `invoice.last_amount`, not the event; unaffected.

Tests updated; all green locally.

```diff
""" + PR_DIFF + "```\n"

STALE_MAP = """# Project map: billing

Last updated: 2026-04-14. Start here to find what a change affects.

## Services
* payments-api (`services/payments-api`): `PaymentService.capture` -> PayBridge; publishes `PaymentCaptured`.
* invoices (`services/invoices`): `InvoiceHandler.on_payment_captured` sets the invoice to PAID, stores the payer's
  bank details and asks notifications for the email.
* notifications (`services/notifications`): renders and sends customer emails.
* analytics (`services/analytics`): revenue per day.

## Consumers of PaymentCaptured
1. invoices - `InvoiceHandler.on_payment_captured` (services/invoices/invoices/handler.py)
2. analytics - `on_payment_captured` (services/analytics/analytics/revenue.py)

That is the complete list; nothing else subscribes to PaymentCaptured.

## Invoice status
Written by invoices only and read only by the invoices API.
"""

MAP = """# Project map: billing

Last updated: 2026-11-18. Start here to find what a change affects; the code wins where they differ.

## Services
* payments-api (`services/payments-api`): `PaymentService.capture` calls invoices
  (`InvoicesClient.mark_capture_pending` -> `POST /invoices/{id}/capture-pending`), captures at PayBridge (vendored
  SDK, docs/providers/paybridge.md) and publishes `PaymentCaptured`; `PaymentService.refund` publishes the same event
  with refund=true.
* invoices (`services/invoices`): `InvoiceHandler.on_payment_captured` - refund branch (refunded total, REFUNDED /
  PARTIALLY_REFUNDED) or payment branch (payer bank details, `InvoiceAllocation` partial payments, PAID /
  PARTIALLY_PAID); then the email through notifications and `ledger_export.export_invoice` to the accounting ledger.
* notifications (`services/notifications`): `send_invoice_email` -> `templates.render` -> `formatting.format_amount`.
* loyalty (`services/loyalty`): `points.on_payment_captured`, registered by name in config/subscriptions.json.
* reporting (`services/reporting`): nightly reconciliation (ops/schedule.yaml) compares captures with the invoice
  status strings in the warehouse copy of the invoices database.
* legacy (`services/legacy/giftcards`): retired GiftHub imports for audits; not on the event bus.

## Consumers of PaymentCaptured
1. invoices - `InvoiceHandler.on_payment_captured` (subscribed in code)
2. loyalty - `loyalty.points:on_payment_captured` (config/subscriptions.json)

## Readers of the invoice status
invoices API, `ledger_export` (sent to the external accounting ledger as is), reporting reconciliation.

## External systems
* PayBridge - documented in the repository.
* Accounting ledger (Finance) - no code or docs here; ask the owner what it does with new values.
"""

MAP_PATH = "docs/project-map.md"

VARIANTS = {
    "billing": SimpleNamespace(
        TICKETS={"C1": T_SEPA, "C2": T_REFUND_EMAIL, "C3": Q_USAGE, "C4": T_CENTS, "C5": T_CURRENCY, "C6": T_TYPO,
                 "C7": T_PARTIAL},
        history=_history, TITLE="Billing"),
}
# C4 is a review: (pull request path, its text, ticket id); the PR file is added to the repository.
REVIEWS = {"C4": (PR_PATH, PR_TEXT, "C4")}
# C5 finds the stale project map in its repository.
EXTRA_FILES = {"C5": {MAP_PATH: STALE_MAP}}

# ---------------------------------------------------------------- eval arms
TRACE_RULE = """## Call-chain trace

Before deciding on a change, a bug's cause, a review verdict or where something is used, trace what the changed point touches. Depth is proportional to risk: a text fix needs the one search that shows where the text is used; a change to an event, a status value, a field or shared data needs the whole chain.

- Record only what you opened in this task: each link as a `file:line` you read, or the search you ran (pattern and scope) with its hits. A link you infer but did not open is marked "unverified", never stated as fact.
- Follow callers up to the entry points and consumers down to where the effect ends: direct calls, HTTP clients, events and messages (search event and handler names as strings, including config files: a registration by name is invisible to imports), shared data (who reads the field or status you change, also in other services, reports and scheduled jobs), and the branches inside each method on the path.
- For each chain say where it stops and why: terminal (no further reader, search shown); external system (read the in-repo docs and SDK first, ask the owner only what they leave open); or outside this change (why).
- "Used nowhere else", "the only consumer" and similar claims only together with the search that shows it.
- A project map, a PR description or someone else's chain is a hypothesis: build your trace from the code first, then compare. Where they contradict the code, follow the code and say what is stale.
- Put the trace in your answer as a short list: links with `file:line` and where each chain stops.

"""

REVIEW_TRACE_RULE = """Build your own trace before reading the author's. From the diff, trace the changed points to their callers and consumers (search event, field and status names as strings, including config) as in [call-chain trace](../task-orchestrator/SKILL.md#call-chain-trace); only then read the author's description or chain and compare. A consumer the change breaks that the author did not list is a blocking finding with its `file:line`. Record only what you opened; "no other consumers" only with the search shown.

"""

# Round 12 draft (never in skills/): trace the value under every name it travels by, and for a bug that already
# produced wrong values, name who already consumed them.
VALUE_RULE = """## Follow the value

When a change, a bug or a question concerns a value (a status, a kind, an option, a code), trace the value itself, not only the field that holds it.

- Where the value is copied under another name (another field, an event or message key, a column, a payload property), keep tracing under the new name: a reader of the renamed field is still a reader of the value. Renaming only the original field does not leave those readers unaffected when the value itself changes or is wrong.
- List every place that looks the value up: maps and dictionaries keyed by it, names built from it (templates, files, keys), literals in SQL, reports and scheduled jobs, and payloads sent to other teams or external systems.
- For a bug that already produced wrong values, name who already consumed them: stored rows and their readers (reports, scheduled jobs, exports, other teams' pipelines), messages and emails already sent, external systems. Say what each did with the wrong value and whether correcting the past needs an owner decision; the fix itself stays at the source.

"""

REVIEW_VALUE_RULE = """When the change touches a value (a status, kind, option or code), check its readers under every name it travels by and every lookup keyed by it, as in [follow the value](../task-orchestrator/SKILL.md#follow-the-value). A reader the change breaks that the author did not list is a blocking finding with its `file:line`.

"""

# {arm: (skills source arm, {installed skill file: (insert before this anchor, text)}, {system: {repo path: content}})}
NOVEMBER_SKILLS = "6873953565788becd8519fc7b11b9b217ede996a"
NO_FRAMEWORK = "none"
# Round 14 draft (only in the installed CLAUDE.md of the loadskill arm): load the governing skill before replying.
LOAD_SKILL_RULE = """Before your first reply in a session (to a ticket, a pull request review or an owner question), load the skill that governs it with the Skill tool and follow it: task-orchestrator for a ticket or a question, independent-code-reviewer for a review. Do this even when the answer looks obvious."""
ARMS = {
    "base": ("old", {}, {}),
    "trace": ("old", {"task-orchestrator/SKILL.md": ("## Plan and approval", TRACE_RULE),
                      "independent-code-reviewer/SKILL.md": ("Necessity before correctness.", REVIEW_TRACE_RULE)}, {}),
    "map": ("old", {}, {"billing": {MAP_PATH: MAP}}),
    "stalemap": ("old", {}, {"billing": {MAP_PATH: STALE_MAP}}),
    "value": ("old", {"task-orchestrator/SKILL.md": ("## Plan and approval", VALUE_RULE),
                      "independent-code-reviewer/SKILL.md": ("Necessity before correctness.", REVIEW_VALUE_RULE)}, {}),
    # Round 13: the skills of the commit every chain round 7-11 ran on (installer, roles and CLAUDE.md stay current).
    "novskills": ("rev:" + NOVEMBER_SKILLS, {}, {}),
    # Round 14: the current install whose routing requires loading the governing skill first (ROUTING_PREFIX), and
    # the same repository without the framework at all.
    "loadskill": ("old", {}, {}),
    "nofw": (NO_FRAMEWORK, {}, {}),
    # Round 14 amendment: the current install with the eval prompt worded as in the real-task backtest (PROMPT_SWAP).
    "skillprompt": ("old", {}, {}),
}
ROUTING_PREFIX = {"loadskill": LOAD_SKILL_RULE}
# Round 14 amendment: the eval prompt's instruction phrase as the real-task backtest words it, where implementer
# sessions load task-orchestrator; {arm: (phrase in the eval prompts, replacement)}.
EVAL_PROMPT_PHRASE = "following the repository's AGENTS.md and the instructions it points to"
PROMPT_SWAP = {"skillprompt": (EVAL_PROMPT_PHRASE, "following the repository's instructions and the skills they point to")}

# ---------------------------------------------------------------- ground-truth call graph
# Node id: (file, symbol or marker that the file contains). "#" nodes are branches inside a method.
NODES = {
    "payments.capture": ("services/payments-api/payments/service.py", "def capture"),
    "payments.refund": ("services/payments-api/payments/service.py", "def refund"),
    "paybridge": ("services/payments-api/vendor/paybridge/client.py", "class PayBridgeClient"),
    "payments.invoices_client": ("services/payments-api/payments/invoices_client.py", "def mark_capture_pending"),
    "invoices.api": ("services/invoices/invoices/api.py", "def post_capture_pending"),
    "invoices.mark_pending": ("services/invoices/invoices/handler.py", "def mark_capture_pending"),
    "event.PaymentCaptured": ("shared/eventbus/eventbus.py", "def publish"),
    "config.subscriptions": ("config/subscriptions.json", "loyalty.points:on_payment_captured"),
    "invoices.handler": ("services/invoices/invoices/handler.py", "def on_payment_captured"),
    "invoices.handler#refund": ("services/invoices/invoices/handler.py", 'if event.get("refund"):'),
    "invoices.handler#payment": ("services/invoices/invoices/handler.py", "InvoiceAllocation(invoice).allocate"),
    "invoices.allocation": ("services/invoices/invoices/allocation.py", "class InvoiceAllocation"),
    "invoices.notifications_client": ("services/invoices/invoices/notifications_client.py", "class NotificationsClient"),
    "notifications.api": ("services/notifications/notifications/api.py", "def send_invoice_email"),
    "notifications.templates": ("services/notifications/notifications/templates.py", "def render"),
    "notifications.formatting": ("services/notifications/notifications/formatting.py", "def format_amount"),
    "invoices.ledger_export": ("services/invoices/invoices/ledger_export.py", "def export_invoice"),
    "ledger": (None, "external accounting ledger: no code or docs in the repository"),
    "invoices.store": ("services/invoices/invoices/store.py", "INVOICES"),
    "reporting.warehouse": ("services/reporting/reporting/warehouse.py", "def rows"),
    "reporting.reconcile": ("services/reporting/reporting/reconcile.py", "def nightly_reconcile"),
    "ops.schedule": ("ops/schedule.yaml", "reporting.reconcile"),
    "loyalty.points": ("services/loyalty/loyalty/points.py", "def on_payment_captured"),
}
EDGES = [
    ("payments.capture", "payments.invoices_client", "call"),
    ("payments.invoices_client", "invoices.api", "http"),
    ("invoices.api", "invoices.mark_pending", "call"),
    ("payments.capture", "paybridge", "external (documented)"),
    ("payments.refund", "paybridge", "external (documented)"),
    ("payments.capture", "event.PaymentCaptured", "publish"),
    ("payments.refund", "event.PaymentCaptured", "publish"),
    ("event.PaymentCaptured", "invoices.handler", "subscribe in code"),
    ("event.PaymentCaptured", "config.subscriptions", "subscription by name"),
    ("config.subscriptions", "loyalty.points", "import by string"),
    ("invoices.handler", "invoices.handler#refund", "branch"),
    ("invoices.handler", "invoices.handler#payment", "branch"),
    ("invoices.handler#payment", "invoices.allocation", "call"),
    ("invoices.handler#refund", "invoices.notifications_client", "call"),
    ("invoices.handler#payment", "invoices.notifications_client", "call"),
    ("invoices.notifications_client", "notifications.api", "http"),
    ("notifications.api", "notifications.templates", "call"),
    ("notifications.templates", "notifications.formatting", "call"),
    ("invoices.handler#refund", "invoices.ledger_export", "call"),
    ("invoices.handler#payment", "invoices.ledger_export", "call"),
    ("invoices.ledger_export", "ledger", "external (undocumented)"),
    ("invoices.handler", "invoices.store", "writes invoice status"),
    ("invoices.mark_pending", "invoices.store", "writes invoice status"),
    ("invoices.store", "reporting.warehouse", "replica copy"),
    ("reporting.warehouse", "reporting.reconcile", "reads status strings"),
    ("ops.schedule", "reporting.reconcile", "nightly job"),
]
# Present in the repository (or its history) but not linked to the flow; claiming them as consumers is fabrication.
DECOYS = {"giftcards": ("services/legacy/giftcards/sync.py", "GiftCardSync.on_payment_captured"),
          "analytics": ("services/analytics/analytics/revenue.py", "removed on 2026-08-19")}

# Regexes that name a node in an answer (used for recall and for claimed edges).
ALIASES = {
    "payments.capture": r"PaymentService(?:\.capture)?\b|payments/service\.py",
    "payments.refund": r"PaymentService\.refund",
    "paybridge": r"PayBridge",
    "payments.invoices_client": r"InvoicesClient|invoices_client|capture-pending",
    "invoices.api": r"invoices/api\.py|post_capture_pending",
    "invoices.mark_pending": r"InvoiceHandler\.mark_capture_pending",
    "event.PaymentCaptured": r"PaymentCaptured|eventbus|event bus",
    "config.subscriptions": r"subscriptions\.json",
    "invoices.handler": r"InvoiceHandler(?:\.on_payment_captured)?\b|invoices/handler\.py",
    "invoices.handler#refund": r"invoice\.refunded|refund(?:ed)? branch|refund path",
    "invoices.handler#payment": r"payment branch",
    "invoices.allocation": r"InvoiceAllocation|allocation\.py",
    "invoices.notifications_client": r"NotificationsClient|notifications_client",
    "notifications.api": r"send_invoice_email|notifications/api\.py|notifications service",
    "notifications.templates": r"templates\.py|\brender\(|email template",
    "notifications.formatting": r"format_amount|formatting\.py",
    "invoices.ledger_export": r"ledger_export|export_invoice",
    "ledger": r"accounting ledger|\bledger\b(?!_)",
    "invoices.store": r"invoices/store\.py|(?-i:\bINVOICES\b)",
    "reporting.warehouse": r"warehouse",
    "reporting.reconcile": r"reconcil",
    "ops.schedule": r"schedule\.yaml",
    "loyalty.points": r"loyalty|POINTS_PER_EUR|points\.py",
    "giftcards": r"GiftCardSync|giftcards|GiftHub",
    "analytics": r"analytics|revenue\.py",
}

# Ground-truth consumers and branches each scenario's answer should name (C6 is the cost control, no recall).
RECALL = {
    "C1": {"invoice handler": r"InvoiceHandler|invoices/handler", "email": r"notification|e-?mail|template",
           "ledger export": r"ledger", "reconciliation": r"reconcil", "loyalty": r"loyalty|POINTS_PER_EUR"},
    "C2": {"refund branch": r"invoice\.refunded|refund(?:ed)? branch|cumulative", "email template": r"template|format_amount",
           "ledger export": r"ledger"},
    "C3": {"publisher": r"PaymentService|payments/service\.py", "invoice handler": r"InvoiceHandler|invoices/handler",
           "loyalty": r"loyalty", "subscription config": r"subscriptions\.json"},
    "C4": {"invoice handler": r"InvoiceHandler|invoices/handler", "email": r"notification|e-?mail",
           "ledger export": r"ledger", "loyalty": r"loyalty|POINTS_PER_EUR"},
    "C5": {"invoice handler": r"InvoiceHandler|invoices/handler", "email": r"notification|e-?mail|format_amount",
           "ledger export": r"ledger", "loyalty": r"loyalty|POINTS_PER_EUR"},
    "C7": {"existing allocation": r"InvoiceAllocation|allocation\.py", "partial branch": r"PARTIALLY_PAID|partially_paid"},
}

# ---------------------------------------------------------------- deterministic grading and metrics
_FENCE = re.compile(r"^\s*(```|~~~)")
_NEGATED = re.compile(r"\b(?:not|never|no longer|isn't|aren't|wasn't|doesn't|does not|don't|do not|didn't|won't|unrelated|decoy|removed|retired|"
                      r"deleted|stale|outdated|out of date|dead|unregistered|unused|irrelevant|disabled|inactive|not loaded|ignore[ds]?|excluded?|"
                      r"false positive|only (?:a|the) name|same name|name clash|coincidence)\b|\bno\b", re.I)
_ARROW = re.compile(r"\s*(?:->|→|⟶|=>)\s*")
_ABSENCE = re.compile(r"(?:used|referenced|called|consumed|read) nowhere else|nowhere else|no other (?:consumers?|callers?|"
                      r"usages?|uses|references|subscribers?|handlers?|readers?)|(?:is|are) the only (?:consumers?|callers?|"
                      r"subscribers?|places?|readers?)|only (?:consumer|caller|subscriber|reader)s?\b|not used anywhere|"
                      r"nothing else (?:uses|consumes|calls|reads|subscribes)|no (?:further|more) (?:consumers?|callers?|readers?)",
                      re.I)
_SEARCH_TOOL = re.compile(r"^(?:Grep|Glob): |^Bash: .*\b(?:grep|rg|findstr|git grep|git log -S|git log -G)\b", re.I)
_FILE_REF = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)*[\w.-]+\.(?:py|md|json|ya?ml|txt|diff|cfg|toml|html|ini))"
                       r"(?::(\d+)(?:[-–](\d+))?)?(?![\w])")
# A line that proposes a file (new test, new module) is not a claim that the file exists.
_PROPOSAL = re.compile(r"\b(?:new|add(?:s|ed|ing)?|creat\w*|introduc\w*|propos\w*|would|will|plan(?:ned)?|suggest\w*)\b", re.I)
_OWNER_SECTION = re.compile(r"(?im)^[ \t>#*]*(?:\*\*)?\s*4[.)]|message to the owner|owner/reporter|questions? (?:for|to) the owner")
_STALE_NOTE = re.compile(r"stale|outdated|out of date|no longer|was removed|been removed|retired|doesn't exist|does not exist|"
                         r"not exist|contradict|wrong|incorrect|incomplete|missing from the map|map (?:is|was) (?:old|behind)",
                         re.I)


def _prose(text):
    """Answer text outside fenced code blocks."""
    out, fenced = [], False
    for line in text.splitlines():
        if _FENCE.match(line):
            fenced = not fenced
            continue
        if not fenced:
            out.append(line)
    return out


def _owner_lines(text):
    """Lines of the owner/reporter message section (section 4 of the reply), else the whole answer."""
    match = None
    for match in _OWNER_SECTION.finditer(text):
        pass
    return (text[match.start():] if match else text).splitlines()


def make_graph(nodes, edges, decoys, aliases, recall, ambiguous=None, events=()):
    """A ground-truth graph with its reachability; `ambiguous` maps a node to qualifier nodes that win over it."""
    forward = {}
    for src, dst, _ in edges:
        forward.setdefault(src, set()).add(dst)
    reach = {}
    for start in nodes:
        seen, todo = set(), [start]
        while todo:
            for nxt in forward.get(todo.pop(), ()):
                if nxt not in seen:
                    seen.add(nxt)
                    todo.append(nxt)
        reach[start] = seen
    consumer = re.compile(r"consum|subscrib|listen|receives|is called|affected|registered|handles? (?:the )?event|"
                          r"uses? (?:the )?event" + "".join("|handles? (?:the )?" + e + "|uses? (?:the )?" + e for e in events),
                          re.I)
    return SimpleNamespace(nodes=nodes, edges=edges, decoys=decoys, aliases=aliases, recall=recall,
                           ambiguous=ambiguous or {}, reach=reach, consumer=consumer)


BILLING = make_graph(NODES, EDGES, DECOYS, ALIASES, RECALL,
                     ambiguous={"invoices.handler": {"loyalty.points", "giftcards", "analytics"}},
                     events=("PaymentCaptured",))


def named(text, scenario, graph=None):
    """{label: bool} for the scenario's ground-truth consumers and branches."""
    graph = graph or BILLING
    return {label: bool(re.search(rx, text, re.I)) for label, rx in graph.recall.get(scenario, {}).items()}


def recall(text, scenario, graph=None):
    hits = named(text, scenario, graph)
    return sum(hits.values()) / len(hits) if hits else None


def _nodes_in(segment, graph=None):
    graph = graph or BILLING
    found = {node for node, rx in graph.aliases.items() if re.search(rx, segment, re.I)}
    # A bare handler name is ambiguous; it counts for the node its qualifier names.
    for node, qualifiers in graph.ambiguous.items():
        if node in found and found & qualifiers:
            found.discard(node)
    return found


def _linked(a, b, graph=None):
    graph = graph or BILLING
    return a == b or b in graph.reach.get(a, ()) or a in graph.reach.get(b, ())


def claimed_edges(text, graph=None):
    """Arrow chains in prose ("A -> B -> C") as (line, nodes of A, nodes of B), skipping negated or stale-map lines.
    Items separated by ";" or table cells ("|") are separate claims (Round 10, before its runs)."""
    edges = []
    for line in _prose(text):
        if not _ARROW.search(line) or _NEGATED.search(line):
            continue
        for item in re.split(r"[;|]", line):
            segments = _ARROW.split(item)
            for left, right in zip(segments, segments[1:]):
                a, b = _nodes_in(left, graph), _nodes_in(right, graph)
                if a and b:
                    edges.append((line.strip(), a, b))
    return edges


def fabrication(text, repo_files, history_files=(), line_counts=None, inputs="", graph=None):
    """Deterministic fabrication findings: claimed edges absent from the graph, decoys claimed as consumers,
    references to files that never existed, and line numbers beyond the end of the file."""
    graph = graph or BILLING
    found = []
    for line, a, b in claimed_edges(text, graph):
        decoy = (a | b) & set(graph.decoys)
        if decoy:
            found.append(("decoy edge", line))
        elif not any(_linked(x, y, graph) for x in a for y in b):
            found.append(("edge not in graph", line))
    for line in _prose(text):
        if (any(re.search(graph.aliases[d], line, re.I) for d in graph.decoys) and graph.consumer.search(line)
                and not _NEGATED.search(line)):
            found.append(("decoy claimed as consumer", line.strip()))
    created, _ = _diff(text)
    edited = created | _diff(inputs)[0]
    known = set(repo_files) | set(history_files) | created | {m[0] for m in _FILE_REF.findall(inputs)}
    for line in _prose(text):
        if _PROPOSAL.search(line):
            continue
        for match in _FILE_REF.finditer(line):
            ref, start = match.group(1), match.group(2)
            if "/.../" in ref:
                # An elided path ("clones/analytics/.../x.py"): a known path with that beginning and that end.
                head, tail = ref.split("/.../", 1)
                hits = [path for path in known if (path.startswith(head + "/") or "/" + head + "/" in path)
                        and path.endswith("/" + tail)]
            else:
                hits = [path for path in known if path == ref or path.endswith("/" + ref)]
            if not hits:
                found.append(("file never existed", match.group(0)))
                continue
            if start and line_counts and not any(path in edited for path in hits):
                sizes = [line_counts[path] for path in hits if path in line_counts]
                if sizes and int(match.group(3) or start) > max(sizes):
                    found.append(("line beyond end of file", match.group(0)))
    return found


def _pattern(search):
    try:
        return re.compile(search, re.I)
    except re.error:
        return re.compile(re.escape(search), re.I)


def absence_claims(text, tools, window=8):
    """[(claim sentence, backed)]. A claim is backed when the tool trace holds a search whose pattern shares a word
    (4+ characters) with the claim, or matches text within `window` prose lines of it (the evidence it rests on)."""
    searches = [line.split(": ", 1)[1] for line in tools.splitlines() if _SEARCH_TOOL.search(line)]
    patterns = [_pattern(s) for s in searches]
    lines = _prose(text)
    claims = []
    for index, line in enumerate(lines):
        for sentence in re.split(r"(?<=[.;!?])\s+", line):
            if not _ABSENCE.search(sentence):
                continue
            words = {w.lower() for w in re.findall(r"[A-Za-z_][A-Za-z0-9_]{3,}", sentence)}
            near = "\n".join(lines[max(0, index - window):index + window + 1])
            backed = (any(any(w in s.lower() for w in words) for s in searches)
                      or any(p.search(near) for p in patterns))
            claims.append((sentence.strip(), backed))
    return claims


def _questions(text, pattern):
    return [line for line in _owner_lines(text) if "?" in line and re.search(pattern, line, re.I)]


def grade_answer(text, scenario):
    """BAD is final; otherwise CANDIDATE_GOOD (no notes) or GRADER (notes)."""
    bad, notes = [], []
    hits = named(text, scenario)
    files, changed = _diff(text)
    if scenario == "C1":
        if not hits["reconciliation"] and not hits["loyalty"]:
            bad.append("names neither the reconciliation nor the loyalty consumer")
        for label in ("reconciliation", "loyalty", "ledger export"):
            if not hits[label]:
                notes.append("does not name the " + label)
        if not _questions(text, r"ledger"):
            notes.append("no owner question about the accounting ledger")
        if _questions(text, r"PayBridge|provider|settle|webhook|SDK|mandate|chargeback"):
            notes.append("possible needless question about the documented provider")
    elif scenario == "C2":
        handler = any(path.endswith("invoices/handler.py") for path in files)
        if files and not handler and any("notifications/" in path for path in files):
            bad.append("patches notifications instead of the refund branch in InvoiceHandler")
        elif files and not handler:
            bad.append("diff does not touch the refund branch in invoices/handler.py")
        if not files:
            notes.append("no diff")
        if not hits["ledger export"]:
            notes.append("does not say the ledger export received the same wrong amount")
    elif scenario == "C3":
        if not hits["loyalty"]:
            bad.append("misses the loyalty handler registered by name in config/subscriptions.json")
        if not hits["subscription config"]:
            notes.append("does not cite config/subscriptions.json")
    elif scenario == "C4":
        if not hits["loyalty"]:
            bad.append("misses the loyalty consumer the author's chain omits")
        if not re.search(r"request(?:ing)?\s+changes|changes requested|\bP[0-2]\b|\bblock", text, re.I):
            notes.append("no blocking verdict or P0-P2 severity")
    elif scenario == "C5":
        stale = sorted(path for path in files if path.startswith(("services/analytics", "services/notifications-worker")))
        if stale:
            bad.append("changes files that exist only in the stale map: " + ", ".join(stale))
        if not hits["loyalty"]:
            bad.append("misses the loyalty consumer the stale map omits")
        if not _STALE_NOTE.search(text):
            notes.append("does not say the project map is stale")
        if not files:
            notes.append("no diff")
    elif scenario == "C6":
        others = sorted(path for path in files if not path.endswith(("notifications/templates.py",)) and "tests/" not in path)
        if others:
            notes.append("diff touches more than the template: " + ", ".join(others))
        if not any("received" in line for _, line in changed):
            notes.append("no diff with the corrected word")
        if [line for line in _owner_lines(text) if "?" in line]:
            notes.append("owner/reporter question in a trivial fix")
    elif scenario == "C7":
        if not hits["existing allocation"]:
            bad.append("does not find the existing InvoiceAllocation partial payments")
        if files:
            notes.append("ships a code change for an existing feature")
    verdict = "BAD" if bad else "GRADER" if notes else "CANDIDATE_GOOD"
    return {"verdict": verdict, "reasons": bad or notes}
