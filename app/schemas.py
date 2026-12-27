from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class ItemIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    quantity: int = Field(ge=1, le=50)
    unit_price: Decimal = Field(gt=0, max_digits=9, decimal_places=2)


class OrderCreate(BaseModel):
    restaurant_id: str
    items: list[ItemIn] = Field(min_length=1, max_length=30)
    delivery_lat: float = Field(ge=-90, le=90)
    delivery_lng: float = Field(ge=-180, le=180)


class StatusUpdate(BaseModel):
    status: Literal["READY", "PICKED_UP", "DELIVERED", "CANCELLED"]


class LocationPing(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)
    heading: float | None = Field(default=None, ge=0, lt=360)
    speed_mps: float | None = Field(default=None, ge=0, le=80)


class SupportQuestion(BaseModel):
    question: str = Field(min_length=3, max_length=500)
    order_id: str | None = None


class EvalActorsRequest(BaseModel):
    riders: int = Field(ge=0, le=500)
    restaurants: int = Field(ge=0, le=100)
    customers: int = Field(ge=0, le=500)
    near: dict[str, float]
    rider_capacity: int = Field(default=2, ge=1, le=20)


class ErrorBody(BaseModel):
    error: dict


class OrderOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    status: str
    total: float