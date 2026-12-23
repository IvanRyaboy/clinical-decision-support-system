"""Загрузка корпуса в Qdrant (коллекция guidelines). Запускать в контейнере retrieval:

    docker compose run --rm retrieval python scripts/ingest_guidelines.py

Идемпотентно: point id выводится из id чанка, повторный запуск перезаписывает точки.
Чанки, удалённые из файла, убирает только --recreate.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from services.retrieval.app.embeddings import EMBEDDING_DIM
from services.retrieval.app.store import COLLECTION, ensure_collection, make_client, upsert_chunks

DEFAULT_PATH = Path(__file__).resolve().parent.parent / "data" / "guidelines" / "synthetic_v1.jsonl"
POPULATIONS = ("child", "adult", "both")


def load_chunks(path: Path) -> list[dict[str, Any]]:
    """Читает JSONL и проверяет обязательные поля; ValueError с номером строки."""
    chunks: list[dict[str, Any]] = []
    seen: set[str] = set()
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            chunk = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path}:{number}: не JSON: {exc}") from exc
        for field in ("id", "source", "text"):
            value = chunk.get(field) if isinstance(chunk, dict) else None
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{path}:{number}: пустое или отсутствующее поле {field!r}")
        if chunk.get("population", "both") not in POPULATIONS:
            raise ValueError(
                f"{path}:{number}: chunk {chunk['id']!r}: population {chunk['population']!r}, "
                f"ожидалось одно из {', '.join(POPULATIONS)}"
            )
        if chunk["id"] in seen:
            raise ValueError(f"{path}:{number}: повторный id {chunk['id']!r}")
        seen.add(chunk["id"])
        chunks.append(chunk)
    if not chunks:
        raise ValueError(f"{path}: нет чанков")
    return chunks


async def ingest(path: Path, *, recreate: bool = False) -> int:
    chunks = load_chunks(path)
    client = make_client()
    try:
        if recreate and await client.collection_exists(COLLECTION):
            await client.delete_collection(COLLECTION)
        await ensure_collection(client)
        return await upsert_chunks(client, chunks)
    finally:
        await client.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Загрузка клинических чанков в Qdrant")
    parser.add_argument("--path", type=Path, default=DEFAULT_PATH)
    parser.add_argument("--recreate", action="store_true", help="пересоздать коллекцию")
    args = parser.parse_args()
    count = asyncio.run(ingest(args.path, recreate=args.recreate))
    print(f"Ingested {count} chunks into {COLLECTION}, dim={EMBEDDING_DIM}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
