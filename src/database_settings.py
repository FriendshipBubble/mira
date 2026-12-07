"""Shared MySQL configuration without importing Discord/API credentials."""

import os

from dotenv import load_dotenv
from sqlalchemy import Engine, create_engine
from sqlalchemy.engine import URL, make_url


def get_database_url(value: str | None = None) -> URL:
    load_dotenv()
    value = value or os.getenv("DATABASE_URL")
    if not value:
        raise ValueError("DATABASE_URL is required; configure a mysql+pymysql:// connection URL")
    try:
        url = make_url(value)
    except Exception:
        raise ValueError("DATABASE_URL must be a valid MySQL connection URL") from None
    if url.drivername != "mysql+pymysql" or not url.database:
        raise ValueError("DATABASE_URL must use mysql+pymysql:// and specify a database name")
    return url.update_query_dict({"charset": "utf8mb4"})


def create_database_engine(value: str | None = None) -> Engine:
    return create_engine(
        get_database_url(value),
        pool_pre_ping=True,
        pool_recycle=1800,
        hide_parameters=True,
        connect_args={"init_command": "SET time_zone = '+00:00'", "connect_timeout": 10},
    )
