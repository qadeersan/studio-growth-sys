"""Twilio and Amazon SES. Only gate.py sends through this file, so a new text provider changes this file and its webhooks."""
from functools import lru_cache
from uuid import uuid4

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError, ConnectTimeoutError, EndpointConnectionError
from requests.exceptions import ConnectTimeout
from twilio.base.exceptions import TwilioRestException
from twilio.http.http_client import TwilioHttpClient
from twilio.rest import Client

from . import config


class Rejected(Exception):
    """The provider definitely did not send it."""
    def __init__(self, reason: str, code: int = 0):
        super().__init__(reason)
        self.code = code


class TryLater(Exception):
    """Rate limited or never connected: safe to send again."""


def twilio(subaccount: str | None = None) -> Client:
    return Client(config.TWILIO_ACCOUNT_SID, config.TWILIO_AUTH_TOKEN, subaccount, http_client=TwilioHttpClient(timeout=10))


@lru_cache
def twilio_token(subaccount: str) -> str:
    """Subaccounts sign webhooks with their own token. Looked up, so a new Studio adds no new secret to store."""
    return twilio().api.accounts(subaccount).fetch().auth_token


def ses():
    return boto3.client("sesv2", region_name=config.AWS_REGION,
                        config=Config(connect_timeout=5, read_timeout=15, retries={"total_max_attempts": 1}))


def send_text(studio, to: str, body: str) -> str:
    if config.DEMO:
        return f"demo-{uuid4().hex}"
    if not studio.phone_number:
        raise Rejected("this Studio has no phone number yet")
    try:
        return twilio(studio.twilio_sid).messages.create(
            to=to, from_=studio.phone_number, body=body, status_callback=f"{config.PUBLIC_URL}/twilio/status").sid
    except TwilioRestException as e:
        if e.status == 429:
            raise TryLater from e
        if e.status < 500:
            raise Rejected(f"Twilio {e.code}", e.code or 0) from e
        raise
    except ConnectTimeout as e:
        raise TryLater from e


def send_email(studio, to: str, subject: str, body: str, unsubscribe: str | None) -> str:
    if config.DEMO:
        return f"demo-{uuid4().hex}"
    headers = [{"Name": "List-Unsubscribe", "Value": f"<{unsubscribe}>"},
               {"Name": "List-Unsubscribe-Post", "Value": "List-Unsubscribe=One-Click"}] if unsubscribe else []
    tenant = {"TenantName": studio.ses_tenant, "ConfigurationSetName": studio.ses_tenant} if studio.ses_tenant else {}
    try:
        return ses().send_email(
            FromEmailAddress=f'"{studio.cfg.name}" <{studio.cfg.email_from}>', ReplyToAddresses=[studio.cfg.owner_email],
            Destination={"ToAddresses": [to]}, **tenant,
            Content={"Simple": {"Subject": {"Data": subject}, "Body": {"Text": {"Data": body}}, "Headers": headers}})["MessageId"]
    except ClientError as e:
        if e.response["Error"]["Code"] in ("TooManyRequestsException", "ThrottlingException"):
            raise TryLater from e
        if e.response["ResponseMetadata"]["HTTPStatusCode"] < 500:
            raise Rejected(f"SES {e.response['Error']['Code']}") from e
        raise
    except (ConnectTimeoutError, EndpointConnectionError) as e:
        raise TryLater from e
