import os
from pathlib import Path
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, DeclarativeBase

BACKEND_DIR=Path(__file__).resolve().parents[1]
DEFAULT_SQLITE_PATH=BACKEND_DIR/"vertex_docs.db"

def database_url():
    """Resolve local SQLite paths and normalize PostgreSQL URLs for psycopg 3."""
    url=os.getenv("DATABASE_URL","").strip()
    if not url:
        return f"sqlite:///{DEFAULT_SQLITE_PATH.as_posix()}"
    if url.startswith("sqlite:///"):
        path=url[len("sqlite:///"):]
        if path and path!=":memory:" and not Path(path).is_absolute():
            return f"sqlite:///{(BACKEND_DIR/path).resolve().as_posix()}"
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url[len("postgresql://"):]
    return url

URL=database_url()
engine=create_engine(URL,connect_args={"check_same_thread":False} if URL.startswith("sqlite") else {},pool_pre_ping=not URL.startswith("sqlite"))
SessionLocal=sessionmaker(bind=engine,autoflush=False,autocommit=False)
class Base(DeclarativeBase): pass
def get_db():
    db=SessionLocal()
    try: yield db
    finally: db.close()


def ensure_local_schema() -> None:
    """Add columns introduced for RAG citations to existing databases (idempotent, additive only)."""
    from sqlalchemy import inspect, text

    wanted = {
        "chat_messages": {"meta": "JSON"},
        "document_chunks": {"page": "INTEGER", "section": "VARCHAR(255)"},
    }
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    with engine.begin() as conn:
        for table, columns in wanted.items():
            if table not in tables:
                continue
            existing = {c["name"] for c in inspector.get_columns(table)}
            for name, ddl in columns.items():
                if name not in existing:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))
