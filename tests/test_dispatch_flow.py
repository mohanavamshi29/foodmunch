import hashlib
import hmac
import json
import time
from datetime import timedelta

from app.db import SessionLocal
from app.dispatch import dispatch_order
from app.models import Offer, utcnow


def signed_webhook(order_id, event_id, amount):
    raw = json.dumps(
        {"id": event_id, "type": "payment.succeeded", "data": {"order_id": order_id, "amount": amount}},
        separators=(",", ":"),
    ).encode()
    timestamp = str(int(time.time()))
    signature = hmac.new(b"whsec_aiopen_r2_test", timestamp.encode() + b"." + raw, hashlib.sha256).hexdigest()
    return raw, f"t={timestamp},v1={signature}"


def test_payment_gates_dispatch_and_acceptance_is_capacity_safe(client):
    api, fake = client
    actors = api.post(
        "/api/eval/actors",
        json={"riders": 2, "restaurants": 1, "customers": 1, "near": {"lat": 40.71, "lng": -74.0}, "rider_capacity": 1},
    ).json()
    customer = actors["customers"][0]
    restaurant = actors["restaurants"][0]
    headers = {"Authorization": f"Bearer {customer['token']}", "Idempotency-Key": "checkout-a"}
    order_body = {
        "restaurant_id": restaurant["id"],
        "items": [{"name": "Soup", "quantity": 2, "unit_price": "12.50"}],
        "delivery_lat": 40.711,
        "delivery_lng": -74.001,
    }
    created = api.post("/api/orders", json=order_body, headers=headers)
    assert created.status_code == 201
    order = created.json()
    assert order["status"] == "PLACED" and order["total"] == 25.0
    assert api.post("/api/orders", json=order_body, headers=headers).json()["id"] == order["id"]

    restaurant_headers = {"Authorization": f"Bearer {restaurant['token']}"}
    assert api.post(f"/api/orders/{order['id']}/status", json={"status": "READY"}, headers=restaurant_headers).status_code == 409

    raw, signature = signed_webhook(order["id"], "evt-one", "25.00")
    assert api.post("/api/payments/webhook", content=raw, headers={"X-Signature": signature}).status_code == 200
    assert api.post("/api/payments/webhook", content=raw, headers={"X-Signature": signature}).status_code == 409
    assert api.get(f"/api/orders/{order['id']}", headers=headers).json()["status"] == "ACCEPTED"

    assert api.post(f"/api/orders/{order['id']}/status", json={"status": "READY"}, headers=restaurant_headers).status_code == 200
    with SessionLocal() as db:
        offer = dispatch_order(db, order["id"])
        assert offer is not None
        assert dispatch_order(db, order["id"]) is None
    rider = next(rider for rider in actors["riders"] if rider["id"] == offer.rider_id)
    rider_headers = {"Authorization": f"Bearer {rider['token']}"}
    available = api.get(f"/api/riders/{rider['id']}/offers", headers=rider_headers).json()["offers"]
    assert available == [{"offer_id": offer.id, "order_id": order["id"]}]
    accepted = api.post(f"/api/riders/{rider['id']}/offers/{offer.id}/accept", headers=rider_headers)
    assert accepted.status_code == 200
    assert api.post(f"/api/riders/{rider['id']}/offers/{offer.id}/accept", headers=rider_headers).status_code == 409
    with SessionLocal() as db:
        assert dispatch_order(db, order["id"]) is None
    assert api.post(f"/api/orders/{order['id']}/status", json={"status": "PICKED_UP"}, headers=rider_headers).status_code == 200
    assert api.post(f"/api/orders/{order['id']}/status", json={"status": "DELIVERED"}, headers=rider_headers).status_code == 200


def test_forged_payment_signature_is_rejected(client):
    api, _ = client
    actors = api.post(
        "/api/eval/actors",
        json={"riders": 0, "restaurants": 1, "customers": 1, "near": {"lat": 40.71, "lng": -74.0}},
    ).json()
    response = api.post(
        "/api/orders",
        json={
            "restaurant_id": actors["restaurants"][0]["id"],
            "items": [{"name": "Tea", "quantity": 1, "unit_price": "3.00"}],
            "delivery_lat": 40.71,
            "delivery_lng": -74.0,
        },
        headers={"Authorization": f"Bearer {actors['customers'][0]['token']}", "Idempotency-Key": "tea"},
    )
    raw, _ = signed_webhook(response.json()["id"], "evt-forged", "3.00")
    rejected = api.post("/api/payments/webhook", content=raw, headers={"X-Signature": f"t={int(time.time())},v1={'0' * 64}"})
    assert rejected.status_code == 401


def test_docs_validation_and_expired_offer_contract(client):
    api, _ = client
    assert api.get("/docs").status_code == 200
    actors = api.post(
        "/api/eval/actors",
        json={"riders": 1, "restaurants": 1, "customers": 1, "near": {"lat": 40.71, "lng": -74.0}, "rider_capacity": 1},
    ).json()
    customer = actors["customers"][0]
    restaurant = actors["restaurants"][0]
    invalid = api.post("/api/orders", json={}, headers={"Authorization": f"Bearer {customer['token']}"})
    assert invalid.status_code == 422
    assert invalid.json()["error"]["code"] == "validation_error"
    created = api.post(
        "/api/orders",
        json={
            "restaurant_id": restaurant["id"],
            "items": [{"name": "Coffee", "quantity": 1, "unit_price": "4.00"}],
            "delivery_lat": 40.711,
            "delivery_lng": -74.001,
        },
        headers={"Authorization": f"Bearer {customer['token']}", "Idempotency-Key": "late-offer"},
    ).json()
    raw, signature = signed_webhook(created["id"], "evt-late", "4.00")
    assert api.post("/api/payments/webhook", content=raw, headers={"X-Signature": signature}).status_code == 200
    restaurant_headers = {"Authorization": f"Bearer {restaurant['token']}"}
    assert api.post(f"/api/orders/{created['id']}/status", json={"status": "READY"}, headers=restaurant_headers).status_code == 200
    with SessionLocal() as db:
        offer = dispatch_order(db, created["id"])
        offer_row = db.get(Offer, offer.id)
        offer_row.expires_at = utcnow() - timedelta(seconds=1)
        db.commit()
    rider_headers = {"Authorization": f"Bearer {actors['riders'][0]['token']}"}
    rejected = api.post(
        f"/api/riders/{actors['riders'][0]['id']}/offers/{offer.id}/accept",
        headers=rider_headers,
    )
    assert rejected.status_code == 409
    assert rejected.json()["error"]["code"] == "offer_expired"