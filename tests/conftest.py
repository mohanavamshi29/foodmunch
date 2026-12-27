import os

os.environ["ENABLE_EVAL_ACTORS"] = "true"
os.environ["DATABASE_URL"] = "sqlite:///./foodmunch-test.db"
os.environ["PAYMENT_WEBHOOK_SECRET"] = "whsec_aiopen_r2_test"

import math
import json

import pytest
from fastapi.testclient import TestClient

from app import dispatch, infrastructure, main
from app.db import Base, SessionLocal, engine


class FakePubSub:
    def subscribe(self, channel):
        self.channel = channel

    def get_message(self, ignore_subscribe_messages=True, timeout=0):
        return None

    def close(self):
        return None


class FakeRedis:
    def __init__(self):
        self.positions = {}
        self.values = {}
        self.stream = []

    def geoadd(self, key, values):
        for member, lng, lat in values:
            self.positions[member] = (float(lng), float(lat))

    def setex(self, key, seconds, value):
        self.values[key] = value

    def exists(self, key):
        return key in self.values

    def get(self, key):
        return self.values.get(key)

    def geosearch(self, key, longitude, latitude, radius, unit, sort, count):
        def distance(member):
            lng, lat = self.positions[member]
            return math.hypot((lng - longitude) * 85, (lat - latitude) * 111)

        return [member for member in sorted(self.positions, key=distance) if distance(member) <= radius][:count]

    def xadd(self, key, fields):
        self.stream.append((key, fields))
        return str(len(self.stream))

    def publish(self, channel, message):
        return 0

    def pubsub(self):
        return FakePubSub()


@pytest.fixture
def client(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(infrastructure, "redis_client", lambda: fake)
    monkeypatch.setattr(dispatch, "redis_client", lambda: fake)
    monkeypatch.setattr(main, "redis_client", lambda: fake)
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    with TestClient(main.app) as test_client:
        yield test_client, fake
    Base.metadata.drop_all(bind=engine)