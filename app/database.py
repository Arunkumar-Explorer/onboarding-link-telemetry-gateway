import hashlib
import hmac
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import create_engine, select, update
from sqlalchemy.orm import Session, sessionmaker

from app.models import Base, ClickEvent, Link, Tenant


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Database:
    def __init__(self, url: str) -> None:
        options: dict[str, Any] = {"pool_pre_ping": True}
        if url.startswith("sqlite"):
            options["connect_args"] = {"check_same_thread": False}
        self.engine = create_engine(url, **options)
        self.session_factory = sessionmaker(bind=self.engine, expire_on_commit=False)
        Base.metadata.create_all(self.engine)

    def create_link(
        self,
        short_code: str,
        target_url: str,
        expires_at: datetime | None,
        max_clicks: int | None,
        tenant_id: str | None = None,
    ) -> Link:
        with self.session_factory() as session:
            link = Link(
                short_code=short_code,
                target_url=target_url,
                created_at=utc_now(),
                expires_at=expires_at,
                max_clicks=max_clicks,
                tenant_id=tenant_id,
            )
            session.add(link)
            session.commit()
            session.refresh(link)
            return link

    def get_link(self, short_code: str) -> Link | None:
        with self.session_factory() as session:
            return session.scalar(select(Link).where(Link.short_code == short_code))

    def list_links(self) -> list[Link]:
        with self.session_factory() as session:
            return list(session.scalars(select(Link).order_by(Link.created_at.desc())))

    def consume_click(self, short_code: str, now: datetime) -> Link | None:
        with self.session_factory() as session:
            statement = (
                update(Link)
                .where(
                    Link.short_code == short_code,
                    Link.revoked.is_(False),
                    (Link.expires_at.is_(None)) | (Link.expires_at > now),
                    (Link.max_clicks.is_(None)) | (Link.click_count < Link.max_clicks),
                )
                .values(click_count=Link.click_count + 1)
            )
            result = session.execute(statement)
            session.commit()
            if result.rowcount != 1:
                return None
            return session.scalar(select(Link).where(Link.short_code == short_code))

    def revoke(self, short_code: str) -> bool:
        with self.session_factory() as session:
            result = session.execute(
                update(Link).where(Link.short_code == short_code, Link.revoked.is_(False)).values(revoked=True)
            )
            session.commit()
            return result.rowcount == 1

    def add_click_event(self, values: dict[str, Any]) -> None:
        with self.session_factory() as session:
            session.add(ClickEvent(**values))
            session.commit()

    def analytics_events(self, short_code: str) -> list[ClickEvent]:
        with self.session_factory() as session:
            return list(
                session.scalars(
                    select(ClickEvent)
                    .where(ClickEvent.short_code == short_code)
                    .order_by(ClickEvent.timestamp.asc())
                )
            )

    def create_tenant(self, name: str, api_key_hash: str) -> Tenant:
        with self.session_factory() as session:
            tenant = Tenant(id=str(uuid.uuid4()), name=name, api_key_hash=api_key_hash, created_at=utc_now())
            session.add(tenant)
            session.commit()
            session.refresh(tenant)
            return tenant

    def has_api_key_hash(self, candidate: str) -> bool:
        with self.session_factory() as session:
            return session.scalar(select(Tenant.id).where(Tenant.api_key_hash == candidate)) is not None

    def reset(self) -> None:
        with self.session_factory() as session:
            session.query(ClickEvent).delete()
            session.query(Link).delete()
            session.query(Tenant).delete()
            session.commit()


def hash_api_key(key: str, secret: str) -> str:
    return hmac.new(secret.encode(), key.encode(), hashlib.sha256).hexdigest()
