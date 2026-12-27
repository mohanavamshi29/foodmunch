import hashlib
import hmac
import json
import math
import re
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import redis
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from fastapi.exceptions import RequestValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import (
    ENABLE_EVAL_ACTORS,
    LOCATION_TTL_SECONDS,
    PAYMENT_SIGNATURE_TOLERANCE_SECONDS,
    PAYMENT_WEBHOOK_SECRET,
)
from app.db import Base, engine, get_db
from app.dispatch import dispatch_order, tracking_payload
from app.infrastructure import enqueue_dispatch, publish_order_event, redis_client, store_location
from app.models import IdempotencyRecord, Offer, Order, PaymentEvent, SupportAudit, User, utcnow
from app.models import IdempotencyRecord, Offer, Order, PaymentEvent, SupportAudit, User, as_utc, utcnow
from app.schemas import EvalActorsRequest, LocationPing, OrderCreate, StatusUpdate, SupportQuestion
from app.security import current_user, make_token, require_roles

@asynccontextmanager
async def lifespan(application: FastAPI):
    Base.metadata.create_all(bind=engine)
    yield


app = FastAPI(title="Tomato", version="1.0.0", lifespan=lifespan)


@app.exception_handler(HTTPException)
async def http_error_handler(request: Request, exc: HTTPException):
    detail = exc.detail
    if isinstance(detail, dict) and "code" in detail and "message" in detail:
        error = detail
    else:
        error = {"code": "request_error", "message": str(detail), "details": None}
    from fastapi.responses import JSONResponse

    return JSONResponse(status_code=exc.status_code, content={"error": error}, headers=exc.headers)


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    from fastapi.responses import JSONResponse

    details = [{"field": ".".join(str(part) for part in error["loc"]), "message": error["msg"]} for error in exc.errors()]
    return JSONResponse(status_code=422, content={"error": {"code": "validation_error", "message": "Request validation failed", "details": details}})


@app.exception_handler(IntegrityError)
async def integrity_error_handler(request: Request, exc: IntegrityError):
    from fastapi.responses import JSONResponse

    return JSONResponse(status_code=409, content={"error": {"code": "conflict", "message": "Request conflicts with existing data", "details": None}})


@app.exception_handler(redis.RedisError)
async def redis_error_handler(request: Request, exc: redis.RedisError):
    from fastapi.responses import JSONResponse

    return JSONResponse(status_code=503, content={"error": {"code": "temporarily_unavailable", "message": "Location or dispatch service is unavailable", "details": None}})


@app.exception_handler(Exception)
async def unexpected_error_handler(request: Request, exc: Exception):
    from fastapi.responses import JSONResponse

    return JSONResponse(status_code=500, content={"error": {"code": "internal_error", "message": "An unexpected error occurred", "details": None}})


def order_json(order: Order) -> dict:
    return {
        "id": order.id,
        "status": order.status,
        "total": float(Decimal(order.total_cents) / 100),
        "payment_status": order.payment_status,
        "items": order.items,
        "restaurant_id": order.restaurant_id,
        "created_at": order.created_at.isoformat(),
        "promised_at": order.promised_at.isoformat(),
    }


def ensure_order_access(order: Order, actor: User):
    if actor.role == "admin":
        return
    if actor.role == "customer" and order.customer_id == actor.id:
        return
    if actor.role == "restaurant" and order.restaurant_id == actor.id:
        return
    assigned = actor.role == "rider" and any(
        offer.status == "ACCEPTED" and offer.rider_id == actor.id for offer in order.offers
    )
    if assigned:
        return
    raise HTTPException(403, detail={"code": "forbidden", "message": "You cannot access this order"})


@app.post("/api/orders", status_code=201)
def create_order(
    body: OrderCreate,
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=200),
    actor: User = Depends(require_roles("customer")),
    db: Session = Depends(get_db),
):
    existing = db.get(IdempotencyRecord, (actor.id, idempotency_key))
    if existing:
        order = db.get(Order, existing.order_id)
        return order_json(order)
    restaurant = db.get(User, body.restaurant_id)
    if restaurant is None or restaurant.role != "restaurant" or not restaurant.active:
        raise HTTPException(422, detail={"code": "invalid_restaurant", "message": "restaurant_id must identify an active restaurant"})
    total_cents = sum(int(item.unit_price * 100) * item.quantity for item in body.items)
    order_id = str(uuid.uuid4())
    order = Order(
        id=order_id,
        customer_id=actor.id,
        restaurant_id=restaurant.id,
        status="PLACED",
        payment_status="PENDING",
        items=[item.model_dump(mode="json") for item in body.items],
        total_cents=total_cents,
        delivery_lat=body.delivery_lat,
        delivery_lng=body.delivery_lng,
        promised_at=utcnow() + timedelta(minutes=45),
    )
    db.add(order)
    db.add(IdempotencyRecord(customer_id=actor.id, key=idempotency_key, order_id=order_id))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.get(IdempotencyRecord, (actor.id, idempotency_key))
        if existing:
            return order_json(db.get(Order, existing.order_id))
        raise
    return order_json(order)


