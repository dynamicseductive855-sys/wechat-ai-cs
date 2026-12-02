"""KnowledgeProvider abstraction and SQLite FTS5 Chinese search implementation."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import math
import re
import sqlite3
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Sequence

from app.db.database import Database, VALID_ITEM_TYPES, _normalize_account_id

logger = logging.getLogger(__name__)

SUPPORTED_DOC_EXTENSIONS = frozenset({".md", ".markdown", ".txt", ".csv", ".json"})
MAX_CHUNK_CHARS = 500
MAX_QUERY_TOKENS = 48
MAX_SEARCH_TOKENS = 4800
MAX_LIKE_BATCH_TERMS = 32

CJK_BLOCK_RE = re.compile(r"[\u4e00-\u9fff]+")
ASCII_TOKEN_RE = re.compile(r"[A-Za-z0-9]+")
_SYMBOL_TERM_RE = re.compile(
    r"(?:"
    r"(?:_+|\.(?!\.))[A-Za-z0-9]+(?:(?:[._-]|/|\++|#+)[A-Za-z0-9]+)*[+#%_]*"
    r"|"
    r"[A-Za-z0-9]+(?:(?:[._-]|/|\++|#+)[A-Za-z0-9]+)+[+#%_]*"
    r"|"
    r"[A-Za-z0-9]+[+#%_]+"
    r")"
)
ZH_STOP_UNIGRAMS = frozenset("的了吗呢啊吧呀嘛哦哈嗯哎我你他她它是这那有在和与及就都也很太请怎什")

_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？.!?\n])")

_CSV_Q_KEYS = ("question", "q", "title", "问", "问题", "客户问题", "提问", "标题")
_CSV_A_KEYS = ("answer", "a", "content", "答", "回答", "回复", "标准回答", "答案", "内容")
_CSV_TAG_KEYS = ("tags", "tag", "标签", "分类")
_CSV_TYPE_KEYS = ("item_type", "type", "类型")


def tokenize_zh(text: str) -> str:
    """Tokenize text into lowercase ASCII tokens plus CJK unigrams and bigrams."""
    if not text:
        return ""
    tokens: list[str] = []
    for m in ASCII_TOKEN_RE.finditer(text):
        tokens.append(m.group(0).lower())
    for m in CJK_BLOCK_RE.finditer(text):
        block = m.group(0)
        for ch in block:
            tokens.append(ch)
        for i in range(len(block) - 1):
            tokens.append(block[i : i + 2])
    return " ".join(tokens)


def _clamp_token_budget(max_tokens: int | None) -> int | None:
    """统一 token 预算上限（审查 #10）：任何入口都不允许超过 MAX_SEARCH_TOKENS。"""
    if max_tokens is None:
        return None
    try:
        value = int(max_tokens)
    except (TypeError, ValueError):
        return MAX_SEARCH_TOKENS
    return max(1, min(value, MAX_SEARCH_TOKENS))


def extract_query_tokens(
    query: str,
    max_tokens: int | None = MAX_SEARCH_TOKENS,
) -> list[str]:
    """Extract deduplicated search tokens prioritizing ASCII, CJK bigrams, and unigrams."""
    max_tokens = _clamp_token_budget(max_tokens)
    clean = (query or "").replace("\x00", "")
    if not clean or (max_tokens is not None and max_tokens <= 0):
        return []
    seen: set[str] = set()
    ascii_tokens: list[str] = []
    bigram_tokens: list[str] = []
    single_block_unigrams: list[str] = []
    unigram_tokens: list[str] = []

    def _add_to(bucket: list[str], tok: str) -> None:
        if tok and tok not in seen:
            seen.add(tok)
            bucket.append(tok)

    for m in ASCII_TOKEN_RE.finditer(clean):
        _add_to(ascii_tokens, m.group(0).lower())

    cjk_blocks = [m.group(0) for m in CJK_BLOCK_RE.finditer(clean)]
    for block in cjk_blocks:
        if len(block) == 1:
            if block not in ZH_STOP_UNIGRAMS:
                _add_to(single_block_unigrams, block)
        else:
            for i in range(len(block) - 1):
                _add_to(bigram_tokens, block[i : i + 2])

    for block in cjk_blocks:
        for ch in block:
            if ch not in ZH_STOP_UNIGRAMS:
                _add_to(unigram_tokens, ch)

    if (
        not ascii_tokens
        and not bigram_tokens
        and not single_block_unigrams
        and not unigram_tokens
    ):
        fallback_unigrams: list[str] = []
        for block in cjk_blocks:
            for ch in block:
                _add_to(fallback_unigrams, ch)
        return fallback_unigrams[:max_tokens] if max_tokens is not None else fallback_unigrams

    primary = ascii_tokens + bigram_tokens + single_block_unigrams
    combined = primary + unigram_tokens if len(primary) <= MAX_QUERY_TOKENS else primary
    return combined[:max_tokens] if max_tokens is not None else combined


