from __future__ import annotations

from pathlib import Path

from imat_rag.index import lance
from imat_rag.index.embed import EmbedConfig
from imat_rag.index.search import build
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