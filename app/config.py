import os


DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./foodmunch.db")
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")
JWT_SECRET = os.getenv("JWT_SECRET", "local-only-change-me")
JWT_ALGORITHM = "HS256"
PAYMENT_WEBHOOK_SECRET = os.getenv("PAYMENT_WEBHOOK_SECRET", "whsec_aiopen_r2_test")
ENABLE_EVAL_ACTORS = os.getenv("ENABLE_EVAL_ACTORS", "false").lower() == "true"
DISPATCH_RADIUS_KM = float(os.getenv("DISPATCH_RADIUS_KM", "8"))
OFFER_TTL_SECONDS = 30
LOCATION_TTL_SECONDS = 60
PAYMENT_SIGNATURE_TOLERANCE_SECONDS = 300