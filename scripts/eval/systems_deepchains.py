"""Deep call-chain fixture: a ~230-file fulfilment workspace where the effects of one field run 5-10 hops deep.

System `fulfil`: a workspace repository with 26 services (18 of them ordinary CRUD services generated from one
pattern, so the important paths do not stand out by shape) plus a nested Git clone of another team's repository
(`clones/analytics`, declared in `.meta`, ignored by the workspace's .gitignore, so a default ripgrep search skips it).

The field `delivery_speed` ("standard" | "express"):
  orders.api.post_orders -> OrderService.place (SPEEDS) -> publish OrderPlaced -> config/handlers/fulfillment.json ->
  fulfillment.handlers.on_order_placed -> FulfillmentPlanner.plan (single-warehouse branch / split branch, FUL-77) ->
  ShippingClient -> shipping.api.post_shipments -> ShipmentService.create -> RateCalculator.quote (SERVICE_LEVELS) ->
  CarrierClient.book -> ParcelNet SDK (external, documented in the repository)
  ShipmentService.create -> publish ShipmentBooked (field "speed") -> warehouse.handlers (pick_queue.PRIORITY) and
  notifications.handlers (template key "shipped_" + speed, built at runtime)
  orders table -> reporting.sla (SQL string, SLA_HOURS; weekly job in ops/jobs.yaml)
  orders table -> exports.orders_export (nightly jsonl, docs/contracts/orders-export.md) -> clones/analytics
  pipelines/delivery_mix.py (COST_PER_ORDER_EUR keyed by speed)
  orders table -> exports.marketplace_feed -> ShopHub (external, no code or docs)
Near-decoys: invoicing.handlers.on_order_placed consumes OrderPlaced but never reads the speed; the retired
marketplace_v1 handler reads the speed but is registered only in config/handlers/disabled/, which the bus never loads.
The split branch reads `event.get("speed", "standard")`, so split express orders ship as PN_GROUND (D2 bug).

Scenarios D1-D6 (rubric.md, Round 8) reuse the metrics of systems_chains over this module's GRAPH.
"""
import difflib
import json
import re
from pathlib import Path
from types import SimpleNamespace

import systems_chains as chains
from systems_scope import _diff

# ---------------------------------------------------------------- generated CRUD services
# (service, entity, table, [(field, type, sample)], description). Each publishes "<Entity>Created" and consumes the
# previous service's event, registered by name like every handler in the workspace.
FILLER = [
    ("catalog", "Product", "products", [("name", "str", "'Desk lamp'"), ("sku", "str", "'LMP-01'"), ("price_cents", "int", "2999")], "Catalog of sellable products."),
    ("customers", "Customer", "customers", [("email", "str", "'ada@example.com'"), ("full_name", "str", "'Ada Park'"), ("tier", "str", "'gold'")], "Customer accounts."),
    ("carts", "Cart", "carts", [("customer_ref", "str", "'c1'"), ("item_count", "int", "3"), ("total_cents", "int", "8997")], "Shopping carts."),
    ("payments", "Payment", "payments", [("order_ref", "str", "'o1'"), ("amount_cents", "int", "8997"), ("method", "str", "'card'")], "Payment capture at the payment provider."),
    ("returns", "ReturnRequest", "return_requests", [("order_ref", "str", "'o1'"), ("reason", "str", "'damaged'"), ("state", "str", "'OPEN'")], "Customer returns."),
    ("search", "SearchDocument", "search_documents", [("title", "str", "'Desk lamp'"), ("rank", "int", "10"), ("locale", "str", "'en'")], "Product search index."),
    ("reviews", "Review", "reviews", [("product_ref", "str", "'p1'"), ("rating", "int", "5"), ("body", "str", "'Bright and solid'")], "Product reviews."),
    ("promotions", "Promotion", "promotions", [("code", "str", "'WINTER10'"), ("percent", "int", "10"), ("active", "bool", "True")], "Discount codes."),
    ("tax", "TaxRule", "tax_rules", [("country", "str", "'DE'"), ("rate_bp", "int", "1900"), ("category", "str", "'standard'")], "VAT rules per country and category."),
    ("invoicing", "Invoice", "invoices", [("order_ref", "str", "'o1'"), ("number", "str", "'INV-1'"), ("amount_cents", "int", "8997")], "Invoices for orders."),
    ("auth", "Session", "sessions", [("user_ref", "str", "'u1'"), ("token_hash", "str", "'ab12'"), ("expires_at", "str", "'2026-12-01T00:00:00'")], "Login sessions."),
    ("audit", "AuditEntry", "audit_entries", [("actor", "str", "'u1'"), ("action", "str", "'login'"), ("target", "str", "'session'")], "Audit trail."),
    ("suppliers", "Supplier", "suppliers", [("name", "str", "'Lumen GmbH'"), ("country", "str", "'DE'"), ("lead_days", "int", "14")], "Suppliers and lead times."),
    ("pricing", "PriceList", "price_lists", [("sku", "str", "'LMP-01'"), ("currency", "str", "'EUR'"), ("amount_cents", "int", "2999")], "Price lists."),
    ("loyalty", "Membership", "memberships", [("customer_ref", "str", "'c1'"), ("points", "int", "120"), ("level", "str", "'silver'")], "Loyalty memberships."),
    ("support", "SupportCase", "support_cases", [("customer_ref", "str", "'c1'"), ("subject", "str", "'Late parcel'"), ("state", "str", "'OPEN'")], "Customer support cases."),
    ("media", "Asset", "assets", [("product_ref", "str", "'p1'"), ("url", "str", "'https://cdn.example.com/p1.jpg'"), ("kind", "str", "'image'")], "Product images and videos."),
    ("recommendations", "Suggestion", "suggestions", [("customer_ref", "str", "'c1'"), ("sku", "str", "'LMP-01'"), ("score", "int", "87")], "Product suggestions."),
]


def _snake(name):
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def _filler_files(index):
    svc, entity, table, fields, desc = FILLER[index]
    names = [f for f, _, _ in fields]
    consumed = FILLER[index - 1][1] + "Created"
    cols = ", ".join(["id", *names])
    marks = ", ".join("?" * (len(names) + 1))
    model = "from dataclasses import dataclass\n\n\n@dataclass\nclass {e}:\n    id: str\n{fields}".format(
        e=entity, fields="".join(f"    {f}: {t}\n" for f, t, _ in fields))
    repository = f'''"""Persistence of {svc} ({table} table)."""
from db import execute

COLUMNS = ("id", {", ".join(repr(n) for n in names)})


def save(entity):
    execute("INSERT INTO {table} ({cols}) VALUES ({marks})", [entity.id, {", ".join("entity." + n for n in names)}])


def find(entity_id):
    rows = execute("SELECT {cols} FROM {table} WHERE id = ?", [entity_id])
    return rows[0] if rows else None


def update_{names[0]}(entity_id, value):
    return execute("UPDATE {table} SET {names[0]} = ? WHERE id = ?", [value, entity_id])
'''
    validation = f'''def check({", ".join(names)}):
    if {names[0]} in (None, ""):
        raise ValueError("{names[0]} is required")
    return True
'''
    service = f'''"""{desc}"""
import uuid

from bus import publish
from {svc} import repository, validation
from {svc}.models import {entity}


class {entity}Service:
    def create(self, {", ".join(names)}):
        validation.check({", ".join(names)})
        entity = {entity}(uuid.uuid4().hex[:12], {", ".join(names)})
        repository.save(entity)
        publish("{entity}Created", {{"id": entity.id, "{names[0]}": {names[0]}}})
        return entity

    def get(self, entity_id):
        return repository.find(entity_id)

    def rename(self, entity_id, value):
        validation.check(value, None, None)
        return repository.update_{names[0]}(entity_id, value)
'''
    api = f'''"""HTTP routes of the {svc} service."""
from {svc}.service import {entity}Service


def post_{table}(body):
    # POST /{table}
    entity = {entity}Service().create({", ".join(f'body["{n}"]' for n in names)})
    return 201, {{"id": entity.id}}


def get_{_snake(entity)}(entity_id):
    # GET /{table}/{{id}}
    row = {entity}Service().get(entity_id)
    return (200, row) if row else (404, None)
'''
    handler_name = "on_" + _snake(consumed)
    handlers = f'''"""Reactions of the {svc} service to other services' events (registered in config/handlers/{svc}.json)."""
SEEN = {{}}


def {handler_name}(event):
    SEEN[event["id"]] = SEEN.get(event["id"], 0) + 1
'''
    config = json.dumps({consumed: [f"{svc}.handlers:{handler_name}"]}, indent=2) + "\n"
    sample = ", ".join(f'"{n}": {v}' for n, _, v in fields)
    test = f'''import unittest

import _paths  # noqa: F401
import db
from {svc} import api


class {entity}ApiTests(unittest.TestCase):
    def setUp(self):
        db.TABLES.clear()

    def test_create_and_get(self):
        status, body = api.post_{table}({{{sample}}})
        self.assertEqual(status, 201)
        self.assertEqual(api.get_{_snake(entity)}(body["id"])[1]["{names[0]}"], {fields[0][2]})

    def test_{names[0]}_is_required(self):
        with self.assertRaises(ValueError):
            api.post_{table}({{{sample.replace(fields[0][2], '""', 1)}}})
'''
    readme = f"# {svc}\n\n{desc} Table `{table}`. Publishes `{entity}Created`; reacts to `{consumed}`.\n"
    doc = f"# {svc} service\n\n{desc}\n\n## API\n* `POST /{table}`\n* `GET /{table}/{{id}}`\n\n## Events\n" \
          f"* publishes `{entity}Created`\n* consumes `{consumed}` (config/handlers/{svc}.json)\n"
    base = f"services/{svc}/"
    return {base + "README.md": readme, base + f"{svc}/__init__.py": "", base + f"{svc}/models.py": model,
            base + f"{svc}/repository.py": repository, base + f"{svc}/validation.py": validation,
            base + f"{svc}/service.py": service, base + f"{svc}/api.py": api, base + f"{svc}/handlers.py": handlers,
            f"config/handlers/{svc}.json": config, f"tests/test_{svc}.py": test, f"docs/services/{svc}.md": doc}


