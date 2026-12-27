import json
import math
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config import DISPATCH_RADIUS_KM, OFFER_TTL_SECONDS
from app.infrastructure import LOCATION_GEO, publish_order_event, redis_client
from app.models import Offer, Order, User


def _distance_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    radius = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    value = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return radius * 2 * math.atan2(math.sqrt(value), math.sqrt(1 - value))


def dispatch_order(db: Session, order_id: str) -> Offer | None:
    client = redis_client()
    created_offer = None
    with db.begin():
        order = db.query(Order).filter(Order.id == order_id).with_for_update().one_or_none()
        if order is None or order.status != "READY":
            return None
        if db.query(Offer.id).filter(Offer.order_id == order_id, Offer.status.in_(["PENDING", "ACCEPTED"])).first():
            return None

        excluded = {
            rider_id
            for (rider_id,) in db.query(Offer.rider_id)
            .filter(Offer.order_id == order_id, Offer.status.in_(["EXPIRED", "DECLINED", "ACCEPTED"]))
            .all()
        }
        restaurant = db.get(User, order.restaurant_id)
        pickup_lat = restaurant.latitude if restaurant and restaurant.latitude is not None else order.delivery_lat
        pickup_lng = restaurant.longitude if restaurant and restaurant.longitude is not None else order.delivery_lng
        nearby = client.geosearch(
            LOCATION_GEO,
            longitude=pickup_lng,
            latitude=pickup_lat,
            radius=DISPATCH_RADIUS_KM,
            unit="km",
            sort="ASC",
            count=500,
        )
        for rider_id in nearby:
            if rider_id in excluded or not client.exists(f"rider:{rider_id}:last_seen"):
                continue
            rider = db.query(User).filter(User.id == rider_id, User.role == "rider", User.active.is_(True)).with_for_update().one_or_none()
            if rider is None or rider.current_load >= rider.capacity:
                continue
            pending_reservations = (
                db.query(func.count(Offer.id))
                .filter(Offer.rider_id == rider_id, Offer.status == "PENDING", Offer.expires_at > datetime.now(timezone.utc))
                .scalar()
                or 0
            )
            if rider.current_load + pending_reservations >= rider.capacity:
                continue
            created_offer = Offer(
                id=str(uuid.uuid4()),
                order_id=order_id,
                rider_id=rider_id,
                status="PENDING",
                expires_at=datetime.now(timezone.utc) + timedelta(seconds=OFFER_TTL_SECONDS),
            )
            db.add(created_offer)
            db.flush()
            break
    if created_offer is not None:
        publish_order_event(
            order_id,
            {"type": "offer.created", "offer_id": created_offer.id, "order_id": order_id, "rider_id": created_offer.rider_id},
        )
    return created_offer


def expire_offers(db: Session) -> list[str]:
    now = datetime.now(timezone.utc)
    expired_order_ids = []
    expired = db.query(Offer).filter(Offer.status == "PENDING", Offer.expires_at <= now).with_for_update(skip_locked=True).all()
    for offer in expired:
        offer.status = "EXPIRED"
        expired_order_ids.append(offer.order_id)
    db.commit()
    return expired_order_ids


def candidate_eta_minutes(order: Order, position: dict) -> int:
    km = _distance_km(position["lat"], position["lng"], order.delivery_lat, order.delivery_lng)
    speed_kmh = max(8.0, min(35.0, (position.get("speed_mps") or 5.5) * 3.6))
    return max(1, math.ceil(km / speed_kmh * 60))


def tracking_payload(order: Order, rider_id: str | None = None) -> dict:
    payload = {"order_id": order.id, "status": order.status, "rider": None, "eta_minutes": None}
    if rider_id:
        position = redis_client().get(f"rider:{rider_id}:position")
        if position:
            rider_position = json.loads(position)
            payload["rider"] = rider_position
            payload["eta_minutes"] = candidate_eta_minutes(order, rider_position)
    return payload