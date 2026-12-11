from collections.abc import Generator

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker


class Base(DeclarativeBase):
    pass


class Database:
    def __init__(self, url: str):
        connect_args = {"check_same_thread": False} if url.startswith("sqlite") else {}
        self.engine = create_engine(url, connect_args=connect_args, future=True)
        if url.startswith("sqlite"):
            event.listen(self.engine, "connect", self._enable_sqlite_foreign_keys)
        self.session_factory = sessionmaker(self.engine, expire_on_commit=False, class_=Session)

    @staticmethod
    def _enable_sqlite_foreign_keys(dbapi_connection, _connection_record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    def create_all(self) -> None:
        from app import models  # noqa: F401

        Base.metadata.create_all(self.engine)
        self._migrate_sqlite_schema()

    def _migrate_sqlite_schema(self) -> None:
        if self.engine.dialect.name != "sqlite":
            return
        additions = {
            "warehouses": {
                "charge_target_percent": "FLOAT NOT NULL DEFAULT 100.0",
            },
            "missions": {
                "execution_state": "VARCHAR(25) NOT NULL DEFAULT 'CREATED'",
            },
            "grid_cells": {
                "restricted": "BOOLEAN NOT NULL DEFAULT 0",
            },
            "robots": {
                "initial_x": "INTEGER",
                "initial_y": "INTEGER",
                "energy_per_cell": "FLOAT NOT NULL DEFAULT 1.0",
                "execution_state": "VARCHAR(30) NOT NULL DEFAULT 'IDLE'",
                "current_path_json": "TEXT NOT NULL DEFAULT '[]'",
                "target_x": "INTEGER",
                "target_y": "INTEGER",
                "max_payload_weight": "FLOAT",
            },
            "dynamic_environment_events": {
                "affected_cells_json": "TEXT NOT NULL DEFAULT '[]'",
                "previous_state_json": "TEXT NOT NULL DEFAULT '{}'",
                "new_state_json": "TEXT NOT NULL DEFAULT '{}'",
            },
        }
        with self.engine.begin() as connection:
            inspector = inspect(connection)
            for table_name, columns in additions.items():
                existing = {column["name"] for column in inspector.get_columns(table_name)}
                for column_name, definition in columns.items():
                    if column_name not in existing:
                        connection.execute(
                            text(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {definition}")
                        )
            connection.execute(text("UPDATE robots SET initial_x = x WHERE initial_x IS NULL"))
            connection.execute(text("UPDATE robots SET initial_y = y WHERE initial_y IS NULL"))

    def session(self) -> Generator[Session, None, None]:
        db = self.session_factory()
        try:
            yield db
        finally:
            db.close()