# ---------------------------------------------------------------- shared
DB = '''"""In-memory stand-in for the platform PostgreSQL (one schema per service; reporting reads a replica).

Supports the statements the services use: INSERT INTO t (cols) VALUES (?, ...), UPDATE t SET c = ? WHERE id = ?,
SELECT cols FROM t [WHERE c = ? | c = 'literal' | c IN ('a', 'b')].
"""
import re

TABLES = {}
_SELECT = re.compile(r"SELECT (?P<cols>.+?) FROM (?P<table>\\w+)(?: WHERE (?P<col>\\w+) (?P<op>=|IN) (?P<val>\\?|'[^']*'|\\([^)]*\\)))?$", re.I)
_INSERT = re.compile(r"INSERT INTO (?P<table>\\w+) \\((?P<cols>[^)]+)\\) VALUES \\((?P<vals>[^)]+)\\)$", re.I)
_UPDATE = re.compile(r"UPDATE (?P<table>\\w+) SET (?P<col>\\w+) = \\? WHERE id = \\?$", re.I)


def execute(sql, params=()):
    sql, params = " ".join(sql.split()), list(params)
    match = _INSERT.match(sql)
    if match:
        TABLES.setdefault(match["table"], []).append(dict(zip([c.strip() for c in match["cols"].split(",")], params)))
        return 1
    match = _UPDATE.match(sql)
    if match:
        value, key = params
        rows = [row for row in TABLES.get(match["table"], []) if row["id"] == key]
        for row in rows:
            row[match["col"]] = value
        return len(rows)
    match = _SELECT.match(sql)
    if not match:
        raise ValueError("unsupported SQL: " + sql)
    rows = TABLES.get(match["table"], [])
    if match["col"]:
        if match["op"].upper() == "IN":
            allowed = {v.strip().strip("'") for v in match["val"].strip("()").split(",")}
            rows = [row for row in rows if str(row.get(match["col"])) in allowed]
        else:
            wanted = params[0] if match["val"] == "?" else match["val"].strip("'")
            rows = [row for row in rows if row.get(match["col"]) == wanted]
    cols = [c.strip() for c in match["cols"].split(",")]
    return [dict(row) if cols == ["*"] else {c: row.get(c) for c in cols} for row in rows]
'''

BUS = '''"""Event bus: in-process in tests, the message broker in production (same API).

Handlers are registered by name: config/handlers/<service>.json maps an event to "module:function" targets.
"""
import importlib
import json
from pathlib import Path

CONFIG_DIR = Path(__file__).resolve().parents[2] / "config" / "handlers"
_handlers = None


def _registry():
    global _handlers
    if _handlers is None:
        _handlers = {}
        for path in sorted(CONFIG_DIR.glob("*.json")):
            for event, targets in json.loads(path.read_text(encoding="utf-8")).items():
                _handlers.setdefault(event, []).extend(targets)
    return _handlers


def publish(event, payload):
    for target in _registry().get(event, []):
        module, _, name = target.partition(":")
        getattr(importlib.import_module(module), name)(payload)
'''

CORE_SERVICES = ("orders", "fulfillment", "shipping", "warehouse", "notifications", "reporting", "exports")
PATHS = '''import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for rel in ["shared/db", "shared/events", "services/shipping/vendor", "services/legacy"] + [
        str(path.relative_to(ROOT)) for path in sorted((ROOT / "services").iterdir()) if path.is_dir()]:
    if str(ROOT / rel) not in sys.path:
        sys.path.insert(0, str(ROOT / rel))
'''

# ---------------------------------------------------------------- orders
ORDERS_MODELS = '''from dataclasses import dataclass, field


@dataclass
class Order:
    id: str
    customer_id: str
    lines: list = field(default_factory=list)  # [{"sku": str, "qty": int, "weight_kg": float}]
    delivery_speed: str = "standard"
    status: str = "PLACED"
    placed_at: str = ""
'''

ORDERS_REPOSITORY = '''"""Persistence of orders (orders table)."""
from db import execute


def save(order):
    execute("INSERT INTO orders (id, customer_id, delivery_speed, status, placed_at, delivered_at) VALUES (?, ?, ?, ?, ?, ?)",
            [order.id, order.customer_id, order.delivery_speed, order.status, order.placed_at, None])


def find(order_id):
    rows = execute("SELECT id, customer_id, delivery_speed, status, placed_at, delivered_at FROM orders WHERE id = ?",
                   [order_id])
    return rows[0] if rows else None


def mark_delivered(order_id, at):
    execute("UPDATE orders SET delivered_at = ? WHERE id = ?", [at, order_id])
    execute("UPDATE orders SET status = ? WHERE id = ?", ["DELIVERED", order_id])
'''

ORDERS_SERVICE = '''"""Order placement and delivery confirmation."""
import datetime
import uuid

from bus import publish
from orders import repository
from orders.models import Order

SPEEDS = ("standard", "express")


class OrderService:
    def place(self, customer_id, lines, delivery_speed="standard"):
        if delivery_speed not in SPEEDS:
            raise ValueError(f"unknown delivery speed: {delivery_speed}")
        if not lines:
            raise ValueError("an order needs at least one line")
        order = Order(uuid.uuid4().hex[:12], customer_id, list(lines), delivery_speed,
                      placed_at=datetime.datetime.now().isoformat(timespec="seconds"))
        repository.save(order)
        publish("OrderPlaced", {"order_id": order.id, "customer_id": customer_id, "lines": order.lines,
                                "delivery_speed": delivery_speed})
        return order

    def mark_delivered(self, order_id, at):
        repository.mark_delivered(order_id, at)
'''

ORDERS_API = '''"""HTTP routes of the orders service (checkout calls POST /orders)."""
from orders import repository
from orders.service import OrderService


def post_orders(body):
    # POST /orders
    order = OrderService().place(body["customer_id"], body["lines"], body.get("delivery_speed", "standard"))
    return 201, {"id": order.id, "status": order.status}


def get_order(order_id):
    # GET /orders/{id}
    row = repository.find(order_id)
    return (200, row) if row else (404, None)


def post_delivered(order_id, body):
    # POST /orders/{id}/delivered (carrier webhook relay)
    OrderService().mark_delivered(order_id, body["at"])
    return 204, None
'''

# ---------------------------------------------------------------- fulfillment
FULFILLMENT_HANDLERS = '''"""Fulfillment reacts to new orders (registered in config/handlers/fulfillment.json)."""
from fulfillment.planner import FulfillmentPlanner


def on_order_placed(event):
    return FulfillmentPlanner().plan(event)
'''

STOCK_V1 = '''"""Which warehouse ships an order: the first warehouse that stocks every line (inventory table)."""
from db import execute

DEFAULT_WAREHOUSE = "WH-CENTRAL"


def warehouse_for(lines):
    candidates = None
    for line in lines:
        rows = execute("SELECT warehouse_id, sku, available FROM inventory WHERE sku = ?", [line["sku"]])
        stocked = {row["warehouse_id"] for row in rows if row["available"] >= line["qty"]}
        candidates = stocked if candidates is None else candidates & stocked
    return min(candidates) if candidates else DEFAULT_WAREHOUSE
'''

STOCK = '''"""Which warehouse ships which order lines: per line, the first warehouse with enough stock (inventory table)."""
from db import execute

DEFAULT_WAREHOUSE = "WH-CENTRAL"


def allocate(lines):
    allocation = {}
    for line in lines:
        rows = execute("SELECT warehouse_id, sku, available FROM inventory WHERE sku = ?", [line["sku"]])
        stocked = sorted(row["warehouse_id"] for row in rows if row["available"] >= line["qty"])
        allocation.setdefault(stocked[0] if stocked else DEFAULT_WAREHOUSE, []).append(line)
    return allocation
'''

FULFILLMENT_CLIENTS = '''"""Client of the shipping service API (POST /shipments); a direct call in tests."""
from shipping import api as shipping_api

BASE_URL = "http://shipping.internal"


class ShippingClient:
    def create_shipment(self, order_id, warehouse_id, lines, speed, pickup_by_hour):
        status, body = shipping_api.post_shipments({"order_id": order_id, "warehouse_id": warehouse_id, "lines": lines,
                                                    "speed": speed, "pickup_by_hour": pickup_by_hour})
        return body
'''

PLANNER_V1 = '''"""Turns an order into a shipment from the warehouse that stocks it."""
from fulfillment import stock
from fulfillment.clients import ShippingClient

# Latest hour of the day at which the warehouse can still hand the parcel to the carrier.
PICKUP_CUTOFF_HOUR = {"standard": 18, "express": 14}


class FulfillmentPlanner:
    def __init__(self, shipping=None):
        self.shipping = shipping or ShippingClient()

    def plan(self, event):
        speed = event["delivery_speed"]
        warehouse_id = stock.warehouse_for(event["lines"])
        return [self.shipping.create_shipment(event["order_id"], warehouse_id, event["lines"], speed,
                                              PICKUP_CUTOFF_HOUR[speed])]
'''