@app.get("/api/orders/{order_id}")
def get_order(order_id: str, actor: User = Depends(current_user), db: Session = Depends(get_db)):
    order = db.get(Order, order_id)
    if order is None:
        raise HTTPException(404, detail={"code": "not_found", "message": "Order not found"})
    ensure_order_access(order, actor)
    return order_json(order)


@app.post("/api/orders/{order_id}/status")
def update_order_status(
    order_id: str,
    body: StatusUpdate,
    actor: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    order = db.query(Order).filter(Order.id == order_id).with_for_update().one_or_none()
    if order is None:
        raise HTTPException(404, detail={"code": "not_found", "message": "Order not found"})
    target = body.status
    if target == "READY":
        allowed = actor.role == "restaurant" and actor.id == order.restaurant_id and order.status == "ACCEPTED" and order.payment_status == "SUCCEEDED"
    elif target == "PICKED_UP":
        allowed = actor.role == "rider" and order.status == "READY" and _has_accepted_offer(db, order.id, actor.id)
    elif target == "DELIVERED":
        allowed = actor.role == "rider" and order.status == "PICKED_UP" and _has_accepted_offer(db, order.id, actor.id)
    else:
        allowed = actor.role == "customer" and actor.id == order.customer_id and order.status in {"PLACED", "ACCEPTED"}
    if not allowed:
        raise HTTPException(409, detail={"code": "invalid_transition", "message": f"Transition from {order.status} to {target} is not allowed"})
    order.status = target
    order.updated_at = utcnow()
    if target == "READY":
        order.ready_at = utcnow()
    elif target == "PICKED_UP":
        order.picked_up_at = utcnow()
    elif target == "DELIVERED":
        order.delivered_at = utcnow()
        offer = db.query(Offer).filter(Offer.order_id == order.id, Offer.status == "ACCEPTED").one()
        rider = db.query(User).filter(User.id == offer.rider_id).with_for_update().one()
        rider.current_load = max(0, rider.current_load - 1)
    elif target == "CANCELLED":
        db.query(Offer).filter(Offer.order_id == order.id, Offer.status == "PENDING").update({"status": "CANCELLED"})
    db.commit()
    if target == "READY":
        enqueue_dispatch(order.id)
    publish_order_event(order.id, tracking_payload(order, _assigned_rider_id(db, order.id)))
    return order_json(order)


def _has_accepted_offer(db: Session, order_id: str, rider_id: str) -> bool:
    return db.query(Offer.id).filter(Offer.order_id == order_id, Offer.rider_id == rider_id, Offer.status == "ACCEPTED").first() is not None


def _assigned_rider_id(db: Session, order_id: str) -> str | None:
    offer = db.query(Offer).filter(Offer.order_id == order_id, Offer.status == "ACCEPTED").first()
    return offer.rider_id if offer else None


@app.post("/api/riders/{rider_id}/location")
def rider_location(
    rider_id: str,
    body: LocationPing,
    actor: User = Depends(require_roles("rider")),
    db: Session = Depends(get_db),
):
    if actor.id != rider_id:
        raise HTTPException(403, detail={"code": "forbidden", "message": "Riders may only update their own location"})
    store_location(rider_id, body.lat, body.lng, body.heading, body.speed_mps)
    orders = (
        db.query(Order)
        .join(Offer, Offer.order_id == Order.id)
        .filter(Offer.rider_id == rider_id, Offer.status == "ACCEPTED", Order.status.in_(["READY", "PICKED_UP"]))
        .all()
    )
    for order in orders:
        publish_order_event(order.id, tracking_payload(order, rider_id))
    return {"rider_id": rider_id, "stored": True, "expires_in_seconds": LOCATION_TTL_SECONDS}


@app.get("/api/riders/{rider_id}/offers")
def rider_offers(rider_id: str, actor: User = Depends(require_roles("rider")), db: Session = Depends(get_db)):
    if actor.id != rider_id:
        raise HTTPException(403, detail={"code": "forbidden", "message": "Riders may only view their own offers"})
    now = utcnow()
    offers = [
        offer
        for offer in db.query(Offer).filter(Offer.rider_id == rider_id, Offer.status == "PENDING").all()
        if as_utc(offer.expires_at) > now
    ]
    return {"offers": [{"offer_id": offer.id, "order_id": offer.order_id} for offer in offers]}


@app.post("/api/riders/{rider_id}/offers/{offer_id}/accept")
def accept_offer(
    rider_id: str,
    offer_id: str,
    actor: User = Depends(require_roles("rider")),
    db: Session = Depends(get_db),
):
    if actor.id != rider_id:
        raise HTTPException(403, detail={"code": "forbidden", "message": "Riders may only accept their own offers"})
    offer = db.query(Offer).filter(Offer.id == offer_id, Offer.rider_id == rider_id).with_for_update().one_or_none()
    if offer is None:
        raise HTTPException(404, detail={"code": "not_found", "message": "Offer not found"})
    now = utcnow()
    if offer.status != "PENDING" or as_utc(offer.expires_at) <= now:
        if offer.status == "PENDING":
            offer.status = "EXPIRED"
            db.commit()
            enqueue_dispatch(offer.order_id)
        raise HTTPException(409, detail={"code": "offer_expired", "message": "Offer is no longer available"})
    order = db.query(Order).filter(Order.id == offer.order_id).with_for_update().one()
    rider = db.query(User).filter(User.id == rider_id).with_for_update().one()
    if order.status != "READY" or rider.current_load >= rider.capacity:
        offer.status = "EXPIRED"
        db.commit()
        enqueue_dispatch(order.id)
        raise HTTPException(409, detail={"code": "offer_unavailable", "message": "Order or rider capacity is no longer available"})
    offer.status = "ACCEPTED"
    rider.current_load += 1
    db.commit()
    publish_order_event(order.id, tracking_payload(order, rider_id))
    return {"offer_id": offer.id, "order_id": order.id, "status": "ACCEPTED"}


@app.get("/api/orders/{order_id}/track")
def track_order(order_id: str, actor: User = Depends(current_user), db: Session = Depends(get_db)):
    order = db.get(Order, order_id)
    if order is None:
        raise HTTPException(404, detail={"code": "not_found", "message": "Order not found"})
    ensure_order_access(order, actor)
    rider_id = _assigned_rider_id(db, order.id)
    initial = tracking_payload(order, rider_id)

    def events():
        client = redis_client()
        pubsub = client.pubsub()
        pubsub.subscribe(f"order:{order_id}:tracking")
        try:
            yield f"event: tracking\ndata: {json.dumps(initial, separators=(',', ':'))}\n\n"
            while True:
                message = pubsub.get_message(ignore_subscribe_messages=True, timeout=15)
                if message and message.get("type") == "message":
                    yield f"event: tracking\ndata: {message['data']}\n\n"
                else:
                    yield ": keep-alive\n\n"
        finally:
            pubsub.close()

    return StreamingResponse(events(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/payments/webhook")
async def payment_webhook(request: Request, x_signature: str = Header(alias="X-Signature"), db: Session = Depends(get_db)):
    raw_body = await request.body()
    match = re.fullmatch(r"t=(\d+),v1=([0-9a-fA-F]{64})", x_signature)
    if not match:
        raise HTTPException(401, detail={"code": "invalid_signature", "message": "Malformed payment signature"})
    timestamp, supplied = match.groups()
    if abs(int(time.time()) - int(timestamp)) > PAYMENT_SIGNATURE_TOLERANCE_SECONDS:
        raise HTTPException(401, detail={"code": "stale_signature", "message": "Payment signature timestamp is outside the allowed window"})
    signed = f"{timestamp}.".encode() + raw_body
    expected = hmac.new(PAYMENT_WEBHOOK_SECRET.encode(), signed, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, supplied.lower()):
        raise HTTPException(401, detail={"code": "invalid_signature", "message": "Payment signature verification failed"})
    try:
        payload = json.loads(raw_body)
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(400, detail={"code": "invalid_json", "message": "Webhook body must be valid JSON"})
    if payload.get("type") != "payment.succeeded" or not isinstance(payload.get("data"), dict):
        raise HTTPException(400, detail={"code": "unsupported_event", "message": "Expected payment.succeeded"})
    order_id = payload["data"].get("order_id")
    order = db.query(Order).filter(Order.id == order_id).with_for_update().one_or_none()
    if order is None:
        raise HTTPException(404, detail={"code": "not_found", "message": "Order not found"})
    try:
        amount_cents = int((Decimal(str(payload["data"].get("amount"))) * 100).quantize(Decimal("1")))
    except Exception:
        raise HTTPException(400, detail={"code": "invalid_amount", "message": "Webhook amount must be a decimal amount"})
    if amount_cents != order.total_cents:
        raise HTTPException(409, detail={"code": "amount_mismatch", "message": "Payment amount does not match order total"})
    event_id = payload.get("id")
    if not isinstance(event_id, str) or not event_id:
        raise HTTPException(400, detail={"code": "invalid_event", "message": "Webhook event id is required"})
    if db.get(PaymentEvent, event_id):
        raise HTTPException(409, detail={"code": "replayed_event", "message": "Webhook event was already processed"})
    if order.payment_status != "PENDING" or order.status != "PLACED":
        raise HTTPException(409, detail={"code": "payment_not_applicable", "message": "Order is not awaiting payment"})
    db.add(PaymentEvent(id=event_id, order_id=order.id))
    order.payment_status = "SUCCEEDED"
    order.status = "ACCEPTED"
    order.accepted_at = utcnow()
    order.updated_at = utcnow()
    db.commit()
    publish_order_event(order.id, tracking_payload(order))
    return {"received": True, "order_id": order.id, "status": order.status}


@app.post("/api/support/ask")
def support_ask(
    body: SupportQuestion,
    actor: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    question = body.question.lower()
    if body.order_id:
        order = db.get(Order, body.order_id)
    else:
        order = db.query(Order).filter(Order.customer_id == actor.id).order_by(Order.created_at.desc()).first() if actor.role == "customer" else None
    if order is None:
        raise HTTPException(404, detail={"code": "not_found", "message": "No matching order was found"})
    ensure_order_access(order, actor)
    if "late" in question or "delay" in question:
        category, explanation = _classify_delay(order)
        if actor.role == "admin":
            db.add(SupportAudit(id=str(uuid.uuid4()), order_id=order.id, category=category, details=explanation[:300]))
            db.commit()
        return {"order_id": order.id, "answer": explanation, "delay_reason": category, "source": "order_timeline"}
    if "where" in question or "status" in question or "track" in question:
        payload = tracking_payload(order, _assigned_rider_id(db, order.id))
        if payload["rider"]:
            answer = f"Your order is {order.status.lower().replace('_', ' ')}. Your rider is at {payload['rider']['lat']:.5f}, {payload['rider']['lng']:.5f}; the current ETA is about {payload['eta_minutes']} minutes."
        else:
            answer = f"Your order is {order.status.lower().replace('_', ' ')}. No rider location is available yet."
        return {"order_id": order.id, "answer": answer, "data": payload, "source": "order_and_location_tools"}
    return {"order_id": order.id, "answer": "I can answer order location and delay questions using the live order record.", "source": "order_tools"}


def _classify_delay(order: Order) -> tuple[str, str]:
    now = utcnow()
    if order.status in {"DELIVERED", "CANCELLED"}:
        return "none", f"The order is {order.status.lower()}; there is no active delivery delay."
    if now <= order.promised_at:
        return "within_promise", "The order is still within its promised delivery window."
    if order.status == "PLACED":
        return "payment_or_acceptance", "The order has not yet been accepted; payment or restaurant acceptance is pending."
    if order.status == "ACCEPTED":
        elapsed = (now - (order.accepted_at or order.created_at)).total_seconds() / 60
        return "restaurant_preparation", f"The order is accepted but not marked ready. It has been in this stage for about {math.floor(elapsed)} minutes."
    if order.status == "READY":
        return "rider_assignment_or_pickup", "The restaurant marked the order ready; dispatch is finding a rider or the rider has not picked it up."
    return "delivery_in_progress", "The order was picked up and is still in delivery. Check the live location for the current ETA."


@app.post("/api/eval/actors")
def eval_actors(body: EvalActorsRequest, db: Session = Depends(get_db)):
    if not ENABLE_EVAL_ACTORS:
        raise HTTPException(404, detail={"code": "not_found", "message": "Not found"})
    lat, lng = body.near.get("lat"), body.near.get("lng")
    if lat is None or lng is None or not -90 <= lat <= 90 or not -180 <= lng <= 180:
        raise HTTPException(422, detail={"code": "invalid_location", "message": "near must include valid lat and lng"})
    result = {"riders": [], "restaurants": [], "customers": []}
    for role, count, key in (
        ("rider", body.riders, "riders"),
        ("restaurant", body.restaurants, "restaurants"),
        ("customer", body.customers, "customers"),
    ):
        for offset in range(count):
            user_id = str(uuid.uuid4())
            user = User(
                id=user_id,
                role=role,
                capacity=body.rider_capacity if role == "rider" else 0,
                current_load=0,
                latitude=lat if role == "restaurant" else None,
                longitude=lng if role == "restaurant" else None,
            )
            db.add(user)
            if role == "rider":
                result[key].append({"id": user_id, "token": make_token(user), "capacity": body.rider_capacity})
            else:
                result[key].append({"id": user_id, "token": make_token(user)})
    db.commit()
    for index, rider in enumerate(result["riders"]):
        store_location(rider["id"], lat + index * 0.00001, lng + index * 0.00001, None, None)
    return result


@app.get("/health")
def health():
    return {"status": "ok"}