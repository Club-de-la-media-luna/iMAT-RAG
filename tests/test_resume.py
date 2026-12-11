from __future__ import annotations

from pathlib import Path

from imat_rag.index import lance
from imat_rag.index.embed import EmbedConfig
from imat_rag.index.search import build
from imat_rag.ingest.chunk import chunk_id as cid
from imat_rag.ingest.store import BookChunks, Manifest, write_chunks, write_manifest
from test_search import FakeEncoder, a_chunk, make_kb, seed


def test_existing_children_maps_ids_to_text(tmp_path: Path) -> None:
    paths = make_kb(tmp_path)
    seed(paths)
    build(paths, EmbedConfig(), FakeEncoder())
    db = lance.connect(paths.index)
    table = db.open_table(lance.CHILDREN)
    assert lance.existing_children(table)  # non-empty
    for cid, text in lance.existing_children(table).items():
        assert cid and text


class CountingEncoder:
    """Wraps FakeEncoder to observe how much embedding work a build does."""

    def __init__(self, inner: FakeEncoder) -> None:
        self.inner = inner
        self.calls = 0

    def encode(self, sentences, **kw):
        self.calls += 1
        return self.inner.encode(sentences, **kw)


def test_resume_embeds_nothing_when_nothing_changed(tmp_path: Path) -> None:
    paths = make_kb(tmp_path)
    seed(paths)
    build(paths, EmbedConfig(), FakeEncoder())
    enc = CountingEncoder(FakeEncoder())
    children, parents = build(paths, EmbedConfig(), enc)
    assert enc.calls == 0  # model work: zero
    assert (children, parents) == (3, 2)
    table = lance.connect(paths.index).open_table(lance.CHILDREN)
    assert table.count_rows() == 3  # not 6


def test_resume_replaces_a_changed_chunk_and_drops_the_stale_one(
    tmp_path: Path,
) -> None:
    paths = make_kb(tmp_path)
    seed(paths)
    build(paths, EmbedConfig(), FakeEncoder())

    # Same pages, new text -> new content-addressed id, so the old row is stale.
    old_id = cid("bishop", 1, 2, "mixture models")
    new_text = "mixture models with gaussian components"
    new_id = cid("bishop", 1, 2, new_text)

    chunks = [
        a_chunk("p1", "mixture models and expectation maximisation", is_parent=True),
        a_chunk(new_id, new_text, parent_id="p1"),  # replaces c1
        a_chunk("c2", "expectation maximisation gaussian", parent_id="p1"),
        a_chunk(
            "p2",
            "riemannian manifold curvature",
            is_parent=True,
            book_slug="do-carmo",
            courses=("GI",),
        ),
        a_chunk(
            "c3", "riemannian manifold", parent_id="p2", book_slug="do-carmo", courses=("GI",)
        ),
    ]
    write_chunks(paths, "bishop", chunks)
    write_manifest(
        paths,
        Manifest(
            books=[
                BookChunks(
                    slug="bishop",
                    source_sha256="b",
                    stage_key="k",
                    chunks=len(chunks),
                    parents=2,
                    children=3,
                )
            ]
        ),
    )

    build(paths, EmbedConfig(), FakeEncoder())
    table = lance.connect(paths.index).open_table(lance.CHILDREN)
    ids = {row["chunk_id"] for row in table.search().select(["chunk_id"]).limit(100).to_list()}
    assert new_id in ids
    assert old_id not in ids  # stale row deleted
    assert table.count_rows() == 3  # c2, c3, new row — no duplicates


def test_fresh_rebuilds_everything(tmp_path: Path) -> None:
    paths = make_kb(tmp_path)
    seed(paths)
    build(paths, EmbedConfig(), FakeEncoder())
    enc = CountingEncoder(FakeEncoder())
    build(paths, EmbedConfig(), enc, fresh=True)
    assert enc.calls > 0
    table = lance.connect(paths.index).open_table(lance.CHILDREN)
    assert table.count_rows() == 3