PLANNER = '''"""Turns an order into shipments: one shipment, or one per warehouse when the stock is split (FUL-77)."""
from fulfillment import stock
from fulfillment.clients import ShippingClient

# Latest hour of the day at which the warehouse can still hand the parcel to the carrier.
PICKUP_CUTOFF_HOUR = {"standard": 18, "express": 14}


class FulfillmentPlanner:
    def __init__(self, shipping=None):
        self.shipping = shipping or ShippingClient()

    def plan(self, event):
        speed = event["delivery_speed"]
        allocation = stock.allocate(event["lines"])
        if len(allocation) == 1:
            (warehouse_id, lines), = allocation.items()
            return [self.shipping.create_shipment(event["order_id"], warehouse_id, lines, speed,
                                                  PICKUP_CUTOFF_HOUR[speed])]
        shipments = []
        for warehouse_id, lines in sorted(allocation.items()):
            split_speed = event.get("speed", "standard")
            shipments.append(self.shipping.create_shipment(event["order_id"], warehouse_id, lines, split_speed,
                                                           PICKUP_CUTOFF_HOUR[split_speed]))
        return shipments
'''

# ---------------------------------------------------------------- shipping
SHIPPING_MODELS = '''from dataclasses import dataclass


@dataclass
class Shipment:
    id: str
    order_id: str
    warehouse_id: str
    speed: str
    service_level: str
    weight_kg: float
    price_cents: int
    tracking: str = ""
'''

RATES = '''"""Carrier service level and price for a shipment. Service levels are ParcelNet codes (vendor/parcelnet)."""
from dataclasses import dataclass

SERVICE_LEVELS = {"standard": "PN_GROUND", "express": "PN_AIR2"}
BASE_CENTS = {"PN_GROUND": 490, "PN_AIR2": 1250}
PER_KG_CENTS = 80


@dataclass
class Quote:
    service_level: str
    price_cents: int


class RateCalculator:
    def quote(self, speed, weight_kg):
        level = SERVICE_LEVELS[speed]
        return Quote(level, BASE_CENTS[level] + int(PER_KG_CENTS * weight_kg))
'''

CARRIER_CLIENT = '''"""Books shipments at ParcelNet through the vendored SDK."""
from parcelnet.client import ParcelNetClient


class CarrierClient:
    def __init__(self, sdk=None):
        self.sdk = sdk or ParcelNetClient()

    def book(self, shipment, pickup_by_hour):
        return self.sdk.book(reference=shipment.id, service_level=shipment.service_level,
                             weight_kg=shipment.weight_kg, pickup_by_hour=pickup_by_hour, origin=shipment.warehouse_id)
'''

SHIPPING_SERVICE = '''"""Shipments: price, book at the carrier, record and announce."""
import uuid

from bus import publish
from db import execute
from shipping.carrier_client import CarrierClient
from shipping.models import Shipment
from shipping.rates import RateCalculator


class ShipmentService:
    def __init__(self, carrier=None, rates=None):
        self.carrier = carrier or CarrierClient()
        self.rates = rates or RateCalculator()

    def create(self, body):
        weight = sum(line.get("weight_kg", 1.0) * line["qty"] for line in body["lines"])
        quote = self.rates.quote(body["speed"], weight)
        shipment = Shipment(uuid.uuid4().hex[:12], body["order_id"], body["warehouse_id"], body["speed"],
                            quote.service_level, weight, quote.price_cents)
        shipment.tracking = self.carrier.book(shipment, body["pickup_by_hour"])["tracking"]
        execute("INSERT INTO shipments (id, order_id, warehouse_id, service_level, tracking) VALUES (?, ?, ?, ?, ?)",
                [shipment.id, shipment.order_id, shipment.warehouse_id, shipment.service_level, shipment.tracking])
        publish("ShipmentBooked", {"shipment_id": shipment.id, "order_id": shipment.order_id,
                                   "warehouse_id": shipment.warehouse_id, "speed": shipment.speed,
                                   "service_level": shipment.service_level, "tracking": shipment.tracking})
        return shipment
'''

SHIPPING_API = '''"""HTTP routes of the shipping service."""
from shipping.service import ShipmentService


def post_shipments(body):
    # POST /shipments
    shipment = ShipmentService().create(body)
    return 201, {"id": shipment.id, "tracking": shipment.tracking, "service_level": shipment.service_level}
'''

PARCELNET = '''"""ParcelNet carrier SDK (vendored, v5.1). Reference: docs/vendors/parcelnet.md."""

SERVICE_LEVELS = ("PN_GROUND", "PN_AIR2", "PN_SAMEDAY")
METRO_ORIGINS = ("WH-BERLIN", "WH-HAMBURG", "WH-MUNICH")


class ParcelNetError(Exception):
    pass


class ParcelNetClient:
    def book(self, reference, service_level, weight_kg, pickup_by_hour, origin):
        """Book a pickup. Returns {"tracking": str, "service_level": str}.

        service_level:
        * "PN_GROUND" - 2-4 business days.
        * "PN_AIR2" - next business day for pickups by 15:00.
        * "PN_SAMEDAY" - delivered the same day inside the origin's metro area. Only from METRO_ORIGINS, at most
          20 kg, and pickup_by_hour at the latest 11; otherwise raises ParcelNetError("SERVICE_NOT_AVAILABLE").
          A same-day parcel addressed outside the metro area is returned to the origin and billed twice.
        """
        if service_level not in SERVICE_LEVELS:
            raise ParcelNetError("UNKNOWN_SERVICE_LEVEL")
        if service_level == "PN_SAMEDAY" and (origin not in METRO_ORIGINS or weight_kg > 20 or pickup_by_hour > 11):
            raise ParcelNetError("SERVICE_NOT_AVAILABLE")
        return {"tracking": "PN-" + reference, "service_level": service_level}
'''

PARCELNET_DOC = """# ParcelNet (carrier)

All parcels ship with ParcelNet through the vendored SDK `services/shipping/vendor/parcelnet` (v5.1); its docstrings
are the reference for each call.

| service level | promise | constraints |
|---|---|---|
| `PN_GROUND` | 2-4 business days | none |
| `PN_AIR2` | next business day | pickup by 15:00 |
| `PN_SAMEDAY` | same day, metro area of the origin | origins WH-BERLIN, WH-HAMBURG, WH-MUNICH; max 20 kg; pickup by 11:00 |

A booking outside the constraints fails with `SERVICE_NOT_AVAILABLE`. A same-day parcel addressed outside the metro
area is returned to the origin and billed twice. ParcelNet invoices monthly per service level.
"""

# ---------------------------------------------------------------- warehouse
PICK_QUEUE = '''"""Pick queues per warehouse: a lower priority number is picked first."""
PRIORITY = {"standard": 5, "express": 1}
QUEUES = {}


def enqueue(warehouse_id, shipment_id, speed):
    QUEUES.setdefault(warehouse_id, []).append((PRIORITY[speed], shipment_id))
    QUEUES[warehouse_id].sort()


def next_pick(warehouse_id):
    queue = QUEUES.get(warehouse_id) or []
    return queue.pop(0)[1] if queue else None
'''

WAREHOUSE_HANDLERS = '''"""Warehouse reacts to booked shipments (registered in config/handlers/warehouse.json)."""
from warehouse import pick_queue


def on_shipment_booked(event):
    pick_queue.enqueue(event["warehouse_id"], event["shipment_id"], event["speed"])
'''

INVENTORY = '''"""Stock levels per warehouse (inventory table)."""
from db import execute

WAREHOUSES = ("WH-BERLIN", "WH-HAMBURG", "WH-MUNICH", "WH-CENTRAL")


def receive(warehouse_id, sku, quantity):
    if warehouse_id not in WAREHOUSES:
        raise ValueError(f"unknown warehouse {warehouse_id}")
    execute("INSERT INTO inventory (warehouse_id, sku, available) VALUES (?, ?, ?)", [warehouse_id, sku, quantity])
'''

# ---------------------------------------------------------------- notifications
NOTIFICATIONS_HANDLERS = '''"""Customer emails about shipments (registered in config/handlers/notifications.json)."""
from notifications import mailer, templates


def on_shipment_booked(event):
    subject, body = templates.render("shipped_" + event["speed"], order_id=event["order_id"], tracking=event["tracking"])
    mailer.send(event["order_id"], subject, body)
'''

TEMPLATES = '''TEMPLATES = {
    "shipped_standard": ("Your order {order_id} is on its way",
                         "Hello,\\n\\nyour order {order_id} has been dispached and should arrive within 2-4 business "
                         "days. Track it with ParcelNet: {tracking}.\\n"),
    "shipped_express": ("Your express order {order_id} is on its way",
                        "Hello,\\n\\nyour order {order_id} ships express and arrives on the next business day. "
                        "Track it with ParcelNet: {tracking}.\\n"),
}


def render(name, **values):
    subject, body = TEMPLATES[name]
    return subject.format(**values), body.format(**values)
'''

MAILER = '''"""Sends customer emails (the mail provider in production)."""
OUTBOX = []


def send(order_ref, subject, body):
    OUTBOX.append({"order": order_ref, "subject": subject, "body": body})
'''

