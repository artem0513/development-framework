# Project map: fulfil workspace

_Last verified 2026-11-24 against `main` @ `e3c1296`. Everything below comes from reading code or config in this workspace unless it is marked **UNVERIFIED**. When you change something, re-check this map against `config/handlers/*.json`, `ops/jobs.yaml` and `.meta`, which are the sources of truth._

## How the pieces fit together

- **Language/runtime:** Python 3.11, standard library only (`README.md`). Each service is deployed on its own.
- **HTTP:** each `api.py` has plain functions with a `# METHOD /path` comment. Callers between services use client classes (for example `services/fulfillment/fulfillment/clients.py`). In tests these clients call the other service's `api` module directly. **UNVERIFIED:** I found no HTTP server or router code, so I don't know how routes are bound in production.
- **Events:** `shared/events/bus.py`. `publish(event, payload)` looks up handlers in a registry built from `config/handlers/*.json`. Each entry is `"Event": ["module:function", ...]`. The bus imports each target with `importlib` and calls it. **Because handlers are registered by name, searching for imports will not find them.** Search the JSON configs instead. The glob is not recursive, so `config/handlers/disabled/` is **not loaded**. The docstring says the bus runs in-process in tests and on the message broker in production. **UNVERIFIED:** I found no broker code.
- **Database:** `shared/db/db.py` is an in-memory stand-in for the platform PostgreSQL. Per its docstring and `docs/architecture.md`, each service has one schema, and reporting reads a read-only replica of all schemas.
- **Import paths:** modules are imported by top-level name (`from bus import publish`, `from db import execute`, `from parcelnet.client import ...`). `tests/_paths.py` puts `shared/db`, `shared/events`, `services/shipping/vendor`, `services/legacy` and every `services/<name>` on `sys.path`. **UNVERIFIED:** how `sys.path` is set up in production.
- **Tests:** `python -m unittest discover -s tests`. I did not run them for this map.

## Services and entry points

### Order flow services (custom code)

| Service | HTTP entry points | Event handlers / other entry points | Tables written | Tables read |
|---|---|---|---|---|
| **orders** | `POST /orders` (`post_orders`; checkout calls this), `GET /orders/{id}`, `POST /orders/{id}/delivered` (carrier webhook relay), all in `services/orders/orders/api.py` | none | `orders` (insert; update of `delivered_at` and `status`) | `orders` |
| **fulfillment** | none | `OrderPlaced` → `fulfillment.handlers:on_order_placed` → `FulfillmentPlanner.plan` (`planner.py`) | none | `inventory` (`stock.py`) |
| **shipping** | `POST /shipments` (`services/shipping/shipping/api.py`) | none | `shipments` (`service.py`) | none |
| **warehouse** | none | `ShipmentBooked` → `warehouse.handlers:on_shipment_booked` → `pick_queue.enqueue`; library function `inventory.receive` | `inventory` (`inventory.py`) | none |
| **notifications** | none | `ShipmentBooked` → `notifications.handlers:on_shipment_booked` → `templates.render("shipped_<speed>")` + `mailer.send` | none | none |
| **invoicing** | `POST /invoices`, `GET /invoices/{id}` | `OrderPlaced` → `invoicing.handlers:on_order_placed`, which creates a draft invoice (`DRAFT-<order_id>`, amount 0) | `invoices` | `invoices` |
| **reporting** | none | job `python -m reporting.sla [weekly]` | none | `orders`, from the replica (`sla.py`) |
| **exports** | none | jobs `python -m exports.orders_export` and `python -m exports.marketplace_feed` | file `exports/orders/<day>.jsonl` (gitignored) | `orders` |

Order flow, as shown by code and `tests/test_orders.py`:

```
POST /orders ─► orders: INSERT orders, publish OrderPlaced
   OrderPlaced ─► fulfillment.on_order_placed ─► stock.allocate (reads inventory)
                    └─► ShippingClient ─► shipping POST /shipments ─► ParcelNet SDK book
                          └─► INSERT shipments, publish ShipmentBooked
                                ├─► warehouse.on_shipment_booked (pick queue, express priority 1, standard 5)
                                └─► notifications.on_shipment_booked (customer email)
   OrderPlaced ─► invoicing.on_order_placed ─► INSERT invoices, publish InvoiceCreated ─► auth.on_invoice_created
POST /orders/{id}/delivered ─► orders: UPDATE orders delivered_at, status=DELIVERED
```

### Template CRUD services

