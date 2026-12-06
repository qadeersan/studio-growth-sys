"""Keys and connections, read from the environment. `.env.example` lists them all."""
import os

DEMO = os.getenv("DEMO") == "1"
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://postgres@localhost:54329/studio_growth")
PUBLIC_URL = os.getenv("PUBLIC_URL", "http://localhost:8000").rstrip("/")
SECRET_KEY = os.getenv("SECRET_KEY", "demo-only" if DEMO else "")

OPERATOR_NAME = os.getenv("OPERATOR_NAME", "Your Company")
OPERATOR_ADDRESS = os.getenv("OPERATOR_ADDRESS", "Your mailing address")
OPERATOR_EMAIL = os.getenv("OPERATOR_EMAIL", "operator@example.com")

TWILIO_ACCOUNT_SID = os.getenv("TWILIO_ACCOUNT_SID", "")
TWILIO_AUTH_TOKEN = os.getenv("TWILIO_AUTH_TOKEN", "")
TWILIO_VOICE_FALLBACK_URL = os.getenv("TWILIO_VOICE_FALLBACK_URL", "")

ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
SORTING_MODEL = os.getenv("SORTING_MODEL", "claude-haiku-5-5")

AWS_REGION = os.getenv("AWS_REGION", "ca-central-1")
SES_WEBHOOK_SECRET = os.getenv("SES_WEBHOOK_SECRET", "")
SES_SNS_TOPIC_ARN = os.getenv("SES_SNS_TOPIC_ARN", "")

HEALTHCHECK_URL = os.getenv("HEALTHCHECK_URL", "")

REQUIRED = ["DATABASE_URL", "PUBLIC_URL", "SECRET_KEY", "OPERATOR_NAME", "OPERATOR_ADDRESS", "OPERATOR_EMAIL",
            "TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "ANTHROPIC_API_KEY",
            "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "SES_WEBHOOK_SECRET", "SES_SNS_TOPIC_ARN"]


def missing() -> list[str]:
    return [] if DEMO else [k for k in REQUIRED if not os.getenv(k)]