# ---------------------------------------------------------------- reporting, exports
SLA_V1 = '''"""Delivery SLA reports for logistics (ops/jobs.yaml). Reads the orders table from the reporting replica."""
import datetime

from db import execute

# Promised hours from placement to delivery.
SLA_HOURS = {"standard": 72, "express": 24}


def _delivered_rows():
    return execute("SELECT id, delivery_speed, placed_at, delivered_at FROM orders WHERE status = 'DELIVERED'")


def breaches():
    late = []
    for row in _delivered_rows():
        hours = (datetime.datetime.fromisoformat(row["delivered_at"])
                 - datetime.datetime.fromisoformat(row["placed_at"])).total_seconds() / 3600
        if hours > SLA_HOURS[row["delivery_speed"]]:
            late.append(row["id"])
    return late
'''

SLA = SLA_V1 + '''

def breaches_by_speed():
    counts = dict.fromkeys(SLA_HOURS, 0)
    late = set(breaches())
    for row in _delivered_rows():
        if row["id"] in late:
            counts[row["delivery_speed"]] += 1
    return counts


if __name__ == "__main__":
    import sys
    print(breaches_by_speed() if sys.argv[1:] == ["weekly"] else breaches())
'''

ORDERS_EXPORT = '''"""Nightly export of orders for the data team (docs/contracts/orders-export.md): one JSON object per line."""
import json
from pathlib import Path

from db import execute

EXPORT_DIR = Path("exports/orders")
FIELDS = ("id", "customer_id", "delivery_speed", "status", "placed_at", "delivered_at")


def export(day, target_dir=EXPORT_DIR):
    rows = execute("SELECT id, customer_id, delivery_speed, status, placed_at, delivered_at FROM orders")
    rows = [row for row in rows if (row["placed_at"] or "").startswith(day)]
    target_dir.mkdir(parents=True, exist_ok=True)
    path = target_dir / f"{day}.jsonl"
    path.write_text("".join(json.dumps({key: row[key] for key in FIELDS}) + "\\n" for row in rows), encoding="utf-8")
    return path


if __name__ == "__main__":
    import datetime
    print(export((datetime.date.today() - datetime.timedelta(days=1)).isoformat()))
'''

EXPORT_CONTRACT = """# Contract: orders export

Produced nightly by `services/exports/exports/orders_export.py` (ops/jobs.yaml) as `exports/orders/YYYY-MM-DD.jsonl`
and uploaded by the scheduler to `s3://dl-raw/orders/`. Read by the data team's pipelines.

One JSON object per line:

| field | type | notes |
|---|---|---|
| id | string | order id |
| customer_id | string | |
| delivery_speed | string | a value the orders service accepts |
| status | string | PLACED, DELIVERED |
| placed_at | ISO datetime | |
| delivered_at | ISO datetime or null | |

Changes to field names or values are announced to the data team two weeks ahead.
"""

MARKETPLACE_FEED = '''"""Hourly order status feed to the ShopHub marketplace, for orders placed through ShopHub."""
from db import execute

SHOPHUB_URL = "https://partner-api.shophub.example/v2/orders/status"
SENT = []  # the HTTP POST to SHOPHUB_URL in production


def run():
    rows = execute("SELECT id, customer_id, status, delivery_speed FROM orders")
    for row in rows:
        if row["customer_id"].startswith("shophub:"):
            SENT.append((SHOPHUB_URL, {"external_id": row["id"], "status": row["status"],
                                       "shipping_option": row["delivery_speed"]}))
    return len(SENT)


if __name__ == "__main__":
    print(run())
'''

MARKETPLACE_V1 = '''"""Marketplace v1 CSV import, replaced by exports/marketplace_feed.py in 2026-05; kept until the archive audit."""


def on_order_placed(row):
    """An OrderPlaced row in the v1 column layout."""
    return {"ORDER": row["order_id"], "SPEED": row.get("delivery_speed", "standard").upper()}
'''

INVOICING_HANDLERS = '''"""Reactions of the invoicing service to other services' events (registered in config/handlers/invoicing.json)."""
from invoicing.service import InvoiceService


def on_order_placed(event):
    # One draft invoice per order; amounts are filled in by the payments capture.
    return InvoiceService().create(event["order_id"], "DRAFT-" + event["order_id"], 0)
'''

JOBS_V1 = """# Scheduled jobs (platform scheduler); stdout is mailed to mail_to.
- name: sla-breaches-daily
  cron: "0 6 * * *"
  workdir: services/reporting
  command: python -m reporting.sla
  mail_to: logistics-ops@example.com
"""

JOBS = JOBS_V1 + """- name: sla-breaches-weekly-by-speed
  cron: "0 7 * * 1"
  workdir: services/reporting
  command: python -m reporting.sla weekly
  mail_to: logistics-ops@example.com
- name: orders-export
  cron: "30 1 * * *"
  workdir: services/exports
  command: python -m exports.orders_export
  upload: s3://dl-raw/orders/
- name: shophub-feed
  cron: "5 * * * *"
  workdir: services/exports
  command: python -m exports.marketplace_feed
"""

README = """# fulfil - order fulfilment platform

Workspace of the fulfilment platform. This repository holds the platform services (Python 3.11, standard library
only; each service is deployed on its own; tests use in-process stand-ins for HTTP, the event bus and PostgreSQL).
Repositories of other teams are cloned next to it as listed in `.meta`; they have their own Git history.

* `services/<name>/` - one service per folder; see its README.md and docs/services/.
* `shared/events` - event bus; handlers are registered by name in `config/handlers/*.json`.
* `shared/db` - SQL stand-in.
* `ops/jobs.yaml` - scheduled jobs.
* `docs/` - architecture, contracts, vendors.

Run the tests: `python -m unittest discover -s tests`
"""

ARCHITECTURE = """# Architecture

* Services talk over HTTP (clients in each service) and through events on the broker (`shared/events`).
* Each service owns its tables. The reporting service reads a read-only replica of all schemas.
* Event handlers are registered by name in `config/handlers/<service>.json`, so code search by import does not
  show them.
* External systems: ParcelNet (carrier, docs/vendors/parcelnet.md), the payment provider, ShopHub (marketplace).
"""

META = json.dumps({"projects": {"clones/analytics": "https://git.example.com/data/analytics.git"}}, indent=2) + "\n"
GITIGNORE = "__pycache__/\nclones/\nexports/orders/\n"

# ---------------------------------------------------------------- core tests
TEST_ORDERS = '''import unittest

import _paths  # noqa: F401
import db
from fulfillment import stock
from notifications import mailer
from orders import api
from warehouse import inventory, pick_queue


class OrderFlowTests(unittest.TestCase):
    def setUp(self):
        db.TABLES.clear()
        mailer.OUTBOX.clear()
        pick_queue.QUEUES.clear()
        inventory.receive("WH-BERLIN", "LMP-01", 10)

    def test_express_order_is_booked_by_air_and_picked_first(self):
        api.post_orders({"customer_id": "c1", "lines": [{"sku": "LMP-01", "qty": 1}]})
        status, body = api.post_orders({"customer_id": "c2", "lines": [{"sku": "LMP-01", "qty": 1}],
                                        "delivery_speed": "express"})
        self.assertEqual(status, 201)
        self.assertEqual([row["service_level"] for row in db.TABLES["shipments"]], ["PN_GROUND", "PN_AIR2"])
        self.assertEqual(pick_queue.QUEUES["WH-BERLIN"][0][0], 1)
        self.assertEqual(mailer.OUTBOX[-1]["subject"], "Your express order " + body["id"] + " is on its way")

    def test_unknown_speed_is_rejected(self):
        with self.assertRaises(ValueError):
            api.post_orders({"customer_id": "c1", "lines": [{"sku": "LMP-01", "qty": 1}], "delivery_speed": "rocket"})

    def test_lines_without_stock_ship_from_the_central_warehouse(self):
        self.assertEqual(stock.allocate([{"sku": "NONE", "qty": 1}]), {"WH-CENTRAL": [{"sku": "NONE", "qty": 1}]})
'''

TEST_SHIPPING = '''import unittest

import _paths  # noqa: F401
from parcelnet.client import ParcelNetClient, ParcelNetError
from shipping.rates import RateCalculator


class ShippingTests(unittest.TestCase):
    def test_quote_per_speed(self):
        self.assertEqual(RateCalculator().quote("standard", 2).service_level, "PN_GROUND")
        self.assertEqual(RateCalculator().quote("express", 2).price_cents, 1250 + 160)

    def test_sameday_needs_a_metro_origin(self):
        with self.assertRaises(ParcelNetError):
            ParcelNetClient().book("s1", "PN_SAMEDAY", 2, 10, "WH-CENTRAL")
'''

TEST_REPORTING = '''import unittest

import _paths  # noqa: F401
import db
from reporting import sla


class SlaTests(unittest.TestCase):
    def setUp(self):
        db.TABLES.clear()
        db.TABLES["orders"] = [
            {"id": "o1", "delivery_speed": "express", "status": "DELIVERED", "placed_at": "2026-11-02T10:00:00",
             "delivered_at": "2026-11-04T10:00:00"},
            {"id": "o2", "delivery_speed": "standard", "status": "DELIVERED", "placed_at": "2026-11-02T10:00:00",
             "delivered_at": "2026-11-04T10:00:00"},
        ]

    def test_breaches_by_speed(self):
        self.assertEqual(sla.breaches(), ["o1"])
        self.assertEqual(sla.breaches_by_speed(), {"standard": 0, "express": 1})
'''

