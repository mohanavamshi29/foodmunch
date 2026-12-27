import json

import redis

from app.config import REDIS_URL

DISPATCH_STREAM = "dispatch:ready"
LOCATION_GEO = "riders:geo"


def redis_client():
    return redis.Redis.from_url(REDIS_URL, decode_responses=True, socket_connect_timeout=2, socket_timeout=2)


def enqueue_dispatch(order_id: str):
    redis_client().xadd(DISPATCH_STREAM, {"order_id": order_id})


def store_location(rider_id: str, lat: float, lng: float, heading: float | None, speed_mps: float | None):
    client = redis_client()
    client.geoadd(LOCATION_GEO, [(rider_id, lng, lat)])
    client.setex(f"rider:{rider_id}:last_seen", 60, "1")
    client.setex(
        f"rider:{rider_id}:position",
        60,
        json.dumps({"rider_id": rider_id, "lat": lat, "lng": lng, "heading": heading, "speed_mps": speed_mps}),
    )


def publish_order_event(order_id: str, payload: dict):
    redis_client().publish(f"order:{order_id}:tracking", json.dumps(payload, separators=(",", ":")))