def _tokens_to_fts_match(tokens: Sequence[str]) -> str:
    quoted: list[str] = []
    for tok in tokens:
        safe = tok.replace('"', '""').strip()
        if safe:
            quoted.append(f'"{safe}"')
    return " OR ".join(quoted)


def sanitize_fts_query(query: str, max_tokens: int | None = MAX_SEARCH_TOKENS) -> str:
    """Convert raw user query into a safe quoted OR FTS5 MATCH expression."""
    tokens = extract_query_tokens(query, max_tokens=max_tokens)
    return _tokens_to_fts_match(tokens) if tokens else ""


def build_fts_query_batches(
    query: str,
    batch_size: int = MAX_QUERY_TOKENS,
    max_tokens: int | None = MAX_SEARCH_TOKENS,
) -> list[str]:
    """Split extracted query tokens into bounded OR FTS5 MATCH batches."""
    tokens = extract_query_tokens(query, max_tokens=max_tokens)
    if not tokens:
        return []
    step = max(1, batch_size)
    batches: list[str] = []
    for i in range(0, len(tokens), step):
        expr = _tokens_to_fts_match(tokens[i : i + step])
        if expr:
            batches.append(expr)
    return batches


def compute_kb_dedup_hash(
    account_id: str,
    item_type: str,
    title: str,
    content: str,
) -> str:
    raw = f"{account_id.strip()}\n{item_type.strip()}\n{title.strip()}\n{content.strip()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def decode_document_bytes(raw: str | bytes) -> str:
    """Decode uploaded bytes safely using UTF-8-SIG then GB18030 fallback."""
    if isinstance(raw, str):
        return raw.lstrip("\ufeff")
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(enc).lstrip("\ufeff")
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace").lstrip("\ufeff")


def _split_long_text(body: str, max_chars: int = MAX_CHUNK_CHARS) -> list[str]:
    text = (body or "").strip()
    if not text:
        return []
    if len(text) <= max_chars:
        return [text]

    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    chunks: list[str] = []
    buf = ""

    def _flush_buf() -> None:
        nonlocal buf
        if buf.strip():
            chunks.append(buf.strip())
        buf = ""

    for para in paragraphs:
        if len(para) <= max_chars:
            if not buf:
                buf = para
            elif len(buf) + 2 + len(para) <= max_chars:
                buf = f"{buf}\n\n{para}"
            else:
                _flush_buf()
                buf = para
        else:
            _flush_buf()
            sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(para) if s.strip()]
            sbuf = ""
            for sent in sentences:
                if len(sent) <= max_chars:
                    if not sbuf:
                        sbuf = sent
                    else:
                        sep = "" if sbuf[-1] in "。！？.!?" else "\n"
                        if len(sbuf) + len(sep) + len(sent) <= max_chars:
                            sbuf = f"{sbuf}{sep}{sent}"
                        else:
                            chunks.append(sbuf.strip())
                            sbuf = sent
                else:
                    if sbuf.strip():
                        chunks.append(sbuf.strip())
                        sbuf = ""
                    for i in range(0, len(sent), max_chars):
                        part = sent[i : i + max_chars].strip()
                        if part:
                            chunks.append(part)
            if sbuf.strip():
                chunks.append(sbuf.strip())

    _flush_buf()
    return chunks


def _lookup_ci(row_map: dict[str, str], keys: tuple[str, ...]) -> str:
    for key in keys:
        if key in row_map and row_map[key].strip():
            return row_map[key].strip()
    return ""


