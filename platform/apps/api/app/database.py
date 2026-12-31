from pathlib import Path
import os
from threading import Lock
from weakref import WeakSet

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, sessionmaker

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = ROOT / "data" / "platform-local.db"
DATABASE_URL = os.getenv("PLATFORM_DATABASE_URL", f"sqlite:///{DEFAULT_DB}")


class Base(DeclarativeBase):
    pass


def make_engine(url: str = DATABASE_URL):
    if url.startswith("sqlite:///") and ":memory:" not in url:
        Path(url.removeprefix("sqlite:///")).parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(url, connect_args={"check_same_thread": False} if url.startswith("sqlite") else {})
    if url.startswith("sqlite"):
        @event.listens_for(engine, "connect")
        def _fk(dbapi_connection, _record):
            dbapi_connection.execute("PRAGMA foreign_keys=ON")
    return engine


engine = make_engine()
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


_schema_lock = Lock()
_initialized = WeakSet()


def ensure_schema(bind):
    """Create missing MCP tables once per database engine, including on the first write."""
    from app import models  # noqa: F401 - register all four tables before create_all
    with _schema_lock:
        if bind not in _initialized:
            Base.metadata.create_all(bind)
            _initialized.add(bind)