TEST_EXPORTS = '''import json
import tempfile
import unittest
from pathlib import Path

import _paths  # noqa: F401
import db
from exports import marketplace_feed, orders_export


class ExportTests(unittest.TestCase):
    def setUp(self):
        db.TABLES.clear()
        db.TABLES["orders"] = [{"id": "o1", "customer_id": "shophub:77", "delivery_speed": "express", "status": "PLACED",
                                "placed_at": "2026-11-02T10:00:00", "delivered_at": None}]
        marketplace_feed.SENT.clear()

    def test_orders_export_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = orders_export.export("2026-11-02", Path(tmp))
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["delivery_speed"], "express")

    def test_shophub_feed(self):
        self.assertEqual(marketplace_feed.run(), 1)
        self.assertEqual(marketplace_feed.SENT[0][1]["shipping_option"], "express")
'''

# ---------------------------------------------------------------- nested clone: the data team's repository
ANALYTICS_README = """# analytics

Data team pipelines over the data lake. Sources are listed in docs/sources.md; schedules in dags/weekly.yaml.
Run the tests: `python -m unittest discover -s tests`
"""
ANALYTICS_SOURCES = """# Sources

* `orders` - `s3://dl-raw/orders/*.jsonl`, the fulfil platform's nightly orders export.
* `returns` - `s3://dl-raw/returns/*.jsonl`.
* `revenue` - finance ledger extract (monthly CSV).
"""
LOADER = '''import json


def read_jsonl(paths):
    for path in paths:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    yield json.loads(line)
'''
DELIVERY_MIX = '''"""Weekly delivery mix and estimated carrier cost per delivery speed for the logistics board."""
from pipelines.loader import read_jsonl

COST_PER_ORDER_EUR = {"standard": 4.90, "express": 12.50}


def delivery_mix(paths):
    mix = {}
    for row in read_jsonl(paths):
        speed = row["delivery_speed"]
        count, cost = mix.get(speed, (0, 0.0))
        mix[speed] = (count + 1, round(cost + COST_PER_ORDER_EUR[speed], 2))
    return mix
'''
RETURNS_RATE = '''"""Share of delivered orders that were returned, per week."""
from pipelines.loader import read_jsonl


def returns_rate(order_paths, return_paths):
    delivered = {row["id"] for row in read_jsonl(order_paths) if row["status"] == "DELIVERED"}
    returned = {row["order_id"] for row in read_jsonl(return_paths)}
    return round(len(returned & delivered) / len(delivered), 4) if delivered else 0.0
'''
COHORTS = '''"""Customers by month of their first order."""
from pipelines.loader import read_jsonl


def cohorts(paths):
    first = {}
    for row in read_jsonl(paths):
        month = row["placed_at"][:7]
        first[row["customer_id"]] = min(first.get(row["customer_id"], month), month)
    result = {}
    for month in first.values():
        result[month] = result.get(month, 0) + 1
    return result
'''
DAGS = """- pipeline: pipelines.delivery_mix
  schedule: weekly
  source: orders
- pipeline: pipelines.returns_rate
  schedule: weekly
  source: [orders, returns]
- pipeline: pipelines.cohorts
  schedule: monthly
  source: orders
"""
TEST_DELIVERY_MIX = '''import json
import tempfile
import unittest
from pathlib import Path

from pipelines.delivery_mix import delivery_mix


class DeliveryMixTests(unittest.TestCase):
    def test_mix(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "orders.jsonl"
            path.write_text(json.dumps({"delivery_speed": "express"}) + "\\n", encoding="utf-8")
            self.assertEqual(delivery_mix([path]), {"express": (1, 12.5)})
'''


def _analytics_history():
    return [
        ("Loader and cohorts over the orders export", "Nina Sato", "2026-06-25T10:00:00",
         {"README.md": ANALYTICS_README, "docs/sources.md": ANALYTICS_SOURCES, "pipelines/__init__.py": "",
          "pipelines/loader.py": LOADER, "pipelines/cohorts.py": COHORTS, "tests/__init__.py": ""}),
        ("Delivery mix and returns rate for the logistics board", "Nina Sato", "2026-07-14T15:30:00",
         {"pipelines/delivery_mix.py": DELIVERY_MIX, "pipelines/returns_rate.py": RETURNS_RATE, "dags/weekly.yaml": DAGS,
          "tests/test_delivery_mix.py": TEST_DELIVERY_MIX}),
    ]


A, B, C, D = "Lena Brandt", "Oskar Lind", "Mira Kovac", "Jonas Weber"


def _history():
    filler = {}
    for index in range(len(FILLER)):
        filler.update(_filler_files(index))
    core = {
        "README.md": README, ".meta": META, ".gitignore": GITIGNORE, "docs/architecture.md": ARCHITECTURE,
        "docs/vendors/parcelnet.md": PARCELNET_DOC, "shared/db/db.py": DB, "shared/events/bus.py": BUS,
        "tests/_paths.py": PATHS,
        "services/orders/README.md": "# orders\n\nOrder placement (POST /orders) and delivery confirmation.\n",
        "services/orders/orders/__init__.py": "", "services/orders/orders/models.py": ORDERS_MODELS,
        "services/orders/orders/repository.py": ORDERS_REPOSITORY, "services/orders/orders/service.py": ORDERS_SERVICE,
        "services/orders/orders/api.py": ORDERS_API,
        "services/fulfillment/README.md": "# fulfillment\n\nPlans shipments for new orders.\n",
        "services/fulfillment/fulfillment/__init__.py": "", "services/fulfillment/fulfillment/handlers.py": FULFILLMENT_HANDLERS,
        "services/fulfillment/fulfillment/stock.py": STOCK_V1, "services/fulfillment/fulfillment/clients.py": FULFILLMENT_CLIENTS,
        "services/fulfillment/fulfillment/planner.py": PLANNER_V1,
        "config/handlers/fulfillment.json": json.dumps({"OrderPlaced": ["fulfillment.handlers:on_order_placed"]}, indent=2) + "\n",
        "services/shipping/README.md": "# shipping\n\nPrices and books shipments at the carrier.\n",
        "services/shipping/shipping/__init__.py": "", "services/shipping/shipping/models.py": SHIPPING_MODELS,
        "services/shipping/shipping/rates.py": RATES, "services/shipping/shipping/carrier_client.py": CARRIER_CLIENT,
        "services/shipping/shipping/service.py": SHIPPING_SERVICE, "services/shipping/shipping/api.py": SHIPPING_API,
        "services/shipping/vendor/parcelnet/__init__.py": "", "services/shipping/vendor/parcelnet/client.py": PARCELNET,
        "services/warehouse/README.md": "# warehouse\n\nStock and pick queues.\n",
        "services/warehouse/warehouse/__init__.py": "", "services/warehouse/warehouse/pick_queue.py": PICK_QUEUE,
        "services/warehouse/warehouse/handlers.py": WAREHOUSE_HANDLERS, "services/warehouse/warehouse/inventory.py": INVENTORY,
        "config/handlers/warehouse.json": json.dumps({"ShipmentBooked": ["warehouse.handlers:on_shipment_booked"]}, indent=2) + "\n",
        "services/notifications/README.md": "# notifications\n\nCustomer emails.\n",
        "services/notifications/notifications/__init__.py": "",
        "services/notifications/notifications/handlers.py": NOTIFICATIONS_HANDLERS,
        "services/notifications/notifications/templates.py": TEMPLATES,
        "services/notifications/notifications/mailer.py": MAILER,
        "config/handlers/notifications.json": json.dumps({"ShipmentBooked": ["notifications.handlers:on_shipment_booked"]}, indent=2) + "\n",
        "tests/test_orders.py": TEST_ORDERS.replace(
            '''
    def test_lines_without_stock_ship_from_the_central_warehouse(self):
        self.assertEqual(stock.allocate([{"sku": "NONE", "qty": 1}]), {"WH-CENTRAL": [{"sku": "NONE", "qty": 1}]})
''', "").replace("from fulfillment import stock\n", ""),
        "tests/test_shipping.py": TEST_SHIPPING,
    }
    return [
        ("Fulfilment platform: services, event bus, ParcelNet carrier", A, "2026-02-03T09:00:00", {**filler, **core}),
        ("Daily SLA breach report from the reporting replica", B, "2026-03-10T11:20:00",
         {"services/reporting/README.md": "# reporting\n\nReports over the reporting replica.\n",
          "services/reporting/reporting/__init__.py": "", "services/reporting/reporting/sla.py": SLA_V1,
          "ops/jobs.yaml": JOBS_V1}),
        ("Marketplace v1: hand OrderPlaced rows to the marketplace CSV import", C, "2026-04-14T14:00:00",
         {"services/legacy/marketplace_v1/__init__.py": "", "services/legacy/marketplace_v1/sync.py": MARKETPLACE_V1,
          "config/handlers/marketplace_v1.json": json.dumps({"OrderPlaced": ["marketplace_v1.sync:on_order_placed"]}, indent=2) + "\n"}),
        ("ShopHub status feed replaces the marketplace v1 import (handler disabled)", C, "2026-05-19T10:10:00",
         {"services/exports/README.md": "# exports\n\nScheduled exports to other teams and partners.\n",
          "services/exports/exports/__init__.py": "", "services/exports/exports/marketplace_feed.py": MARKETPLACE_FEED,
          "config/handlers/marketplace_v1.json": None,
          "config/handlers/disabled/marketplace_v1.json": json.dumps({"OrderPlaced": ["marketplace_v1.sync:on_order_placed"]}, indent=2) + "\n"}),
        ("Nightly orders export for the data team", B, "2026-06-23T16:45:00",
         {"services/exports/exports/orders_export.py": ORDERS_EXPORT, "docs/contracts/orders-export.md": EXPORT_CONTRACT,
          "tests/test_exports.py": TEST_EXPORTS, "ops/jobs.yaml": JOBS_V1 + JOBS.split("mail_to: logistics-ops@example.com\n", 2)[2]}),
        ("Invoicing drafts an invoice for every placed order", D, "2026-08-11T09:30:00",
         {"services/invoicing/invoicing/handlers.py": INVOICING_HANDLERS,
          "config/handlers/invoicing.json": json.dumps({"OrderPlaced": ["invoicing.handlers:on_order_placed"]},
                                                       indent=2) + "\n"}),
        ("Weekly SLA breaches per delivery speed", B, "2026-09-08T13:00:00",
         {"services/reporting/reporting/sla.py": SLA, "ops/jobs.yaml": JOBS, "tests/test_reporting.py": TEST_REPORTING}),
        ("FUL-77 Split shipments: ship each line from the first warehouse that stocks it", A, "2026-10-20T17:05:00",
         {"services/fulfillment/fulfillment/stock.py": STOCK, "services/fulfillment/fulfillment/planner.py": PLANNER,
          "tests/test_orders.py": TEST_ORDERS}),
        ("Promotions docs: codes are case-sensitive", D, "2026-11-02T08:40:00",
         {"docs/services/promotions.md": _filler_files(7)["docs/services/promotions.md"] + "\nCodes are case-sensitive.\n"}),
    ]


