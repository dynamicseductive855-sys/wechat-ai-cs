"""Knowledge base and preset pack package for wechat-ai-cs."""

from app.knowledge.presets import PRESET_PACKS, import_preset_pack, list_presets
from app.knowledge.provider import (
    KnowledgeProvider,
    SQLiteKnowledgeProvider,
    compute_kb_dedup_hash,
    decode_document_bytes,
    extract_query_tokens,
    parse_document_chunks,
    sanitize_fts_query,
    tokenize_zh,
)

__all__ = [
    "KnowledgeProvider",
    "SQLiteKnowledgeProvider",
    "tokenize_zh",
    "extract_query_tokens",
    "sanitize_fts_query",
    "compute_kb_dedup_hash",
    "decode_document_bytes",
    "parse_document_chunks",
    "PRESET_PACKS",
    "list_presets",
    "import_preset_pack",
]
