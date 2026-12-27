import logging
import os
import time
import uuid

import redis

from sqlalchemy.exc import SQLAlchemyError

from app.db import SessionLocal, engine
from app.dispatch import dispatch_order, expire_offers
from app.infrastructure import DISPATCH_STREAM, enqueue_dispatch, redis_client
from app.models import Offer, Order

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
logger = logging.getLogger("foodmunch.dispatch")
GROUP = "dispatch-workers"


def run_worker():
    while True:
        try:
            with engine.connect() as connection:
                connection.exec_driver_sql("SELECT 1 FROM orders LIMIT 1")
            break
        except SQLAlchemyError:
            logger.info("Waiting for API schema initialization")
            time.sleep(1)
    client = redis_client()
    try:
        client.xgroup_create(DISPATCH_STREAM, GROUP, id="0", mkstream=True)
    except redis.ResponseError as exc:
        if "BUSYGROUP" not in str(exc):
            raise
    consumer = f"worker-{uuid.uuid4()}"
    last_sweep = 0.0
    last_claim = 0.0
    last_reconcile = 0.0
    while True:
        now = time.monotonic()
        if now - last_sweep >= 1:
            with SessionLocal() as db:
                for order_id in expire_offers(db):
                    enqueue_dispatch(order_id)
            last_sweep = now
        if now - last_reconcile >= 5:
            with SessionLocal() as db:
                active_offer = db.query(Offer.id).filter(
                    Offer.order_id == Order.id,
                    Offer.status.in_(["PENDING", "ACCEPTED"]),
                ).exists()
                ready_ids = [
                    order_id
                    for (order_id,) in db.query(Order.id).filter(Order.status == "READY", ~active_offer).all()
                ]
            for order_id in ready_ids:
                enqueue_dispatch(order_id)
            last_reconcile = now
        if now - last_claim >= 10:
            try:
                _, abandoned, _ = client.xautoclaim(DISPATCH_STREAM, GROUP, consumer, 30000, start_id="0-0", count=20)
                for message_id, fields in abandoned:
                    with SessionLocal() as db:
                        dispatch_order(db, fields["order_id"])
                    client.xack(DISPATCH_STREAM, GROUP, message_id)
            except redis.ResponseError as exc:
                logger.warning("Could not reclaim pending dispatch entries: %s", exc)
            last_claim = now
        batches = client.xreadgroup(GROUP, consumer, {DISPATCH_STREAM: ">"}, count=20, block=1000)
        for _, messages in batches:
            for message_id, fields in messages:
                try:
                    with SessionLocal() as db:
                        dispatch_order(db, fields["order_id"])
                except Exception:
                    logger.exception("Dispatch failed for order %s", fields.get("order_id"))
                    time.sleep(0.25)
                    enqueue_dispatch(fields["order_id"])
                finally:
                    client.xack(DISPATCH_STREAM, GROUP, message_id)


if __name__ == "__main__":
    run_worker()