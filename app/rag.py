"""Runbook retrieval: markdown -> chunks -> Weaviate hybrid search (BM25 + vectors) -> reranker."""

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from urllib.parse import urlsplit

import weaviate
from fastembed import TextEmbedding
from fastembed.rerank.cross_encoder import TextCrossEncoder
from weaviate.classes.config import Configure, DataType, Property
from weaviate.classes.init import Auth
from weaviate.classes.query import Filter
from weaviate.util import generate_uuid5

from app.settings import get_settings

# Searches read this alias. It points at the newest finished collection, so a reindex is never
# seen half done: the new collection is filled beside the old one and the alias moves in one step.
ALIAS = "Runbooks"
LEGACY = "Runbook"  # the single collection that was rebuilt in place before aliases
# Chosen by `python -m eval.tune` on the dev questions; see the README for the table.
ALPHA = get_settings().search_alpha  # 0 = words only (BM25), 1 = meaning only
CHUNKS = get_settings().search_chunks  # sections that vote for their runbook
RERANKER = "Xenova/ms-marco-MiniLM-L-6-v2"  # the one eval.tune compares against
CANDIDATES = get_settings().rerank_candidates  # sections the reranker reads
RUNBOOKS = Path(__file__).parent.parent / "runbooks"


@dataclass(frozen=True)
class Chunk:
    source: str
    title: str
    section: str
    text: str

    @property
    def embedded_text(self) -> str:
        return f"{self.title}. {self.section}\n{self.text}"


def split_markdown(source: str, markdown: str) -> Iterator[Chunk]:
    """One chunk per `##` section, ignoring `##` inside code fences."""
    title, section, fenced = source, "Overview", False
    lines: list[str] = []

    def chunk() -> Chunk | None:
        text = "\n".join(lines).strip()
        return Chunk(source, title, section, text) if text else None

    for line in markdown.splitlines():
        if line.startswith("```"):
            fenced = not fenced
        if not fenced and line.startswith("# "):
            title = line[2:].strip()
        elif not fenced and line.startswith("## "):
            if done := chunk():
                yield done
            section, lines = line[3:].strip(), []
        else:
            lines.append(line)
    if done := chunk():
        yield done


def load_chunks(directory: Path = RUNBOOKS) -> list[Chunk]:
    return [
        chunk
        for path in sorted(directory.glob("*.md"))
        for chunk in split_markdown(path.name, path.read_text(encoding="utf-8"))
    ]


@cache
def embedder() -> TextEmbedding:
    return TextEmbedding(get_settings().embedding_model)


def connect() -> weaviate.WeaviateClient:
    url = urlsplit(get_settings().weaviate_url)
    secure = url.scheme == "https"
    host = url.hostname or "localhost"
    # On the server Weaviate asks for a key: one that may only read, or the ingest job's that may write.
    secret = get_settings().weaviate_api_key
    key = secret.get_secret_value() if secret else None
    return weaviate.connect_to_custom(
        http_host=host,
        http_port=url.port or (443 if secure else 80),
        http_secure=secure,
        grpc_host=host,
        grpc_port=get_settings().weaviate_grpc_port,
        grpc_secure=secure,
        auth_credentials=Auth.api_key(key) if key else None,
    )


@cache
def client() -> weaviate.WeaviateClient:
    return connect()


@cache
def load_reranker(name: str) -> TextCrossEncoder:
    return TextCrossEncoder(name)


def reranker() -> TextCrossEncoder | None:
    """A cross-encoder reads the question and a section together. Off unless RERANKER_MODEL
    names one: with ten runbooks it did not improve what the model reads (see the README)."""
    name = get_settings().reranker_model
    return load_reranker(name) if name else None


def collections(db: weaviate.WeaviateClient) -> list[str]:
    """Every version of the index, oldest first. The names carry the time they were built."""
    return sorted(name for name in db.collections.list_all() if name.startswith(f"{ALIAS}_"))


def point_alias(db: weaviate.WeaviateClient, target: str) -> None:
    if db.alias.get(alias_name=ALIAS):
        db.alias.update(alias_name=ALIAS, new_target_collection=target)
    else:
        db.alias.create(alias_name=ALIAS, target_collection=target)


