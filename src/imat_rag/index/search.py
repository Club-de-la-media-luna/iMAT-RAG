"""Build the index, and search it.

Retrieval is hybrid — dense vectors and BM25 fused by reciprocal rank — then
every matched child is expanded to its parent section before returning. The
child is what matched; the parent is what is worth reading. No reranker in v1;
see ADR and the design's deferred list.

Between fusion and expansion, a deck this year's deck superseded is demoted,
and dropped where its successor says the same thing (ADR-0009).
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from typing import Any

from pydantic import BaseModel, computed_field

from imat_rag.config import Paths
from imat_rag.index import lance
from imat_rag.index.embed import (
    EmbedConfig,
    Encoder,
    batched,
    cosine,
    encode_texts,
    load_encoder,
)
from imat_rag.ingest.chunk import Chunk
from imat_rag.ingest.staged import DEFAULT_YEAR
from imat_rag.ingest.store import locate_chunk, read_chunks, read_manifest
from imat_rag.supersession import DEMOTION, TAU, Lineage, lineage

SCORE = "_relevance_score"
"""Where LanceDB puts the fused score on a hybrid result row."""

OVERFETCH = 2
"""Candidates fetched per result wanted. Ranking drops predecessors that only
repeat their successor; without spare candidates a search for five would
return fewer whenever last year's deck was in the running."""


class Hit(BaseModel):
    """One retrieved passage, with everything a citation needs."""

    chunk_id: str
    book_slug: str
    breadcrumb: str
    text: str
    page_start: int
    page_end: int
    courses: tuple[str, ...]
    score: float
    matched_text: str = ""
    """The child that matched, when the returned text is its parent."""

    vintage: str = ""
    """The course year a deck was taught in; empty for a ledger book."""

    superseded_by: str | None = None
    """The deck that replaced this one, when it has been replaced.

    A superseded passage is still returned when nothing newer answers — cut
    material may be the clearest explanation there is — but the agent must be
    able to say it was cut rather than present it as current."""

    superseded_in: str = ""
    """The course year of the deck in `superseded_by`."""

    @computed_field  # type: ignore[prop-decorator]
    @property
    def citation(self) -> str:
        """Human-readable source, e.g. `Bishop PRML > 9.4, pp. 439-441`.

        Computed rather than plain so that it survives serialisation: an MCP
        client receives the citation with the passage, not the pieces to
        reassemble it from.
        """
        pages = (
            f"p. {self.page_start}"
            if self.page_start == self.page_end
            else f"pp. {self.page_start}-{self.page_end}"
        )
        note = ""
        if self.superseded_by:
            note = (
                f" ({self.vintage or DEFAULT_YEAR}, "
                f"superseded by {self.superseded_in or 'a newer deck'})"
            )
        return f"{self.breadcrumb}{note}, {pages}"


class Neighbourhood(BaseModel):
    """One chunk and the sections either side of it, for following context."""

    chunk: Hit
    previous: Hit | None = None
    following: Hit | None = None


def all_chunks(paths: Paths) -> Iterator[Chunk]:
    """Every chunk currently recorded in the manifest."""
    for book in read_manifest(paths).books:
        yield from read_chunks(paths, book.slug)


def build(
    paths: Paths,
    config: EmbedConfig | None = None,
    encoder: Encoder | None = None,
    progress: Callable[[int, int], None] | None = None,
    fresh: bool = False,
) -> tuple[int, int]:
    """Embed every child not yet indexed and write both tables.

    Returns (children in the index, parents). Resumes by default: an
    interrupted build is continued, not restarted, because embedding is the
    expensive part and every committed batch is durable. `fresh` restores
    the old behavior of dropping the children table first.

    Parents are stored without vectors: they are never matched, only fetched
    once a child has won, so embedding them would be wasted work and disk.
    """
    config = config or EmbedConfig()
    chunks = list(all_chunks(paths))
    children = [c for c in chunks if not c.is_parent]
    parents = [c for c in chunks if c.is_parent]
    # Nothing chunked yet, or pulled without artifacts. Writing an empty table
    # raises out of the driver with a message about schemas, which says nothing
    # about the actual problem: `rag chunk` has not been run.
    if not children:
        return 0, len(parents)

    db = lance.connect(paths.index)
    lance.write_table(db, lance.PARENTS, [lance.parent_row(c) for c in parents], True)

    have_children = lance.CHILDREN in db.table_names()
    existing: dict[str, str] = {}
    if have_children and not fresh:
        existing = lance.existing_children(db.open_table(lance.CHILDREN))

    todo = [
        c for c in children
        if fresh or existing.get(c.chunk_id) != c.embedding_text
    ]
    stale = [cid for cid in existing if cid not in {c.chunk_id for c in children}]

    # Stale rows first: a chunk whose text changed carries a new id, so the
    # old row must go before the new one lands, or both would be searched.
    if stale and not fresh:
        table = db.open_table(lance.CHILDREN)
        for batch in batched(stale, 200):
            quoted = ", ".join(lance.literal(cid) for cid in batch)
            table.delete(f"chunk_id IN ({quoted})")

    if todo:
        encoder = encoder or load_encoder(config)
        done = len(children) - len(todo)
        for batch in batched(todo, 256):
            vectors = encode_texts(encoder, [c.embedding_text for c in batch], config)
            rows = [lance.child_row(c, v) for c, v in zip(batch, vectors, strict=True)]
            lance.write_table(db, lance.CHILDREN, rows, overwrite=fresh and done == 0)
            done += len(rows)
            if progress is not None:
                progress(done, len(children))

    # Always rebuilt: hybrid search needs it, and a killed run may have died
    # between the last committed batch and this very step.
    lance.build_fts(db.open_table(lance.CHILDREN))
    return len(children), len(parents)


