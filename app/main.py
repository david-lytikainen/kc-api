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
        session.commit()


def sync_gallery_reservation_columns() -> None:
    with engine.begin() as connection:
        connection.execute(text("alter table gallery_items add column if not exists reservation_expires_at timestamptz"))
        connection.execute(text("alter table gallery_items add column if not exists reserved_checkout_session_id varchar(255)"))
        connection.execute(text("create index if not exists ix_gallery_items_reservation_expires_at on gallery_items (reservation_expires_at)"))


@asynccontextmanager
async def lifespan(_: FastAPI):
    Base.metadata.create_all(bind=engine)
    sync_gallery_reservation_columns()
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
