"""Pytest fixtures for M1 database, knowledge provider, and history importer tests."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Iterator

import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.core.importer import ChatHistoryImporter
from app.db.database import Database
from app.knowledge.provider import SQLiteKnowledgeProvider


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "test_wechat_ai_cs.db"


@pytest.fixture
def db(db_path: Path) -> Iterator[Database]:
    database = Database(db_path)
    try:
        yield database
    finally:
        database.close()


@pytest.fixture
def kb_provider(db: Database) -> SQLiteKnowledgeProvider:
    return SQLiteKnowledgeProvider(db)


@pytest.fixture
def importer(
    db: Database, kb_provider: SQLiteKnowledgeProvider
) -> ChatHistoryImporter:
    return ChatHistoryImporter(db, kb_provider)