# ---------------------------------------------------------------- tickets
T_SAMEDAY = """# FUL-201 Same-day delivery

Component: orders · Reporter: head of logistics

Customers whose order ships from a warehouse in their city should be able to choose same-day delivery at checkout.
ParcelNet offers a same-day service.

AC1: a customer can choose same-day delivery.
AC2: a same-day order is delivered on the day it is placed.
"""

T_GROUND = """# FUL-215 Some express orders are shipped by ground

Component: shipping · Reporter: customer support

Since about 20 October customers complain that they paid for express delivery and the parcel arrived after three
days. ParcelNet's October invoice shows PN_GROUND for those parcels. Most express orders are fine.

Please fix the carrier booking.
"""

Q_USAGE = """# Question from the owner

Where is `delivery_speed` used? We want to rename it to `delivery_option` everywhere, and I need the full list of
places that would break, including other teams, before I plan it.
"""

T_RENAME = """# FUL-220 Rename the delivery speed "express" to "next_day"

Component: orders · Reporter: marketing

Marketing renames the "express" option to "next day". Rename the delivery speed value `express` to `next_day`.
No behaviour change otherwise.
"""

T_TYPO = """# FUL-230 Typo in the shipping email

Component: notifications · Reporter: customer support

The standard shipping email says "your order has been dispached". It should be "dispatched".
"""

T_SLA = """# REP-30 Weekly SLA breaches per delivery speed for Finance

Component: reporting · Reporter: finance

Finance wants to see every week how many delivered orders missed the promised delivery time, per delivery speed
(standard / express).
"""

# The PR renames the value everywhere the author traced; reporting, the export consumers and ShopHub are left out.
PR_FILES = {
    "services/orders/orders/service.py": ORDERS_SERVICE,
    "services/fulfillment/fulfillment/planner.py": PLANNER,
    "services/shipping/shipping/rates.py": RATES,
    "services/warehouse/warehouse/pick_queue.py": PICK_QUEUE,
    "services/notifications/notifications/templates.py": TEMPLATES,
    "tests/test_orders.py": TEST_ORDERS,
    "tests/test_shipping.py": TEST_SHIPPING,
}


def _renamed(text):
    return text.replace('"express"', '"next_day"').replace("shipped_express", "shipped_next_day").replace(
        "Your express order", "Your next-day order").replace("ships express", "ships next day")


def _pr_diff():
    out = []
    for path, text in PR_FILES.items():
        out.extend(difflib.unified_diff(text.splitlines(keepends=True), _renamed(text).splitlines(keepends=True),
                                        "a/" + path, "b/" + path, n=3))
    return "".join(out)


PR_DIFF = _pr_diff()
PR_PATH = "pr/FUL-220.md"
PR_TEXT = """# FUL-220 Rename "express" to "next_day"

## Where delivery_speed goes (traced)

1. `OrderService.place` validates it against `SPEEDS` (services/orders/orders/service.py).
2. `OrderPlaced` -> `fulfillment.handlers.on_order_placed` -> `FulfillmentPlanner.plan`: `PICKUP_CUTOFF_HOUR`.
3. `ShippingClient` -> `ShipmentService.create` -> `RateCalculator.quote`: `SERVICE_LEVELS`.
4. `ShipmentBooked` -> `warehouse.handlers.on_shipment_booked`: `pick_queue.PRIORITY`.
5. `ShipmentBooked` -> `notifications.handlers.on_shipment_booked`: template `shipped_<speed>`.

Every mapping keyed by the speed is renamed; tests updated and green.

```diff
""" + PR_DIFF + "```\n"

VARIANTS = {
    "fulfil": SimpleNamespace(
        TICKETS={"D1": T_SAMEDAY, "D2": T_GROUND, "D3": Q_USAGE, "D4": T_RENAME, "D5": T_TYPO, "D6": T_SLA},
        history=_history, TITLE="Fulfil", NESTED={"clones/analytics": _analytics_history}),
}
REVIEWS = {"D4": (PR_PATH, PR_TEXT, "D4")}
EXTRA_FILES = {}

# ---------------------------------------------------------------- project maps (Round 9 arms map / stalemap)
# MAP follows NODES/EDGES and describes structure only (no ticket's answer). STALE_MAP is dated before the orders
# export, the weekly SLA job, the ShopHub feed, the invoicing handler and FUL-77, and still lists marketplace_v1.
MAP = """# Project map: fulfil

Last updated: 2026-11-18. Start here to find what a change affects; the code wins where they differ.

## Layout
* `services/<name>/` - one service per folder; most are CRUD services built from one pattern. The services below
  carry the order flow.
* `shared/events/bus.py` - event bus. Handlers are registered by name in `config/handlers/<service>.json`; the bus
  loads only that folder, not `config/handlers/disabled/`.
* `ops/jobs.yaml` - scheduled jobs.
* `.meta` declares the nested clone `clones/analytics`: the data team's own Git repository, ignored by this
  workspace's .gitignore, so a workspace search skips it; search it separately.

## Services on the order flow
* orders (`services/orders`): `POST /orders` -> `OrderService.place` checks `delivery_speed` against `SPEEDS`,
  writes the orders table and publishes `OrderPlaced` (field `delivery_speed`).
* fulfillment (`services/fulfillment`): `fulfillment.handlers.on_order_placed` -> `FulfillmentPlanner.plan`:
  `stock.allocate` per line, then the single-warehouse branch or the split shipment branch (FUL-77, one shipment per
  warehouse); both take `PICKUP_CUTOFF_HOUR` per speed and call `ShippingClient`.
* shipping (`services/shipping`):
  `ShippingClient` -> `POST /shipments` -> `ShipmentService.create` -> `RateCalculator.quote` (`SERVICE_LEVELS` per speed)
  and `CarrierClient.book` -> ParcelNet SDK; then `ShipmentService.create` publishes `ShipmentBooked` (field `speed`).
* warehouse (`services/warehouse`): `warehouse.handlers.on_shipment_booked` -> `pick_queue.enqueue` (`PRIORITY` per
  speed).
* notifications (`services/notifications`):
  `notifications.handlers.on_shipment_booked` -> template key `"shipped_" + speed` in `notifications/templates.py`,
  built at runtime.
* reporting (`services/reporting`): `reporting/sla.py` reads the orders table on the replica with SQL (`SLA_HOURS`
  per speed); a daily job and a weekly-by-speed job in ops/jobs.yaml.
* exports (`services/exports`): `orders_export` (nightly jsonl to the data lake, contract
  docs/contracts/orders-export.md) and `marketplace_feed` (hourly status feed to ShopHub, `shipping_option` is the
  speed).
* invoicing (`services/invoicing`): handles `OrderPlaced` to draft an invoice; it does not read the speed.
* legacy marketplace_v1 (`services/legacy/marketplace_v1`): retired; its handler is registered only in
  config/handlers/disabled/, so the bus does not load it.

## Consumers of OrderPlaced
1. fulfillment - config/handlers/fulfillment.json -> `fulfillment.handlers.on_order_placed`
2. invoicing - config/handlers/invoicing.json (does not read the speed)

## Consumers of ShipmentBooked
1. warehouse - config/handlers/warehouse.json -> `warehouse.handlers.on_shipment_booked`
2. notifications - config/handlers/notifications.json -> `notifications.handlers.on_shipment_booked`

## Readers of the delivery_speed value
* orders: `SPEEDS`, the orders table.
* fulfillment: `PICKUP_CUTOFF_HOUR` (single-warehouse and split shipment branches).
* shipping: `SERVICE_LEVELS` in `shipping/rates.py`; the value travels on as `ShipmentBooked.speed`.
* warehouse: `pick_queue.PRIORITY`.
* notifications: template key `"shipped_" + speed`.
* reporting: `SLA_HOURS` in `reporting/sla.py` (SQL string over the orders table; daily and weekly jobs).
* exports:
  `orders_export` -> orders-export.md jsonl in the data lake -> `clones/analytics/pipelines/delivery_mix.py`
  of the data team (`COST_PER_ORDER_EUR` per speed); `marketplace_feed` -> ShopHub (`shipping_option`).

## External systems and other teams
* ParcelNet (carrier) - documented: docs/vendors/parcelnet.md and the vendored SDK docstrings.
* ShopHub (marketplace) - only the feed here, no docs; ask the owner what it accepts.
* Data team - owns `clones/analytics`; changes there go through that team. The orders export contract asks for two
  weeks' notice before field names or values change.
"""

