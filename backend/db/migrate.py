import os
from pathlib import Path
from typing import Optional

from alembic import command
from alembic.config import Config

REPO_ROOT = Path(__file__).resolve().parents[2]


def get_sqlalchemy_url(
    database_url: Optional[str] = None,
    db_path: Optional[str] = None,
) -> str:
    raw = database_url
    if not raw and db_path is None:
        raw = os.getenv("DATABASE_URL")

    if raw:
        if raw.startswith("postgres://"):
            return raw.replace("postgres://", "postgresql://", 1)
        if raw.startswith("postgresql://") or raw.startswith("sqlite:"):
            return raw
        # Fallback if a plain filesystem path was passed as database_url.
        return f"sqlite:///{Path(raw).resolve().as_posix()}"

    target = db_path if db_path is not None else os.getenv("JOB_HELPER_DB", "data/tracker.db")
    if target == ":memory:":
        return "sqlite:///:memory:"
    return f"sqlite:///{Path(target).resolve().as_posix()}"


def _build_config(
    database_url: Optional[str] = None,
    db_path: Optional[str] = None,
) -> Config:
    url = get_sqlalchemy_url(database_url=database_url, db_path=db_path)
    if url.startswith("sqlite:///") and url != "sqlite:///:memory:":
        sqlite_file = Path(url.replace("sqlite:///", "", 1))
        sqlite_file.parent.mkdir(parents=True, exist_ok=True)

    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    return cfg


def run_migrations(
    database_url: Optional[str] = None,
    db_path: Optional[str] = None,
    revision: str = "head",
) -> None:
    cfg = _build_config(database_url=database_url, db_path=db_path)
    command.upgrade(cfg, revision)


def downgrade_migrations(
    database_url: Optional[str] = None,
    db_path: Optional[str] = None,
    revision: str = "-1",
) -> None:
    cfg = _build_config(database_url=database_url, db_path=db_path)
    command.downgrade(cfg, revision)