def ingest(chunks: list[Chunk]) -> int:
    """Build a new collection beside the live one, check it, then move the alias to it.

    Searches keep reading the old collection until that last step, so there is no moment
    without an index. The previous collection is kept for `rollback`; older ones are deleted.
    """
    vectors = list(embedder().embed([c.embedded_text for c in chunks]))
    db = client()
    name = f"{ALIAS}_{datetime.now(UTC):%Y%m%d%H%M%S%f}"
    collection = db.collections.create(
        name,
        vector_config=Configure.Vectors.self_provided(),
        properties=[Property(name=n, data_type=DataType.TEXT) for n in Chunk.__dataclass_fields__],
    )
    try:
        with collection.batch.fixed_size(100) as batch:
            for chunk, vector in zip(chunks, vectors, strict=True):
                batch.add_object(
                    properties=vars(chunk),
                    vector=vector.tolist(),
                    uuid=generate_uuid5(f"{chunk.source}#{chunk.section}"),
                )
        if collection.batch.failed_objects:
            raise RuntimeError(f"ingest failed: {collection.batch.failed_objects[0].message}")
        if len(collection) != len(chunks):
            raise RuntimeError(f"ingest wrote {len(collection)} of {len(chunks)} chunks")
    except Exception:
        db.collections.delete(name)  # the alias never pointed here
        raise
    point_alias(db, name)
    # Only versions older than this one, so two ingests at once cannot delete each other's work.
    older = [c for c in collections(db) if c < name]
    db.collections.delete([*older[:-1], LEGACY])
    return len(collection)


def rollback() -> str:
    """Point the alias back at the previous version of the index, and return its name."""
    db = client()
    alias = db.alias.get(alias_name=ALIAS)
    older = [c for c in collections(db) if alias and c < alias.collection]
    if not older:
        raise RuntimeError("there is no earlier index to go back to")
    point_alias(db, older[-1])
    return older[-1]


def to_chunk(properties: Mapping[str, object]) -> Chunk:
    return Chunk(**{name: str(value) for name, value in properties.items()})


def hybrid(question: str, limit: int, alpha: float = ALPHA) -> list[Chunk]:
    """First stage: fast and wide. BM25 and vector search, blended by `alpha`."""
    vector = next(iter(embedder().query_embed(question)))
    found = (
        client()
        .collections.use(ALIAS)
        .query.hybrid(query=question, vector=vector.tolist(), alpha=alpha, limit=limit)
    )
    return [to_chunk(o.properties) for o in found.objects]


def rerank(question: str, chunks: list[Chunk]) -> list[Chunk]:
    """Second stage: slow and exact. Best first by the cross-encoder's score."""
    model = reranker()
    if model is None or not chunks:
        return chunks
    scores = list(model.rerank(question, [c.embedded_text for c in chunks]))
    order = sorted(range(len(chunks)), key=lambda i: scores[i], reverse=True)
    return [chunks[i] for i in order]


def retrieve(question: str, k: int = 4) -> list[Chunk]:
    """The `k` best sections: a wide hybrid search, put in order by the reranker."""
    limit = max(k, CANDIDATES) if reranker() else k
    return rerank(question, hybrid(question, limit))[:k]


def vote(chunks: list[Chunk]) -> list[str]:
    """Runbooks, best first. Several fair matches in one outrank a single lucky one in another."""
    scores: dict[str, float] = {}
    for rank, chunk in enumerate(chunks, 1):
        scores[chunk.source] = scores.get(chunk.source, 0) + 1 / rank
    return sorted(scores, key=lambda source: scores[source], reverse=True)


def retrieve_runbooks(question: str, files: int = 3) -> list[Chunk]:
    """The best matching runbooks in full, best first, so no section of a match is missing."""
    best = vote(retrieve(question, k=CHUNKS))[:files]
    if not best:
        return []
    found = (
        client()
        .collections.use(ALIAS)
        .query.fetch_objects(filters=Filter.by_property("source").contains_any(best), limit=200)
    )
    # The filter matches words of the file name, so it can let other files through.
    chunks = [to_chunk(o.properties) for o in found.objects if o.properties["source"] in best]
    return sorted(chunks, key=lambda c: best.index(c.source))