These 17 services share one layout: `api.py` (POST create, GET by id), `service.py` (validate, save, publish `<Entity>Created`), `repository.py` (own table), `validation.py`, `models.py`, and `handlers.py`. Each handler only counts event ids in a module-level `SEEN` dict. Invoicing uses the same layout but is listed above because its handler does real work.

| Service | Routes | Table | Publishes | Consumes (handler) |
|---|---|---|---|---|
| audit | `/audit_entries` | `audit_entries` | `AuditEntryCreated` | `SessionCreated` (`audit.handlers:on_session_created`) |
| auth | `/sessions` | `sessions` | `SessionCreated` | `InvoiceCreated` (`auth.handlers:on_invoice_created`) |
| carts | `/carts` | `carts` | `CartCreated` | `CustomerCreated` (`carts.handlers:on_customer_created`) |
| catalog | `/products` | `products` | `ProductCreated` | `SuggestionCreated` (`catalog.handlers:on_suggestion_created`) |
| customers | `/customers` | `customers` | `CustomerCreated` | `ProductCreated` (`customers.handlers:on_product_created`) |
| loyalty | `/memberships` | `memberships` | `MembershipCreated` | `PriceListCreated` (`loyalty.handlers:on_price_list_created`) |
| media | `/assets` | `assets` | `AssetCreated` | `SupportCaseCreated` (`media.handlers:on_support_case_created`) |
| payments | `/payments` | `payments` | `PaymentCreated` | `CartCreated` (`payments.handlers:on_cart_created`) |
| pricing | `/price_lists` | `price_lists` | `PriceListCreated` | `SupplierCreated` (`pricing.handlers:on_supplier_created`) |
| promotions | `/promotions` | `promotions` | `PromotionCreated` | `ReviewCreated` (`promotions.handlers:on_review_created`) |
| recommendations | `/suggestions` | `suggestions` | `SuggestionCreated` | `AssetCreated` (`recommendations.handlers:on_asset_created`) |
| returns | `/return_requests` | `return_requests` | `ReturnRequestCreated` | `PaymentCreated` (`returns.handlers:on_payment_created`) |
| reviews | `/reviews` | `reviews` | `ReviewCreated` | `SearchDocumentCreated` (`reviews.handlers:on_search_document_created`) |
| search | `/search_documents` | `search_documents` | `SearchDocumentCreated` | `ReturnRequestCreated` (`search.handlers:on_return_request_created`) |
| suppliers | `/suppliers` | `suppliers` | `SupplierCreated` | `AuditEntryCreated` (`suppliers.handlers:on_audit_entry_created`) |
| support | `/support_cases` | `support_cases` | `SupportCaseCreated` | `MembershipCreated` (`support.handlers:on_membership_created`) |
| tax | `/tax_rules` | `tax_rules` | `TaxRuleCreated` | `PromotionCreated` (`tax.handlers:on_promotion_created`) |

Each service also has `docs/services/<name>.md` and `services/<name>/README.md`. Those docs match the config except for invoicing (see "Discrepancies").

### Legacy (not active)

- `services/legacy/marketplace_v1/sync.py` contains `on_order_placed`, which maps an order to the v1 CSV layout. Its docstring says it was replaced by `exports/marketplace_feed.py` in 2026-05 and is "kept until the archive audit". It is registered only in `config/handlers/disabled/marketplace_v1.json`, and the bus does not load that file. It is still on the test `sys.path` (`tests/_paths.py`).

## Events: publishers and every consumer

The registry is the union of `config/handlers/*.json` (top level only). Publish sites are the `publish(...)` calls in `services/*/*/service.py`.

