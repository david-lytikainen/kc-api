from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
import uvicorn
from sqlalchemy import text

from app.config import CORS_ORIGIN_LIST, SessionLocal, engine
from app.models import Base, COMMISSION_STATUS_NAMES, ROLE_NAMES, CommissionStatusType, Role
from app.routes import router


def sync_bootstrap_lookup_tables() -> None:
    with SessionLocal() as session:
        existing_role_names = set(session.scalars(text("select name from roles")).all())
        for role_name in ROLE_NAMES:
            if role_name not in existing_role_names:
                session.add(Role(name=role_name))
        existing_status_names = set(session.scalars(text("select name from commission_statuses")).all())
        for status_name in COMMISSION_STATUS_NAMES:
            if status_name not in existing_status_names:
                session.add(CommissionStatusType(name=status_name))
        session.flush()

        # Normalize databases created before the status labels were capitalized.
        # Gallery payments have their own Ordered stage, while commissions move
        # directly into In Progress after payment.
        status_id = {name: session.scalar(text("select id from commission_statuses where name = :name"), {"name": name}) for name in COMMISSION_STATUS_NAMES}
        session.execute(text("update gallery_inquiries set status_id = :status_id where status_id is null"), {"status_id": status_id["Inquiry"]})
        commission_migrations = {
            "submitted": "Submitted",
            "quoted": "Payment",
            "accepted": "In Progress",
            "in_progress": "In Progress",
            "shipped": "Shipped",
            "delivered": "Delivered",
        }
        for old_name, new_name in commission_migrations.items():
            if status_id.get(new_name):
                session.execute(text("update commission_requests set status_id = :new_id where status_id in (select id from commission_statuses where name = :old_name)"), {"new_id": status_id[new_name], "old_name": old_name})

        gallery_migrations = {
            "submitted": "Payment",
            "quoted": "Payment",
            "accepted": "Ordered",
            "in_progress": "Ordered",
            "shipped": "Shipped",
            "delivered": "Delivered",
        }
        for old_name, new_name in gallery_migrations.items():
            if status_id.get(new_name):
                session.execute(text("update gallery_orders set status_id = :new_id where status_id in (select id from commission_statuses where name = :old_name)"), {"new_id": status_id[new_name], "old_name": old_name})

        session.execute(text("delete from commission_statuses where name in ('submitted', 'quoted', 'accepted', 'in_progress', 'shipped', 'delivered') and id not in (select status_id from commission_requests where status_id is not null) and id not in (select status_id from gallery_orders where status_id is not null) and id not in (select status_id from gallery_inquiries where status_id is not null)"))
        session.commit()


def sync_gallery_reservation_columns() -> None:
    with engine.begin() as connection:
        connection.execute(text("alter table gallery_items add column if not exists reservation_expires_at timestamptz"))
        connection.execute(text("alter table gallery_items add column if not exists reserved_checkout_session_id varchar(255)"))
        connection.execute(text("create index if not exists ix_gallery_items_reservation_expires_at on gallery_items (reservation_expires_at)"))


def sync_order_wizard_columns() -> None:
    with engine.begin() as connection:
        connection.execute(text("alter table commission_requests add column if not exists tracking_link varchar(2048)"))
        connection.execute(text("alter table gallery_orders add column if not exists tracking_link varchar(2048)"))
        connection.execute(text("alter table gallery_inquiries add column if not exists status_id integer"))
        connection.execute(text("create table if not exists order_quote_items (id integer primary key generated always as identity, order_number varchar(6) not null, label varchar(255) not null, amount_cents integer not null, display_order integer not null default 0, created_at timestamptz not null default now(), updated_at timestamptz not null default now())"))
        connection.execute(text("update gallery_inquiries set status_id = (select id from commission_statuses where name = 'Inquiry') where status_id is null"))
        connection.execute(text("create index if not exists ix_gallery_inquiries_status_id on gallery_inquiries (status_id)"))
        connection.execute(text("create index if not exists ix_order_quote_items_order_number on order_quote_items (order_number)"))


@asynccontextmanager
async def lifespan(_: FastAPI):
    Base.metadata.create_all(bind=engine)
    sync_gallery_reservation_columns()
    sync_order_wizard_columns()
    sync_bootstrap_lookup_tables()
    yield


def create_app() -> FastAPI:
    app = FastAPI(title="kc-api", lifespan=lifespan)
    app.add_middleware(CORSMiddleware, allow_origins=CORS_ORIGIN_LIST, allow_credentials=True, allow_methods=["*"], allow_headers=["*"])
    app.include_router(router)
    return app


app = create_app()


if __name__ == "__main__":
    uvicorn.run("app.main:create_app", factory=True, host="0.0.0.0", port=8000, reload=True)