def parse_document_chunks(
    filename: str,
    raw_content: str | bytes,
    default_item_type: str = "doc",
) -> list[dict[str, str]]:
    """Parse .md/.markdown/.txt/.csv/.json documents into <=500-char knowledge chunks."""
    if default_item_type not in VALID_ITEM_TYPES:
        raise ValueError(f"无效的 item_type: {default_item_type}")

    path = Path(filename)
    ext = path.suffix.lower()
    stem = path.stem or "文档"
    if ext not in SUPPORTED_DOC_EXTENSIONS:
        raise ValueError(
            f"不支持的文件格式: {ext or '未知'}，仅支持 .md/.txt/.csv/.json"
        )

    text = decode_document_bytes(raw_content)
    if not text.strip():
        raise ValueError("文件内容为空，未提取到有效知识内容")

    text = text.replace("\r\n", "\n").replace("\r", "\n")
    chunks: list[dict[str, str]] = []

    if ext in {".md", ".markdown"}:
        current_heading = stem
        body_lines: list[str] = []
        headings_seen: list[str] = []

        def _emit_section(heading: str, lines: list[str]) -> None:
            body = "\n".join(lines).strip()
            if not body:
                return
            for part in _split_long_text(body, MAX_CHUNK_CHARS):
                chunks.append(
                    {
                        "item_type": default_item_type,
                        "title": heading,
                        "content": part,
                        "tags": stem,
                    }
                )

        for line in text.splitlines():
            m = _MD_HEADING_RE.match(line.strip())
            if m:
                _emit_section(current_heading, body_lines)
                current_heading = m.group(2).strip() or stem
                headings_seen.append(current_heading)
                body_lines = []
            else:
                body_lines.append(line)
        _emit_section(current_heading, body_lines)

        if not chunks and headings_seen:
            for h in headings_seen:
                for part in _split_long_text(h, MAX_CHUNK_CHARS):
                    chunks.append(
                        {
                            "item_type": default_item_type,
                            "title": h,
                            "content": part,
                            "tags": stem,
                        }
                    )

    elif ext == ".txt":
        parts = _split_long_text(text, MAX_CHUNK_CHARS)
        for idx, part in enumerate(parts, 1):
            title = stem if len(parts) == 1 else f"{stem} - 片段{idx}"
            chunks.append(
                {
                    "item_type": default_item_type,
                    "title": title,
                    "content": part,
                    "tags": stem,
                }
            )

    elif ext == ".csv":
        reader = csv.DictReader(io.StringIO(text))
        if not reader.fieldnames:
            raise ValueError("CSV 表头为空，无法解析")
        for row_idx, raw_row in enumerate(reader, 1):
            row_map = {
                str(k).strip().lower(): (str(v) if v is not None else "")
                for k, v in raw_row.items()
                if k is not None
            }
            q = _lookup_ci(row_map, _CSV_Q_KEYS)
            a = _lookup_ci(row_map, _CSV_A_KEYS)
            row_tags = _lookup_ci(row_map, _CSV_TAG_KEYS) or stem
            raw_type = _lookup_ci(row_map, _CSV_TYPE_KEYS).lower()

            if q and a:
                row_type = (
                    raw_type
                    if raw_type in VALID_ITEM_TYPES
                    else ("faq" if default_item_type == "doc" else default_item_type)
                )
                for part in _split_long_text(a, MAX_CHUNK_CHARS):
                    chunks.append(
                        {
                            "item_type": row_type,
                            "title": q,
                            "content": part,
                            "tags": row_tags,
                        }
                    )
            else:
                serialized = " | ".join(
                    f"{str(k).strip()}: {str(v).strip()}"
                    for k, v in raw_row.items()
                    if k and v is not None and str(v).strip()
                )
                if not serialized:
                    continue
                for part in _split_long_text(serialized, MAX_CHUNK_CHARS):
                    chunks.append(
                        {
                            "item_type": default_item_type,
                            "title": f"{stem} 第{row_idx}行",
                            "content": part,
                            "tags": row_tags,
                        }
                    )

    elif ext == ".json":
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"JSON 格式无效，无法解析: {exc}") from exc

        records: list[Any]
        if isinstance(data, dict):
            unwrapped = None
            for k in ("items", "data", "records", "faqs", "knowledge"):
                if isinstance(data.get(k), list):
                    unwrapped = data[k]
                    break
            if unwrapped is not None:
                records = unwrapped
            else:
                lower_keys = {str(k).strip().lower() for k in data.keys() if k is not None}
                if lower_keys & set(_CSV_A_KEYS):
                    records = [data]
                else:
                    records = [
                        {
                            "title": str(k),
                            "content": v if isinstance(v, str) else json.dumps(v, ensure_ascii=False),
                        }
                        for k, v in data.items()
                    ]
        elif isinstance(data, list):
            records = data
        else:
            raise ValueError("JSON 必须是对象或数组")

        for idx, elem in enumerate(records, 1):
            if isinstance(elem, dict):
                elem_map = {
                    str(k).strip().lower(): (
                        str(v) if isinstance(v, (str, int, float, bool)) else json.dumps(v, ensure_ascii=False)
                    )
                    for k, v in elem.items()
                    if k is not None and v is not None
                }
                q = _lookup_ci(elem_map, _CSV_Q_KEYS)
                a = _lookup_ci(elem_map, _CSV_A_KEYS)
                row_tags = _lookup_ci(elem_map, _CSV_TAG_KEYS) or stem
                raw_type = _lookup_ci(elem_map, _CSV_TYPE_KEYS).lower()
                if a:
                    row_type = (
                        raw_type
                        if raw_type in VALID_ITEM_TYPES
                        else ("faq" if q and default_item_type == "doc" else default_item_type)
                    )
                    title = q or f"{stem} #{idx}"
                    content_text = a
                else:
                    row_type = raw_type if raw_type in VALID_ITEM_TYPES else default_item_type
                    title = q or f"{stem} #{idx}"
                    content_text = json.dumps(elem, ensure_ascii=False)
            else:
                row_type = default_item_type
                row_tags = stem
                title = f"{stem} #{idx}"
                content_text = str(elem).strip()

            if not content_text.strip():
                continue
            for part in _split_long_text(content_text, MAX_CHUNK_CHARS):
                chunks.append(
                    {
                        "item_type": row_type,
                        "title": title,
                        "content": part,
                        "tags": row_tags,
                    }
                )

    if not chunks:
        raise ValueError("文件内容为空，未提取到有效知识条目")
    return chunks