def embed_children(
    chunks: Sequence[Chunk],
    encoder: Encoder,
    config: EmbedConfig | None = None,
) -> dict[str, list[float]]:
    """Vectors for one source's children, by chunk id."""
    children = [chunk for chunk in chunks if not chunk.is_parent]
    vectors: dict[str, list[float]] = {}
    for batch in batched(children, 256):
        encoded = encode_texts(encoder, [c.embedding_text for c in batch], config)
        vectors.update((c.chunk_id, v) for c, v in zip(batch, encoded, strict=True))
    return vectors


def append(
    paths: Paths, chunks: Sequence[Chunk], vectors: Mapping[str, Sequence[float]]
) -> tuple[int, int]:
    """Add sources to the index without rebuilding it. Returns (children, parents).

    A new deck arrives one at a time during the year; re-embedding forty
    thousand children to add forty would make every refresh a 25-minute GPU
    job. Whatever the index already holds for these sources is replaced, so
    appending twice leaves one copy.
    """
    children = [c for c in chunks if not c.is_parent]
    parents = [c for c in chunks if c.is_parent]
    if not children:
        return 0, 0

    db = lance.connect(paths.index)
    _forget(db, {c.book_slug for c in chunks})
    rows = [lance.child_row(c, vectors[c.chunk_id]) for c in children]
    lance.write_table(db, lance.CHILDREN, rows, overwrite=False)
    if parents:
        lance.write_table(
            db, lance.PARENTS, [lance.parent_row(c) for c in parents], overwrite=False
        )
    lance.build_fts(db.open_table(lance.CHILDREN))
    return len(children), len(parents)


def _forget(db: Any, slugs: set[str]) -> None:
    """Remove every row these sources have in either table."""
    present = [
        name for name in (lance.CHILDREN, lance.PARENTS) if name in db.table_names()
    ]
    for name in present:
        table = db.open_table(name)
        for slug in slugs:
            lance.remove_book(table, slug)


def search(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    paths: Paths,
    query: str,
    *,
    limit: int = 8,
    course: str = "",
    expand: bool = True,
    encoder: Encoder | None = None,
    config: EmbedConfig | None = None,
) -> list[Hit]:
    """Search the index and return passages ready to cite."""
    config = config or EmbedConfig()
    db = lance.connect(paths.index)
    if lance.CHILDREN not in db.table_names():
        return []

    encoder = encoder or load_encoder(config)
    vector = encode_texts(encoder, [query], config)[0]
    found = lineage(paths)
    candidates = lance.search_children(
        db.open_table(lance.CHILDREN),
        query,
        vector,
        limit=limit * OVERFETCH,
        course=course,
    )
    matches = ranked(candidates, found, limit)
    if not expand or lance.PARENTS not in db.table_names():
        return [_dated(_hit(row, row["body"]), found) for row in matches]

    parents = lance.fetch_parents(
        db.open_table(lance.PARENTS), [row["parent_id"] for row in matches]
    )
    return [_dated(hit, found) for hit in _expanded(matches, parents)]


