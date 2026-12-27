# FoodMunch Dispatch API

Single deployable FastAPI service, separate Redis Streams dispatch worker, PostgreSQL state, and Redis GEO live locations. Interactive OpenAPI docs are served at `/docs`; the schema is at `/openapi.json`.

## Run

For containers, copy `.env.example` to `.env`, replace both passwords/secrets, then run:

```powershell
docker compose up --build
```

The API listens on `http://localhost:8000`. The worker runs independently from HTTP requests. For local Python development, install `requirements.txt`, start Redis, then run `uvicorn app.main:app --reload` and `python -m app.worker` in separate terminals. The default local database is `foodmunch.db` (SQLite); production deployment uses Postgres.

Set `ENABLE_EVAL_ACTORS=true` only in an isolated evaluation deployment to enable the requested actor fixture endpoint. `PAYMENT_WEBHOOK_SECRET` defaults to the evaluation value requested in the brief; replace it in real deployments. Do not expose the fixture endpoint or default secret on a public production deployment.

## Authentication and errors

Send `Authorization: Bearer <JWT>` on protected endpoints. JWT claims contain `sub`, `role`, `iat`, and `exp`; tokens are checked against active database actors. Roles are `customer`, `restaurant`, `rider`, and `admin`. The evaluation fixture provisions customer, restaurant, and rider actors. Operational provisioning should create corresponding `users` rows and issue tokens using the deployment's JWT secret.

All API errors use `{"error":{"code":"...","message":"...","details":...}}`. Validation errors are returned as `422`. Amounts are decimal currency values at the API boundary and integer cents in storage.

## Order and payment flow

1. A customer creates an order with `POST /api/orders`, `Idempotency-Key`, and a restaurant, item list, and delivery coordinates. The initial state is `PLACED` and payment is `PENDING`.
2. The payment provider posts the signed `payment.succeeded` webhook. A valid, amount-matching event changes the order to `ACCEPTED`; duplicate event IDs return `409`.
3. The owning restaurant posts `{"status":"READY"}` to the order status endpoint. The API commits the state and enqueues the order in Redis Streams; dispatch never runs in the request handler.
4. The worker finds nearest online riders through Redis GEO, creates a 30-second offer, and reserves that rider's remaining capacity. Expired offers are released and re-enqueued for the next rider.
5. The offered rider accepts. The same order row and rider row are locked in one transaction; the partial unique index allows only one pending offer per order. An acceptance after the deadline returns `409` and cannot claim the order.
6. Rider status updates advance `READY -> PICKED_UP -> DELIVERED`. Delivery releases one unit of rider capacity.

Transitions are enforced as follows: payment performs `PLACED -> ACCEPTED`; the restaurant performs `ACCEPTED -> READY`; the assigned rider performs `READY -> PICKED_UP -> DELIVERED`; the customer can cancel only in `PLACED` or `ACCEPTED`. Repeated order POSTs for the same customer and idempotency key return the original order.

### Create order

```http
POST /api/orders
Authorization: Bearer <customer-token>
Idempotency-Key: checkout-2026-001
Content-Type: application/json
```

```json
{
  "restaurant_id": "<restaurant-id>",
  "items": [{"name": "Noodle bowl", "quantity": 2, "unit_price": "12.50"}],
  "delivery_lat": 40.7128,
  "delivery_lng": -74.006
}
```

Order responses include `id`, `status`, and numeric `total`; they also include `payment_status`, `items`, `restaurant_id`, `created_at`, and `promised_at`.

### Payment signature

The signature is `t=<unix-seconds>,v1=<hex>`, where `v1` is HMAC-SHA256 using `PAYMENT_WEBHOOK_SECRET` over the timestamp, a literal dot, and the exact raw request bytes. Timestamps outside five minutes are rejected. Event IDs are persisted, so replay is rejected even with a fresh valid signature.

```json
{"id":"evt_123","type":"payment.succeeded","data":{"order_id":"<order-id>","amount":"25.00"}}
```

### Tracking and support

`GET /api/orders/{id}/track` is an authenticated Server-Sent Events stream. It sends an initial `tracking` event, then location/status updates and 15-second keep-alives. Event data contains `order_id`, `status`, `rider` (or `null`), and `eta_minutes` (or `null`). Riders post `lat`, `lng`, optional `heading`, and optional `speed_mps` to `/api/riders/{id}/location`; Redis GEO stores coordinates and a 60-second expiring heartbeat determines online status. ETA uses a bounded speed estimate and great-circle distance.

`POST /api/support/ask` accepts `{"question":"Where is my order?","order_id":"..."}`. For customers, `order_id` may be omitted to use their latest order. The location answer is built from order and Redis location tools; absent rider data is stated explicitly. Questions mentioning delay use real order milestones to return a delay category and explanation. Admin requests also write the classification to `support_audit`.

## Required test hooks

Enable `ENABLE_EVAL_ACTORS=true` for a test deployment. `POST /api/eval/actors` accepts the specified rider/restaurant/customer counts, `near` coordinates, and `rider_capacity`; it returns `{ "riders": [{"id","token","capacity"}], "restaurants": [{"id","token"}], "customers": [{"id","token"}] }`. Fixture riders begin online at the supplied location. `GET /api/riders/{id}/offers` returns `{ "offers": [{"offer_id","order_id"}] }` for that rider.

## Dispatch safety and scale

Redis Streams separates HTTP from dispatch and uses append-only persistence in compose. Order row locks serialize offers for one order; a partial unique database index is a second guard against two live offers. Rider row locks serialize capacity reservations across simultaneous orders. Pending offers count against capacity just like accepted deliveries. Redis GEO handles nearest-rider selection; location pings avoid relational writes and expire after 60 seconds. Run multiple worker replicas to increase throughput; Postgres locks and constraints remain authoritative.

The implementation favors correctness over batching and does not currently batch orders. Delayed retries are driven by the worker's expired-offer sweep. A five-second database reconciliation also re-enqueues READY orders without a pending or accepted offer, covering API enqueue failures and periods with no online riders.

## Tests

```powershell
py -m pip install -r requirements.txt
py -m pytest -q
```