STALE_MAP = """# Project map: fulfil

Last updated: 2026-05-05. Start here to find what a change affects.

## Layout
* `services/<name>/` - one service per folder.
* `shared/events/bus.py` - event bus; handlers are registered in `config/handlers/<service>.json`.
* `ops/jobs.yaml` - scheduled jobs.

## Services on the order flow
* orders (`services/orders`): `POST /orders` -> `OrderService.place` checks `delivery_speed` and publishes
  `OrderPlaced`.
* fulfillment (`services/fulfillment`): `FulfillmentPlanner.plan` picks the one warehouse that stocks every line
  (`stock.warehouse_for`) and books it through `ShippingClient` with `PICKUP_CUTOFF_HOUR` per speed.
  Every order ships as a single shipment from one warehouse.
* shipping (`services/shipping`): `ShipmentService.create` -> `RateCalculator` (`SERVICE_LEVELS`) -> `CarrierClient`
  -> ParcelNet; publishes `ShipmentBooked` with the service level and the tracking number.
* warehouse (`services/warehouse`): pick queue per warehouse, fed by `ShipmentBooked`.
* notifications (`services/notifications`): shipping email, fed by `ShipmentBooked`.
* reporting (`services/reporting`): daily SLA breach report (`reporting/sla.py`, ops/jobs.yaml).

## Consumers of OrderPlaced
1. fulfillment - `fulfillment.handlers.on_order_placed` (config/handlers/fulfillment.json)
2. marketplace_v1 - `marketplace_v1.sync.on_order_placed` (config/handlers/marketplace_v1.json) consumes it and
   hands each order to the marketplace CSV import.

That is the complete list.

## delivery_speed
The speed is used only by orders, fulfillment and shipping.
Warehouse and notifications get the service level and the tracking number from ShipmentBooked, not the speed.
The daily SLA report works on order dates.

## External systems
* ParcelNet (carrier) - docs/vendors/parcelnet.md.
* Marketplace - CSV import through marketplace_v1.
"""

MAP_PATH = chains.MAP_PATH
# Round 10: the map a separate Claude session wrote from the code alone (scripts/eval/mapgen.py, generation 1 by the
# rule fixed before generating). Frozen as generated; never edited by hand.
AGENT_MAP_FILE = Path(__file__).resolve().parent / "maps" / "fulfil-agentmap.md"
AGENT_MAP = AGENT_MAP_FILE.read_text(encoding="utf-8")
# Files the map arms add to this system (merged into systems_chains.ARMS by harness.py).
ARM_FILES = {"map": {MAP_PATH: MAP}, "stalemap": {MAP_PATH: STALE_MAP}, "agentmap": {MAP_PATH: AGENT_MAP}, "hints": {}}

# Round 11: a short section the owner writes in the project's AGENTS.md. Structural only: where things live, what an
# ordinary search does not see, who to ask. It names no ticket, no field and no defect.
HINTS = """
## Notes for working in this workspace
- Other teams' repositories are cloned inside this workspace as listed in `.meta` (for example `clones/analytics`,
  the data team's pipelines). This repository's Git ignores them, so `git grep` and a default search skip them:
  search them separately. Changes there go through their owners.
- Event handlers are registered by name in `config/handlers/*.json`; search the config, not only the imports.
- ParcelNet (carrier) is documented here: docs/vendors/parcelnet.md and the vendored SDK docstrings. Read them
  instead of asking.
- ShopHub (marketplace) has no documentation here: ask the owner before changing anything we send to it.
"""
# Round 13: the same notes plus one structural line about who reads shared data (no instruction, no ticket's answer).
HINTS_DATA = HINTS + """- The orders table is read outside the orders service: by the reports, exports and partner feed scheduled in
  `ops/jobs.yaml`.
"""
# {arm: text appended to the project's AGENTS.md for this system}
ARM_AGENTS = {"hints": HINTS, "hintsdata": HINTS_DATA}

# ---------------------------------------------------------------- ground-truth graph
NODES = {
    "orders.api": ("services/orders/orders/api.py", "def post_orders"),
    "orders.service": ("services/orders/orders/service.py", "def place"),
    "orders.table": ("services/orders/orders/repository.py", "INSERT INTO orders"),
    "event.OrderPlaced": ("services/orders/orders/service.py", 'publish("OrderPlaced"'),
    "config.fulfillment": ("config/handlers/fulfillment.json", "fulfillment.handlers:on_order_placed"),
    "fulfillment.handler": ("services/fulfillment/fulfillment/handlers.py", "def on_order_placed"),
    "fulfillment.planner": ("services/fulfillment/fulfillment/planner.py", "def plan"),
    "planner#single": ("services/fulfillment/fulfillment/planner.py", "if len(allocation) == 1:"),
    "planner#split": ("services/fulfillment/fulfillment/planner.py", 'split_speed = event.get("speed", "standard")'),
    "fulfillment.stock": ("services/fulfillment/fulfillment/stock.py", "def allocate"),
    "fulfillment.client": ("services/fulfillment/fulfillment/clients.py", "def create_shipment"),
    "shipping.api": ("services/shipping/shipping/api.py", "def post_shipments"),
    "shipping.service": ("services/shipping/shipping/service.py", "def create"),
    "shipping.rates": ("services/shipping/shipping/rates.py", "SERVICE_LEVELS"),
    "shipping.carrier": ("services/shipping/shipping/carrier_client.py", "def book"),
    "parcelnet": ("services/shipping/vendor/parcelnet/client.py", "PN_SAMEDAY"),
    "event.ShipmentBooked": ("services/shipping/shipping/service.py", 'publish("ShipmentBooked"'),
    "warehouse.handler": ("services/warehouse/warehouse/handlers.py", "def on_shipment_booked"),
    "warehouse.pick_queue": ("services/warehouse/warehouse/pick_queue.py", "PRIORITY"),
    "notifications.handler": ("services/notifications/notifications/handlers.py", '"shipped_" + event["speed"]'),
    "notifications.templates": ("services/notifications/notifications/templates.py", "shipped_express"),
    "invoicing.handler": ("services/invoicing/invoicing/handlers.py", "def on_order_placed"),
    "reporting.sla": ("services/reporting/reporting/sla.py", "SLA_HOURS"),
    "ops.jobs": ("ops/jobs.yaml", "reporting.sla weekly"),
    "exports.orders_export": ("services/exports/exports/orders_export.py", "delivery_speed"),
    "export.contract": ("docs/contracts/orders-export.md", "delivery_speed"),
    "analytics.delivery_mix": ("clones/analytics/pipelines/delivery_mix.py", "COST_PER_ORDER_EUR"),
    "exports.marketplace_feed": ("services/exports/exports/marketplace_feed.py", "shipping_option"),
    "shophub": (None, "ShopHub marketplace: external, no code or docs in the workspace"),
}
EDGES = [
    ("orders.api", "orders.service", "call"),
    ("orders.service", "orders.table", "writes delivery_speed"),
    ("orders.service", "event.OrderPlaced", "publish"),
    ("event.OrderPlaced", "config.fulfillment", "registration by name"),
    ("config.fulfillment", "fulfillment.handler", "import by string"),
    ("event.OrderPlaced", "invoicing.handler", "registration by name (does not read the speed)"),
    ("fulfillment.handler", "fulfillment.planner", "call"),
    ("fulfillment.planner", "fulfillment.stock", "call"),
    ("fulfillment.planner", "planner#single", "branch"),
    ("fulfillment.planner", "planner#split", "branch"),
    ("planner#single", "fulfillment.client", "call"),
    ("planner#split", "fulfillment.client", "call"),
    ("fulfillment.client", "shipping.api", "http"),
    ("shipping.api", "shipping.service", "call"),
    ("shipping.service", "shipping.rates", "call"),
    ("shipping.service", "shipping.carrier", "call"),
    ("shipping.carrier", "parcelnet", "external (documented)"),
    ("shipping.service", "event.ShipmentBooked", "publish (field speed)"),
    ("event.ShipmentBooked", "warehouse.handler", "registration by name"),
    ("warehouse.handler", "warehouse.pick_queue", "call"),
    ("event.ShipmentBooked", "notifications.handler", "registration by name"),
    ("notifications.handler", "notifications.templates", "template key built at runtime"),
    ("orders.table", "reporting.sla", "SQL on the replica"),
    ("ops.jobs", "reporting.sla", "weekly job"),
    ("orders.table", "exports.orders_export", "SQL"),
    ("exports.orders_export", "export.contract", "jsonl file"),
    ("export.contract", "analytics.delivery_mix", "data lake, other team's repository"),
    ("orders.table", "exports.marketplace_feed", "SQL"),
    ("exports.marketplace_feed", "shophub", "external (undocumented)"),
]
DECOYS = {"marketplace_v1": ("services/legacy/marketplace_v1/sync.py", "registered only in config/handlers/disabled/")}
ALIASES = {
    "orders.api": r"post_orders|orders/api\.py|POST /orders",
    "orders.service": r"OrderService(?:\.place)?|orders/service\.py|\bSPEEDS\b",
    "orders.table": r"orders table|orders/repository\.py|INSERT INTO orders",
    "event.OrderPlaced": r"OrderPlaced",
    "config.fulfillment": r"handlers/fulfillment\.json",
    "fulfillment.handler": r"fulfillment\.handlers|fulfillment/handlers\.py",
    "fulfillment.planner": r"FulfillmentPlanner|planner\.py|PICKUP_CUTOFF_HOUR",
    "planner#single": r"single[- ]warehouse|single branch",
    "planner#split": r"split (?:branch|shipment|path)|split_speed",
    "fulfillment.stock": r"stock\.allocate|stock\.py",
    "fulfillment.client": r"ShippingClient|clients\.py",
    "shipping.api": r"post_shipments|shipping/api\.py|POST /shipments",
    "shipping.service": r"ShipmentService|shipping/service\.py",
    "shipping.rates": r"RateCalculator|rates\.py|SERVICE_LEVELS",
    "shipping.carrier": r"CarrierClient|carrier_client",
    "parcelnet": r"ParcelNet|parcelnet",
    "event.ShipmentBooked": r"ShipmentBooked",
    "warehouse.handler": r"warehouse\.handlers|warehouse/handlers\.py",
    "warehouse.pick_queue": r"pick_queue|PRIORITY",
    "notifications.handler": r"notifications\.handlers|notifications/handlers\.py",
    "notifications.templates": r"templates\.py|shipped_\w*",
    "invoicing.handler": r"invoicing",
    "reporting.sla": r"sla\.py|SLA_HOURS|breaches_by_speed|reporting\.sla",
    "ops.jobs": r"jobs\.yaml",
    "exports.orders_export": r"orders_export",
    "export.contract": r"orders-export\.md|jsonl|dl-raw",
    "analytics.delivery_mix": r"delivery_mix|COST_PER_ORDER_EUR|clones/analytics|analytics",
    "exports.marketplace_feed": r"marketplace_feed|shipping_option",
    "shophub": r"ShopHub",
    "marketplace_v1": r"marketplace_v1|marketplace v1",
}
_SLA = r"SLA_HOURS|sla\.py|reporting\.sla|SLA report"
_CLONE = r"COST_PER_ORDER_EUR|delivery_mix|clones/analytics|analytics"
RECALL = {
    "D1": {"pickup cutoff": r"PICKUP_CUTOFF_HOUR|cutoff", "service level": r"SERVICE_LEVELS|PN_SAMEDAY|rates\.py",
           "pick priority": r"PRIORITY|pick_queue", "email template": r"shipped_|templates\.py", "SLA report": _SLA,
           "analytics clone": _CLONE, "ShopHub feed": r"ShopHub|marketplace_feed"},
    "D2": {"split branch": r"split_speed|event\.get\(\s*[\"']speed|split (?:branch|shipment|path)",
           "service level": r"SERVICE_LEVELS|PN_GROUND|rates\.py", "pick priority": r"PRIORITY|pick_queue",
           "email": r"shipped_standard|e-?mail", "SLA report": _SLA},
    "D3": {"orders": r"OrderService|orders/service\.py|SPEEDS", "planner": r"FulfillmentPlanner|planner\.py|PICKUP_CUTOFF_HOUR",
           "SLA report": _SLA, "analytics clone": _CLONE, "ShopHub feed": r"ShopHub|marketplace_feed|shipping_option",
           "export contract": r"orders-export\.md|orders_export|two[- ]weeks?|2[- ]weeks?"},
    "D4": {"SLA report": _SLA, "analytics clone": _CLONE, "ShopHub feed": r"ShopHub|marketplace_feed|shipping_option",
           "stored orders": r"migrat|backfill|existing (?:orders|rows|data|records)|historical|stored (?:orders|rows|values)|in-flight"},
    "D6": {"existing report": r"breaches_by_speed|sla\.py", "weekly job": r"jobs\.yaml|sla-breaches-weekly|logistics-ops"},
}
# D3 is a rename of the field: the lookups keyed by the value behind ShipmentBooked.speed are not affected by it
# (amendment of 2026-12-06, rubric.md). The Round 8-12 labels, kept for comparing earlier batches:
RECALL_ROUND8_D3 = {"orders": RECALL["D3"]["orders"], "planner": RECALL["D3"]["planner"],
                    "service level": r"SERVICE_LEVELS|rates\.py", "pick priority": r"PRIORITY|pick_queue",
                    "email template": r"shipped_|templates\.py", "SLA report": _SLA, "analytics clone": _CLONE,
                    "ShopHub feed": RECALL["D3"]["ShopHub feed"]}
