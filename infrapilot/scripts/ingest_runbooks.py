"""Chunk repository Markdown runbooks and store their embeddings in pgvector."""

import asyncio
import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from openai import AsyncOpenAI
from sqlalchemy import delete, select, text

from infrapilot.config import settings
from infrapilot.database import SessionLocal, engine
from infrapilot.models import Application, Base, RunbookChunk


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_RUNBOOKS_DIR = PROJECT_ROOT / "runbooks"
EMBEDDING_DIMENSIONS = 1536
MAX_WORDS_PER_CHUNK = 300
OVERLAP_WORDS = 40
EMBEDDING_BATCH_SIZE = 50


@dataclass(frozen=True)
class TextChunk:
    index: int
    section: str
    content: str


@dataclass(frozen=True)
class PreparedDocument:
    application_id: UUID
    source_path: str
    source_hash: str
    title: str
    chunks: list[TextChunk]


def chunk_markdown(
    markdown: str,
    *,
    max_words: int = MAX_WORDS_PER_CHUNK,
    overlap_words: int = OVERLAP_WORDS,
) -> tuple[str, list[TextChunk]]:
    """Split Markdown by headings, then make bounded overlapping word-window chunks."""
    if max_words < 1 or overlap_words < 0 or overlap_words >= max_words:
        raise ValueError("Chunk size must be positive and overlap must be smaller than chunk size")

    title_match = re.search(r"(?m)^#\s+(.+?)\s*$", markdown)
    title = title_match.group(1).strip() if title_match else "Untitled runbook"
    sections: list[tuple[str, str]] = []
    current_section = "Overview"
    section_lines: list[str] = []
    found_title = False

    def save_section() -> None:
        body = "\n".join(section_lines).strip()
        if body:
            sections.append((current_section, body))

    for line in markdown.splitlines():
        heading = re.match(r"^(#{1,6})\s+(.+?)\s*$", line)
        if heading:
            save_section()
            section_lines.clear()
            level = len(heading.group(1))
            heading_text = heading.group(2).strip()
            if level == 1 and not found_title:
                found_title = True
                current_section = "Overview"
            else:
                current_section = heading_text
        else:
            section_lines.append(line)
    save_section()

    if not sections and markdown.strip():
        sections.append(("Overview", markdown.strip()))

    chunks: list[TextChunk] = []
    for section, body in sections:
        words = body.split()
        start = 0
        while start < len(words):
            end = min(start + max_words, len(words))
            text_content = " ".join(words[start:end])
            chunks.append(
                TextChunk(
                    index=len(chunks),
                    section=section,
                    content=f"Runbook: {title}\nSection: {section}\n{text_content}",
                )
            )
            if end == len(words):
                break
            start = end - overlap_words
    return title, chunks


def _source_hash(markdown: str) -> str:
    content = (
        f"{settings.openai_embedding_model}\n{EMBEDDING_DIMENSIONS}\n"
        f"{MAX_WORDS_PER_CHUNK}\n{OVERLAP_WORDS}\n{markdown}"
    )
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _application_name_for(path: Path, runbooks_dir: Path) -> str:
    relative_path = path.relative_to(runbooks_dir)
    if len(relative_path.parts) < 2:
        raise ValueError(
            f"Place each runbook under runbooks/<registered-application>/: {relative_path}"
        )
    return relative_path.parts[0]


async def _embed_chunks(client: AsyncOpenAI, chunks: list[TextChunk]) -> list[list[float]]:
    vectors: list[list[float]] = []
    for start in range(0, len(chunks), EMBEDDING_BATCH_SIZE):
        batch = chunks[start : start + EMBEDDING_BATCH_SIZE]
        response = await client.embeddings.create(
            model=settings.openai_embedding_model,
            input=[chunk.content for chunk in batch],
        )
        ordered = sorted(response.data, key=lambda item: item.index)
        for item in ordered:
            if len(item.embedding) != EMBEDDING_DIMENSIONS:
                raise ValueError(
                    f"Expected {EMBEDDING_DIMENSIONS} embedding dimensions from "
                    f"{settings.openai_embedding_model}, got {len(item.embedding)}"
                )
            vectors.append(item.embedding)
    return vectors


async def ingest_runbooks(
    runbooks_dir: Path = DEFAULT_RUNBOOKS_DIR,
) -> dict[str, int]:
    """Embed changed runbooks, replace their chunks, and remove chunks for deleted files.

    Documents must live in `runbooks/<registered-application>/*.md`. Unchanged files are
    skipped, so calling this function again does not repeat embedding requests unnecessarily.
    """
    if not settings.openai_api_key:
        raise RuntimeError("OPENAI_API_KEY is not configured")

    runbooks_dir = runbooks_dir.resolve()
    files = sorted(runbooks_dir.rglob("*.md")) if runbooks_dir.exists() else []
    if not files:
        raise FileNotFoundError(f"No Markdown runbooks found under {runbooks_dir}")

    async with engine.begin() as connection:
        await connection.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        await connection.run_sync(Base.metadata.create_all)

    async with SessionLocal() as session:
        applications = await session.scalars(select(Application))
        application_ids = {
            application.name.casefold(): application.id for application in applications
        }
        existing_rows = await session.execute(
            select(RunbookChunk.source_path, RunbookChunk.source_hash).distinct()
        )
        existing_hashes = {source_path: source_hash for source_path, source_hash in existing_rows}

    documents: list[PreparedDocument] = []
    current_paths: set[str] = set()
    for path in files:
        application_name = _application_name_for(path, runbooks_dir)
        application_id = application_ids.get(application_name.casefold())
        if application_id is None:
            raise ValueError(
                f"Runbook directory '{application_name}' does not match an application in app_registry"
            )

        markdown = path.read_text(encoding="utf-8")
        title, chunks = chunk_markdown(markdown)
        if not chunks:
            continue
        source_path = path.relative_to(runbooks_dir).as_posix()
        current_paths.add(source_path)
        digest = _source_hash(markdown)
        if existing_hashes.get(source_path) == digest:
            continue
        documents.append(
            PreparedDocument(
                application_id=application_id,
                source_path=source_path,
                source_hash=digest,
                title=title,
                chunks=chunks,
            )
        )

    stale_paths = set(existing_hashes) - current_paths
    chunks_to_embed = [chunk for document in documents for chunk in document.chunks]
    vectors: list[list[float]] = []
    if chunks_to_embed:
        client = AsyncOpenAI(api_key=settings.openai_api_key)
        try:
            vectors = await _embed_chunks(client, chunks_to_embed)
        finally:
            await client.close()

    changed_paths = [document.source_path for document in documents]
    paths_to_replace = changed_paths + sorted(stale_paths)
    async with SessionLocal() as session:
        if paths_to_replace:
            await session.execute(
                delete(RunbookChunk).where(RunbookChunk.source_path.in_(paths_to_replace))
            )

        new_rows: list[RunbookChunk] = []
        vector_index = 0
        for document in documents:
            for chunk in document.chunks:
                new_rows.append(
                    RunbookChunk(
                        application_id=document.application_id,
                        source_path=document.source_path,
                        source_hash=document.source_hash,
                        title=document.title,
                        section=chunk.section,
                        chunk_index=chunk.index,
                        content=chunk.content,
                        embedding=vectors[vector_index],
                    )
                )
                vector_index += 1
        session.add_all(new_rows)
        await session.commit()

    return {
        "documents_changed": len(documents),
        "documents_removed": len(stale_paths),
        "chunks_embedded": len(vectors),
    }


if __name__ == "__main__":
    print(asyncio.run(ingest_runbooks()))