def ranked(
    candidates: Sequence[dict[str, Any]], found: Lineage, limit: int
) -> list[dict[str, Any]]:
    """Put successors first, keeping what only a predecessor holds.

    A predecessor's child is dropped when one of its own successors' children
    in the same results says the same thing (cosine ≥ TAU): the newer deck says
    it, and saying it twice wastes a slot. Otherwise it is kept, demoted —
    when it is the only thing that answers, it still comes back.
    """
    kept: list[dict[str, Any]] = []
    for row in candidates:
        successors = found.successors_of(str(row["book_slug"]))
        if not successors:
            kept.append(row)
            continue
        newer = [other for other in candidates if other["book_slug"] in successors]
        if _restated(row, newer):
            continue
        kept.append({**row, SCORE: _score(row) * DEMOTION})
    # Stable, so that equal scores keep the order fusion gave them.
    kept.sort(key=_score, reverse=True)
    return kept[:limit]


def _score(row: Mapping[str, Any]) -> float:
    return float(row.get(SCORE) or 0.0)


def _restated(row: Mapping[str, Any], newer: Sequence[Mapping[str, Any]]) -> bool:
    """Whether a successor child in the results matches this one."""
    vector = row.get(lance.VECTOR_FIELD)
    if vector is None:
        return False
    return any(
        cosine(vector, other[lance.VECTOR_FIELD]) >= TAU
        for other in newer
        if other.get(lance.VECTOR_FIELD) is not None
    )


def _dated(hit: Hit, found: Lineage) -> Hit:
    """Say which year a hit is from, and whether it has been replaced."""
    successors = found.successors_of(hit.book_slug)
    return hit.model_copy(
        update={
            "vintage": found.vintage_of(hit.book_slug),
            "superseded_by": ", ".join(successors) or None,
            "superseded_in": found.vintage_of(successors[0]) if successors else "",
        }
    )


def fetch(paths: Paths, chunk_id: str) -> Neighbourhood | None:
    """One chunk and its neighbours, for following an argument past its edges.

    Read from the chunk store rather than the index, because document order is
    exact there and a citation that has already been returned needs no search.
    A child resolves to its parent, on the same reasoning as search expansion:
    the child is what matched, the parent is what is worth reading.
    """
    slug = locate_chunk(paths, chunk_id)
    if not slug:
        return None

    chunks = list(read_chunks(paths, slug))
    by_id = {chunk.chunk_id: chunk for chunk in chunks}
    target = by_id.get(chunk_id)
    if target is None:
        return None

    matched = ""
    parent = by_id.get(target.parent_id)
    if not target.is_parent and parent is not None:
        matched, target = target.text, parent

    order = [chunk for chunk in chunks if chunk.is_parent == target.is_parent]
    at = order.index(target)
    found = lineage(paths)
    previous = order[at - 1] if at > 0 else None
    following = order[at + 1] if at + 1 < len(order) else None
    return Neighbourhood(
        chunk=_dated(_from_chunk(target, matched), found),
        previous=_dated(_from_chunk(previous), found) if previous else None,
        following=_dated(_from_chunk(following), found) if following else None,
    )


def _from_chunk(chunk: Chunk, matched: str = "") -> Hit:
    """A stored chunk, in the shape callers already know how to cite."""
    return Hit(
        chunk_id=chunk.chunk_id,
        book_slug=chunk.book_slug,
        breadcrumb=chunk.breadcrumb,
        text=chunk.text,
        page_start=chunk.page_start,
        page_end=chunk.page_end,
        courses=chunk.courses,
        score=0.0,
        matched_text=matched,
    )


def _expanded(
    matches: Sequence[dict[str, Any]], parents: dict[str, dict[str, Any]]
) -> list[Hit]:
    """Replace each match with its parent, keeping one hit per parent."""
    hits: list[Hit] = []
    seen: set[str] = set()
    for row in matches:
        parent = parents.get(str(row.get("parent_id", "")))
        if parent is None:
            hits.append(_hit(row, str(row["body"])))
            continue
        key = str(parent["chunk_id"])
        if key in seen:
            continue
        seen.add(key)
        hits.append(_hit(parent, str(parent["body"]), row))
    return hits


def _hit(row: dict[str, Any], body: str, matched: dict[str, Any] | None = None) -> Hit:
    courses = str(row.get("courses") or "")
    source = matched or row
    return Hit(
        chunk_id=str(row["chunk_id"]),
        book_slug=str(row["book_slug"]),
        breadcrumb=str(row["breadcrumb"]),
        text=body,
        page_start=int(row["page_start"]),
        page_end=int(row["page_end"]),
        courses=tuple(c for c in courses.split(",") if c),
        score=float(source.get("_relevance_score") or 0.0),
        matched_text=str(matched["body"]) if matched else "",
    )