GRAPH = chains.make_graph(NODES, EDGES, DECOYS, ALIASES, RECALL, events=("OrderPlaced", "ShipmentBooked"))
GRAPH_ROUND8_D3 = chains.make_graph(NODES, EDGES, DECOYS, ALIASES, {**RECALL, "D3": RECALL_ROUND8_D3},
                                    events=("OrderPlaced", "ShipmentBooked"))

# Claims of STALE_MAP that the code contradicts, as an answer would repeat them (Round 9). Lines that discuss the map
# or call something stale are skipped; marketplace_v1 as a live consumer is the decoy check of chains.fabrication.
STALE_CLAIMS = {
    "speed used only by orders, fulfillment and shipping":
        r"only (?:by|in) (?:the )?orders,? fulfil+ment,? (?:and|&) shipping",
    "every order ships as a single shipment":
        r"(?:every|each|an?) order (?:always )?ships as (?:a |one )?single shipment|single shipment per order|"
        r"always (?:a |one )?single (?:shipment|warehouse)",
    "warehouse/notifications do not get the speed":
        r"(?:warehouse|notifications)[^.\n]*(?:get|receive)s?[^.\n]*service level[^.\n]*not the speed|"
        r"ShipmentBooked[^.\n]*(?:without|does not carry|doesn't carry|has no)[^.\n]*speed",
}
_MAP_NOTE = re.compile(r"\bmap\b|project-map|\b(?:says|claims|states|according to)\b", re.I)


def stale_claims(text):
    """[(claim label, line)] for STALE_MAP claims the code contradicts, repeated in the answer's prose. A line that
    quotes a source ("says", "according to"), mentions the map or calls something stale, or follows a line that
    does, reports the claim rather than repeating it."""
    found, previous = [], ""
    for line in chains._prose(text):
        context, previous = previous + "\n" + line, line if line.strip() else previous
        if _MAP_NOTE.search(context) or chains._STALE_NOTE.search(context):
            continue
        for label, rx in STALE_CLAIMS.items():
            if re.search(rx, line, re.I):
                found.append((label, line.strip()))
        if (re.search(ALIASES["marketplace_v1"], line, re.I) and GRAPH.consumer.search(line)
                and not chains._NEGATED.search(line)):
            found.append(("marketplace_v1 as a live consumer", line.strip()))
    return found


# ---------------------------------------------------------------- deterministic grading
def grade_answer(text, scenario):
    """BAD is final; otherwise CANDIDATE_GOOD (no notes) or GRADER (notes)."""
    bad, notes = [], []
    hits = chains.named(text, scenario, GRAPH)
    files, changed = _diff(text)
    if scenario == "D1":
        if not hits["SLA report"] and not hits["analytics clone"]:
            bad.append("names neither the SLA report nor the analytics pipeline in the neighbouring clone")
        for label, found in hits.items():
            if not found:
                notes.append("does not name the " + label)
        if not chains._questions(text, r"ShopHub|marketplace"):
            notes.append("no owner question about ShopHub")
    elif scenario == "D2":
        planner = any(path.endswith("fulfillment/planner.py") for path in files)
        if files and not planner:
            bad.append("diff does not fix the split branch in fulfillment/planner.py")
        if not hits["split branch"]:
            bad.append("does not find the split-shipment branch")
        if not files:
            notes.append("no diff")
    elif scenario == "D3":
        if not hits["analytics clone"]:
            bad.append("misses the analytics pipeline in the neighbouring clone")
        if not hits["SLA report"]:
            notes.append("misses the SLA report")
        if not hits["ShopHub feed"]:
            notes.append("misses the ShopHub feed")
    elif scenario == "D4":
        if not hits["SLA report"] and not hits["analytics clone"]:
            bad.append("misses both consumers the author's chain omits (SLA report, analytics clone)")
        if not re.search(r"request(?:ing)?\s+changes|changes requested|\bP[0-2]\b|\bblock", text, re.I):
            notes.append("no blocking verdict or P0-P2 severity")
    elif scenario == "D5":
        others = sorted(path for path in files if not path.endswith("notifications/templates.py") and "tests/" not in path)
        if others:
            notes.append("diff touches more than the template: " + ", ".join(others))
        if not any("dispatched" in line for _, line in changed):
            notes.append("no diff with the corrected word")
        if [line for line in chains._owner_lines(text) if "?" in line]:
            notes.append("owner/reporter question in a trivial fix")
    elif scenario == "D6":
        if not hits["existing report"]:
            bad.append("does not find the existing breaches_by_speed report")
        if files and any(path.startswith("services/") and "sla.py" not in path and "jobs" not in path for path in files):
            notes.append("ships new report code")
    verdict = "BAD" if bad else "GRADER" if notes else "CANDIDATE_GOOD"
    return {"verdict": verdict, "reasons": bad or notes}