| Event | Publisher (file) | Payload keys | Consumers (config file → target) |
|---|---|---|---|
| `OrderPlaced` | orders (`services/orders/orders/service.py:21`) | `order_id`, `customer_id`, `lines`, `delivery_speed` | `fulfillment.json` → `fulfillment.handlers:on_order_placed`; `invoicing.json` → `invoicing.handlers:on_order_placed`; (disabled, not loaded: `disabled/marketplace_v1.json` → `marketplace_v1.sync:on_order_placed`) |
| `ShipmentBooked` | shipping (`services/shipping/shipping/service.py:24`) | `shipment_id`, `order_id`, `warehouse_id`, `speed`, `service_level`, `tracking` | `warehouse.json` → `warehouse.handlers:on_shipment_booked`; `notifications.json` → `notifications.handlers:on_shipment_booked` |
| `InvoiceCreated` | invoicing | `id`, `order_ref` | `auth.json` → `auth.handlers:on_invoice_created` |
| `AuditEntryCreated` | audit | `id`, `actor` | `suppliers.json` |
| `SessionCreated` | auth | `id`, `user_ref` | `audit.json` |
| `CartCreated` | carts | `id`, `customer_ref` | `payments.json` |
| `ProductCreated` | catalog | `id`, `name` | `customers.json` |
| `CustomerCreated` | customers | `id`, `email` | `carts.json` |
| `MembershipCreated` | loyalty | `id`, `customer_ref` | `support.json` |
| `AssetCreated` | media | `id`, `product_ref` | `recommendations.json` |
| `PaymentCreated` | payments | `id`, `order_ref` | `returns.json` |
| `PriceListCreated` | pricing | `id`, `sku` | `loyalty.json` |
| `PromotionCreated` | promotions | `id`, `code` | `tax.json` |
| `SuggestionCreated` | recommendations | `id`, `customer_ref` | `catalog.json` |
| `ReturnRequestCreated` | returns | `id`, `order_ref` | `search.json` |
| `ReviewCreated` | reviews | `id`, `product_ref` | `promotions.json` |
| `SearchDocumentCreated` | search | `id`, `title` | `reviews.json` |
| `SupplierCreated` | suppliers | `id`, `name` | `pricing.json` |
| `SupportCaseCreated` | support | `id`, `customer_ref` | `media.json` |
| `TaxRuleCreated` | tax | `id`, `country` | **no consumer** in any loaded config |

**Adding or moving a handler:** edit `config/handlers/<service>.json`, not just the code. **Renaming a handler function or module breaks dispatch, but only when the event fires.** No import fails. Payload changes to `OrderPlaced` or `ShipmentBooked` affect every consumer listed above.

## Shared tables and who reads them

There are no foreign-key or schema files. The table names come from SQL strings passed to `db.execute`.

| Table | Owner (writes) | Other readers |
|---|---|---|
| `orders` | orders (`services/orders/orders/repository.py`) | reporting `sla.py` (replica, `status = 'DELIVERED'`); exports `orders_export.py` (all columns in the contract); exports `marketplace_feed.py` (`id, customer_id, status, delivery_speed`). Downstream: the analytics repo reads the export file, not the table. **UNVERIFIED:** whether exports reads the primary or the replica. |
| `inventory` | warehouse (`services/warehouse/warehouse/inventory.py`, insert) | fulfillment (`services/fulfillment/fulfillment/stock.py`) |
| `shipments` | shipping (`service.py`) | none found |
| `invoices` | invoicing | none found outside invoicing |
| other template tables (`products`, `customers`, `carts`, `payments`, `return_requests`, `search_documents`, `reviews`, `promotions`, `tax_rules`, `sessions`, `audit_entries`, `suppliers`, `price_lists`, `memberships`, `support_cases`, `assets`, `suggestions`) | their own service | none found outside the owner |

Values that several services depend on:

- **`delivery_speed` values (`standard`, `express`)** are keyed in many places: orders `SPEEDS`, fulfillment `PICKUP_CUTOFF_HOUR`, shipping `rates.SERVICE_LEVELS`/`BASE_CENTS`, warehouse `pick_queue.PRIORITY`, notifications templates `shipped_<speed>`, reporting `SLA_HOURS`, the export contract (`docs/contracts/orders-export.md`), the ShopHub feed `shipping_option`, analytics `pipelines/delivery_mix.py` `COST_PER_ORDER_EUR`, and the disabled legacy sync. **Adding a speed touches all of them.** Several would raise `KeyError` on a new value.
- **Order `status` values (`PLACED`, `DELIVERED`)** are used by orders, reporting, the export contract, ShopHub feed, and analytics `returns_rate.py`.
- **Warehouse ids:** `warehouse.inventory.WAREHOUSES` (BERLIN, HAMBURG, MUNICH, CENTRAL), fulfillment `DEFAULT_WAREHOUSE = "WH-CENTRAL"`, ParcelNet `METRO_ORIGINS` (BERLIN, HAMBURG, MUNICH).
- **`customer_id` prefix `shophub:`** marks marketplace orders in `marketplace_feed.py`. **UNVERIFIED:** where such orders come from.

## Scheduled jobs (`ops/jobs.yaml`)

The platform scheduler mails stdout to `mail_to`.

