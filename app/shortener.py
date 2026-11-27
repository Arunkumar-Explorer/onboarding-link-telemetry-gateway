import secrets
import string
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

from sqlalchemy.exc import IntegrityError

from app.database import Database
from app.models import Link

BASE62_ALPHABET = string.digits + string.ascii_lowercase + string.ascii_uppercase


def encode_base62(number: int) -> str:
    if number < 0:
        raise ValueError("Base62 input must be non-negative")
    if number == 0:
        return BASE62_ALPHABET[0]
    encoded = ""
    while number:
        number, remainder = divmod(number, 62)
        encoded = BASE62_ALPHABET[remainder] + encoded
    return encoded


def generate_short_code(length: int = 7) -> str:
    return "".join(secrets.choice(BASE62_ALPHABET) for _ in range(length))


def validate_target_url(target_url: str) -> None:
    parsed = urlparse(target_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("target_url must be an absolute HTTP or HTTPS URL")


def create_link(
    database: Database,
    target_url: str,
    custom_alias: str | None = None,
    expires_in_seconds: int | None = None,
    max_clicks: int | None = None,
    tenant_id: str | None = None,
) -> tuple[Link | None, bool]:
    validate_target_url(target_url)
    expires_at = (
        datetime.now(timezone.utc) + timedelta(seconds=expires_in_seconds)
        if expires_in_seconds is not None
        else None
    )
    attempts = 1 if custom_alias else 10
    for _ in range(attempts):
        code = custom_alias or generate_short_code()
        try:
            link = database.create_link(code, target_url, expires_at, max_clicks, tenant_id)
            return link, True
        except IntegrityError:
            if custom_alias:
                return None, False
    return None, False