class KnowledgeProvider(ABC):
    """Abstract interface for knowledge storage and dual retrieval."""

    @abstractmethod
    def add_item(
        self,
        account_id: str,
        item_type: str,
        title: str,
        content: str,
        tags: str = "",
        source: str = "manual",
    ) -> dict[str, Any]: ...

    @abstractmethod
    def list_items(
        self,
        account_id: str,
        item_type: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]: ...

    @abstractmethod
    def delete_item(self, account_id: str, item_id: int) -> bool: ...

    @abstractmethod
    def ingest_document(
        self,
        account_id: str,
        filename: str,
        raw_content: str | bytes,
        item_type: str = "doc",
        tags: str = "",
        source: str = "upload",
    ) -> dict[str, int]: ...

    @abstractmethod
    def search(
        self,
        account_id: str,
        query: str,
        item_types: Sequence[str] | None = None,
        top_k: int = 5,
    ) -> list[dict[str, Any]]: ...

    @abstractmethod
    def search_dual(
        self,
        account_id: str,
        query: str,
        kb_top_k: int = 3,
        style_top_k: int = 3,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]: ...


class SQLiteKnowledgeProvider(KnowledgeProvider):
    """Embedded SQLite FTS5 knowledge provider delegating persistence to Database."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def add_item(
        self,
        account_id: str,
        item_type: str,
        title: str,
        content: str,
        tags: str = "",
        source: str = "manual",
    ) -> dict[str, Any]:
        if item_type not in VALID_ITEM_TYPES:
            raise ValueError(f"无效的 item_type: {item_type}")
        norm_title = (title or "").strip()
        norm_content = (content or "").strip()
        norm_tags = (tags or "").strip()
        if not norm_content:
            raise ValueError("知识条目内容不能为空")

        eff_acct = _normalize_account_id(account_id)
        dedup_hash = compute_kb_dedup_hash(eff_acct, item_type, norm_title, norm_content)
        item, inserted = self.db.add_knowledge_item(
            account_id=eff_acct,
            item_type=item_type,
            title=norm_title,
            content=norm_content,
            tags=norm_tags,
            source=source,
            dedup_hash=dedup_hash,
            title_tokens=tokenize_zh(norm_title),
            content_tokens=tokenize_zh(norm_content),
            tags_tokens=tokenize_zh(norm_tags),
        )
        return {**item, "inserted": inserted}

    def list_items(
        self,
        account_id: str,
        item_type: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        return self.db.list_knowledge_items(
            account_id,
            item_type=item_type,
            limit=limit,
            offset=offset,
        )

    def delete_item(self, account_id: str, item_id: int) -> bool:
        return self.db.delete_knowledge_item(account_id, item_id)

    def ingest_document(
        self,
        account_id: str,
        filename: str,
        raw_content: str | bytes,
        item_type: str = "doc",
        tags: str = "",
        source: str = "upload",
    ) -> dict[str, int]:
        if item_type not in VALID_ITEM_TYPES:
            raise ValueError(f"无效的 item_type: {item_type}")

        chunks = parse_document_chunks(
            filename,
            raw_content,
            default_item_type=item_type,
        )
        caller_tags = (tags or "").strip()
        inserted = 0
        skipped = 0
        for chunk in chunks:
            chunk_tags = chunk["tags"]
            if caller_tags and chunk_tags and caller_tags != chunk_tags:
                merged_tags = f"{caller_tags},{chunk_tags}"
            else:
                merged_tags = caller_tags or chunk_tags
            res = self.add_item(
                account_id=account_id,
                item_type=chunk["item_type"],
                title=chunk["title"],
                content=chunk["content"],
                tags=merged_tags,
                source=source,
            )
            if res["inserted"]:
                inserted += 1
            else:
                skipped += 1
        return {"inserted": inserted, "skipped": skipped}

    def search(
        self,
        account_id: str,
        query: str,
        item_types: Sequence[str] | None = None,
        top_k: int = 5,
    ) -> list[dict[str, Any]]:
        clean_query = (query or "").replace("\x00", "").strip()
        if not clean_query or top_k <= 0:
            return []

        types_filter: list[str] | None = None
        if item_types is not None:
            types_filter = [t for t in item_types if t in VALID_ITEM_TYPES]
            if not types_filter:
                return []

        results_by_id: dict[int, dict[str, Any]] = {}

        symbol_terms = list(dict.fromkeys(_SYMBOL_TERM_RE.findall(clean_query)))
        if symbol_terms:
            for i in range(0, len(symbol_terms), MAX_LIKE_BATCH_TERMS):
                symbol_rows = self.db.search_knowledge_like(
                    account_id,
                    symbol_terms[i : i + MAX_LIKE_BATCH_TERMS],
                    item_types=types_filter,
                    limit=top_k,
                )
                for row in symbol_rows:
                    item_id = int(row["id"])
                    if item_id not in results_by_id:
                        results_by_id[item_id] = row

        fts_hit_count = 0
        if len(results_by_id) < top_k:
            batches = build_fts_query_batches(clean_query)
            if batches:
                fts_merged: dict[int, dict[str, Any]] = {}
                batch_limit = max(top_k * 3, 20)
                try:
                    for match_expr in batches:
                        fts_rows = self.db.search_knowledge_fts(
                            account_id,
                            match_expr,
                            item_types=types_filter,
                            limit=batch_limit,
                        )
                        for row in fts_rows:
                            fts_hit_count += 1
                            item_id = int(row["id"])
                            if item_id in results_by_id:
                                continue
                            if item_id not in fts_merged:
                                fts_merged[item_id] = dict(row)
                            else:
                                fts_merged[item_id]["score"] = round(
                                    float(fts_merged[item_id]["score"]) + float(row["score"]),
                                    4,
                                )
                    ranked_fts = sorted(
                        fts_merged.values(),
                        key=lambda r: (-float(r["score"]), -int(r["id"])),
                    )
                    for row in ranked_fts:
                        item_id = int(row["id"])
                        if item_id not in results_by_id:
                            results_by_id[item_id] = row
                            if len(results_by_id) >= top_k:
                                break
                except sqlite3.OperationalError as exc:
                    logger.warning("FTS5 query fallback triggered for %r: %s", clean_query, exc)

        if len(results_by_id) < top_k:
            like_rows = self.db.search_knowledge_like(
                account_id,
                [clean_query],
                item_types=types_filter,
                limit=top_k,
            )
            for row in like_rows:
                item_id = int(row["id"])
                if item_id not in results_by_id:
                    results_by_id[item_id] = row
                    if len(results_by_id) >= top_k:
                        break

            if len(results_by_id) < top_k and fts_hit_count == 0:
                extracted = extract_query_tokens(clean_query, max_tokens=MAX_SEARCH_TOKENS)
                kw_tokens = [t for t in extracted if len(t) >= 2] or extracted
                like_candidates: dict[int, dict[str, Any]] = {}
                item_matched_tokens: dict[int, set[str]] = {}
                token_df: dict[str, set[int]] = {}
                batch_limit = max(top_k * 6, 50)
                for i in range(0, len(kw_tokens), MAX_LIKE_BATCH_TERMS):
                    batch_kw = kw_tokens[i : i + MAX_LIKE_BATCH_TERMS]
                    kw_rows = self.db.search_knowledge_like(
                        account_id,
                        batch_kw,
                        item_types=types_filter,
                        limit=batch_limit,
                    )
                    for row in kw_rows:
                        item_id = int(row["id"])
                        if item_id in results_by_id:
                            continue
                        if item_id not in like_candidates:
                            like_candidates[item_id] = dict(row)
                            item_matched_tokens[item_id] = set()
                        text_blob = f"{row['title']}\n{row['content']}\n{row['tags']}".lower()
                        for tok in batch_kw:
                            if tok in text_blob:
                                item_matched_tokens[item_id].add(tok)
                                token_df.setdefault(tok, set()).add(item_id)
                num_docs = max(len(like_candidates), 1)
                ranked_like: list[dict[str, Any]] = []
                for item_id, item in like_candidates.items():
                    matched = item_matched_tokens.get(item_id, set())
                    title_lower = str(item.get("title", "")).lower()
                    score = 0.0
                    for tok in matched:
                        df = len(token_df.get(tok, ()))
                        idf = math.log((num_docs + 1.0) / max(1, df))
                        weight = 2.0 if tok in title_lower else 1.0
                        score += idf * weight
                    if score <= 0.0:
                        score = 0.1
                    item["score"] = round(score, 4)
                    ranked_like.append(item)
                ranked_like.sort(key=lambda r: (-float(r["score"]), -int(r["id"])))
                for row in ranked_like:
                    item_id = int(row["id"])
                    if item_id not in results_by_id:
                        results_by_id[item_id] = row
                        if len(results_by_id) >= top_k:
                            break

        return list(results_by_id.values())[:top_k]

    def search_dual(
        self,
        account_id: str,
        query: str,
        kb_top_k: int = 3,
        style_top_k: int = 3,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        faq_hits = self.search(
            account_id,
            query,
            item_types=("faq", "doc"),
            top_k=kb_top_k,
        )
        style_hits = self.search(
            account_id,
            query,
            item_types=("style_pair",),
            top_k=style_top_k,
        )
        return faq_hits, style_hits

    def rebuild_fts(self, account_id: str | None = None) -> int:
        with self.db.transaction() as conn:
            if account_id is not None:
                eff_acct = _normalize_account_id(account_id)
                rows = conn.execute(
                    "SELECT id, account_id, item_type, title, content, tags FROM knowledge_items WHERE account_id = ?",
                    (eff_acct,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, account_id, item_type, title, content, tags FROM knowledge_items"
                ).fetchall()
            count = 0
            for row in rows:
                self.db.upsert_knowledge_fts(
                    item_id=int(row["id"]),
                    account_id=row["account_id"],
                    item_type=row["item_type"],
                    title_tokens=tokenize_zh(row["title"]),
                    content_tokens=tokenize_zh(row["content"]),
                    tags_tokens=tokenize_zh(row["tags"]),
                )
                count += 1
            return count