| Job | Cron | Command (workdir) | Output / side effects |
|---|---|---|---|
| `sla-breaches-daily` | `0 6 * * *` | `python -m reporting.sla` (`services/reporting`) | list of late order ids, mailed to logistics-ops |
| `sla-breaches-weekly-by-speed` | `0 7 * * 1` | `python -m reporting.sla weekly` | breach counts per speed, mailed to logistics-ops |
| `orders-export` | `30 1 * * *` | `python -m exports.orders_export` (`services/exports`) | writes yesterday's `exports/orders/YYYY-MM-DD.jsonl`; the scheduler uploads it to `s3://dl-raw/orders/` |
| `shophub-feed` | `5 * * * *` | `python -m exports.marketplace_feed` | POSTs status of `shophub:` orders to ShopHub |

The analytics repo has its own schedules (see below).

## External systems and where they are documented

| System | Code | Documentation |
|---|---|---|
| **ParcelNet** (carrier) | Vendored SDK `services/shipping/vendor/parcelnet/client.py` (v5.1), wrapped by `shipping/carrier_client.py`. Speed → level mapping is in `shipping/rates.py` (`standard→PN_GROUND`, `express→PN_AIR2`; `PN_SAMEDAY` exists in the SDK but is not mapped). | `docs/vendors/parcelnet.md`. Per that doc, the SDK docstrings are the reference for each call. Constraints: AIR2 pickup by 15:00; SAMEDAY only from metro origins, ≤20 kg, pickup by 11:00, otherwise `SERVICE_NOT_AVAILABLE`. |
| **ShopHub** (marketplace) | `services/exports/exports/marketplace_feed.py`, `SHOPHUB_URL = https://partner-api.shophub.example/v2/orders/status`. In code the POST is stubbed as an append to `SENT`. | Only the code and a one-line mention in `docs/architecture.md`. I found no vendor doc. |
| **Payment provider** | **UNVERIFIED / not found.** `payments/service.py` only saves a row and publishes. Nothing calls a provider. | One-liners in `docs/architecture.md`, `docs/services/payments.md` and the payments README. Provider not named. |
| **Mail provider** | `services/notifications/notifications/mailer.py` (in code: appends to `OUTBOX`; "the mail provider in production"). Templates are in `templates.py` and promise "2-4 business days" / "next business day", matching the ParcelNet levels. | none found |
| **Data lake (S3 `s3://dl-raw/`)** | Upload is done by the scheduler (`ops/jobs.yaml`), not in code | `docs/contracts/orders-export.md`. Field changes must be announced to the data team two weeks ahead. |
| **PostgreSQL / message broker / scheduler** | stand-ins in `shared/`; scheduler config in `ops/jobs.yaml` | `docs/architecture.md`, `README.md` |

## Other repositories in the workspace

`.meta` lists the repositories that are cloned next to this one. `clones/` is gitignored, and each clone has its own Git history.

| Path | Remote | What it is | Link to this repo |
|---|---|---|---|
| `clones/analytics` | `https://git.example.com/data/analytics.git` | Data team pipelines (`pipelines/`), sources in `docs/sources.md`, schedules in `dags/weekly.yaml`, tests in `tests/` | Reads the **orders export** (`s3://dl-raw/orders/*.jsonl`) in `delivery_mix` (weekly, uses `delivery_speed` and has a hard-coded cost per speed), `returns_rate` (weekly, uses `id` and `status == "DELIVERED"`, plus `s3://dl-raw/returns/*.jsonl`) and `cohorts` (monthly, uses `customer_id` and `placed_at`). |

**UNVERIFIED:**
- Who produces `s3://dl-raw/returns/*.jsonl`. No job in this repo writes it.
- The source of the "finance ledger extract" listed in `sources.md`.
- The run times behind analytics' `weekly`/`monthly` schedules.

## Discrepancies and risks found while mapping

1. **Invoicing docs are stale.** `docs/services/invoicing.md` and `services/invoicing/README.md` say it consumes `TaxRuleCreated`. `config/handlers/invoicing.json` actually registers `OrderPlaced`. As a result, `TaxRuleCreated` has no consumer.
2. **Split shipments may lose express speed.** In `services/fulfillment/fulfillment/planner.py:22`, the split path (FUL-77) reads `event.get("speed", "standard")`. `OrderPlaced` carries `delivery_speed`, not `speed`. So an express order split across warehouses would be booked as standard (PN_GROUND), queued at standard priority and emailed the standard template. The single-warehouse path uses `delivery_speed` correctly. No test covers the split path; `tests/test_orders.py` has only single-warehouse and default-warehouse cases.
3. **No direct tests** exist for fulfillment, warehouse or notifications handlers. They are exercised only through `tests/test_orders.py`.
4. **Nothing reads `shipments`** in this repo.
5. **`services/legacy` is on the test path** even though its handler config is disabled.
