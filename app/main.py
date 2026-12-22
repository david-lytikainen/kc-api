from contextlib import asynccontextmanager
import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
import uvicorn
from sqlalchemy import Column, inspect, literal, text
from sqlalchemy.schema import CreateColumn, CreateIndex

from app.config import CORS_ORIGIN_LIST, SessionLocal, engine
from app.models import Base, COMMISSION_STATUS_NAMES, ROLE_NAMES, CommissionStatusType, Role
from app.routes import router, s3_lifespan


logger = logging.getLogger(__name__)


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


def sync_schema() -> None:
    logger.info("Starting database schema sync")
    with engine.begin() as connection:
        if connection.dialect.name == "postgresql":
            # Serialize schema changes when multiple API workers start together.
            connection.execute(text("select pg_advisory_xact_lock(1073949075)"))
        elif connection.dialect.name == "sqlite":
            # Start the SQLite transaction before issuing DDL.
            connection.exec_driver_sql("begin")

        Base.metadata.create_all(bind=connection)
        schema = inspect(connection)
        names = connection.dialect.identifier_preparer

        for table_name in ("commission_requests", "gallery_orders"):
            existing = {column["name"] for column in schema.get_columns(table_name)}
            if "customer_confirmed_at" in existing:
                statement = f"alter table {names.quote(table_name)} drop column {names.quote('customer_confirmed_at')}"
                logger.info("Schema sync dropping obsolete column %s.customer_confirmed_at", table_name)
                logger.debug("Schema sync SQL: %s", statement)
                connection.exec_driver_sql(statement)

        for table in Base.metadata.sorted_tables:
            table_name = names.format_table(table)
            existing = {column["name"] for column in schema.get_columns(table.name, schema=table.schema)}
            added = set()

            for column in table.columns:
                if column.name in existing:
                    continue
                if column.primary_key:
                    raise RuntimeError(f"Missing primary key {table_name}.{column.name}. Apply an explicit migration.")

                # The bootstrap step assigns the Inquiry status after seeding the status table.
                nullable = column.nullable or (table.name == "gallery_inquiries" and column.name == "status_id")
                default = column.server_default.arg if column.server_default is not None else None
                if default is None and column.default is not None and column.default.is_scalar:
                    default = literal(column.default.arg, type_=column.type)
                if not nullable and default is None:
                    has_rows = connection.exec_driver_sql(f"select 1 from {table_name} limit 1").first()
                    if has_rows:
                        raise RuntimeError(f"Missing required column {table_name}.{column.name}. Apply a migration with a backfill.")

                new_column = Column(column.name, column.type, nullable=nullable, server_default=default)
                definition = str(CreateColumn(new_column).compile(dialect=connection.dialect))
                for foreign_key in column.foreign_keys:
                    target = foreign_key.column
                    definition += f" references {names.format_table(target.table)} ({names.quote(target.name)})"

                statement = f"alter table {table_name} add column {definition}"
                logger.info("Schema sync adding column %s.%s", table.name, column.name)
                logger.debug("Schema sync SQL: %s", statement)
                connection.exec_driver_sql(statement)
                added.add(column.name)

                if column.unique and not column.index:
                    index_name = names.quote(f"ix_{table.name}_{column.name}")
                    statement = f"create unique index if not exists {index_name} on {table_name} ({names.quote(column.name)})"
                    logger.info("Schema sync adding unique index ix_%s_%s", table.name, column.name)
                    logger.debug("Schema sync SQL: %s", statement)
                    connection.exec_driver_sql(statement)

            for index in table.indexes:
                if added.intersection(column.name for column in index.columns):
                    logger.info("Schema sync adding index %s", index.name)
                    logger.debug("Schema sync SQL: %s", CreateIndex(index, if_not_exists=True).compile(dialect=connection.dialect))
                    connection.execute(CreateIndex(index, if_not_exists=True))
    logger.info("Database schema sync complete")


@asynccontextmanager
async def lifespan(_: FastAPI):
    sync_schema()
    sync_bootstrap_lookup_tables()
    with s3_lifespan():
        yield


def create_app() -> FastAPI:
    app = FastAPI(title="kc-api", lifespan=lifespan)
    app.add_middleware(CORSMiddleware, allow_origins=CORS_ORIGIN_LIST, allow_credentials=True, allow_methods=["*"], allow_headers=["*"])
    app.include_router(router)
    return app


app = create_app()


if __name__ == "__main__":
    uvicorn.run("app.main:create_app", factory=True, host="0.0.0.0", port=8000, reload=True)
