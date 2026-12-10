# Resumable `rag index` — Implementation Plan

> **For the implementing agent:** follow this plan task by task. Steps use
> checkbox (`- [ ]`) syntax. Do TDD: write the failing test first, run it,
> see it fail, then implement. Commit after each task.

## Goal

Make `rag index` resumable. If the process dies (or the PC is switched off)
mid-build, the next `rag index` run embeds only the chunks that are not yet in
the LanceDB index, instead of starting from zero. Add a `--fresh` flag that
preserves today's full-rebuild behavior.

## Architecture

Current build (`src/imat_rag/index/search.py:107-144`):

1. Collect all chunks via the manifest (`all_chunks`).
2. Split into `children` (embedded, vectorized) and `parents` (no vector).
3. Overwrite the `parents` table.
4. Load the encoder, loop `children` in batches of 256; the **first batch
   drops and recreates the children table** (`overwrite=first`) — this is why a
   resumed run today loses everything.
5. Build the BM25 full-text index (`lance.build_fts`) at the very end.

New build behavior (resume by default):

1. Same collection and split.
2. Same parents overwrite (parents table is small and vectorless — always rewrite).
3. Open the children table if it exists and read `{chunk_id: text}` (the
   stored `text` column holds `embedding_text`).
4. `todo = [c for c in children if existing.get(c.chunk_id) != c.embedding_text]`
5. Stale rows: chunk ids in the table but not in the current child set (a chunk
   whose text changed has a *new* content-addressed id, so the old row is
   stale) — delete them in batches of 200 **before** appending new rows.
6. If `todo` is empty: skip encoder loading entirely (saves minutes of model
   load), still rebuild FTS, return.
7. Embed `todo` in batches of 256, **appending** (`overwrite=False`).
8. Always run `lance.build_fts` at the end — hybrid search needs it, and a
   killed run may have died between last commit and FTS build.

Key invariant that makes this safe: `chunk_id` is content-addressed —
`sha256(f"{book_slug}:{tier}:{page_start}-{page_end}:{text}")[:16]`
(`src/imat_rag/ingest/chunk.py:96-115`). Changed text or pages ⇒ new id ⇒
re-embedded; identical id ⇒ identical text. The only gap is `breadcrumb`
(renamed headings change `embedding_text` without changing `chunk_id`), which
is why the skip compares the stored `text` column against `embedding_text`,
not just ids. **Never** change how `chunk_id` is computed.

## Tech Stack

Python 3.x, `lancedb`, `typer` CLI, `pytest` via `uv` (`uv run pytest`).
No new dependencies. No network access at build time beyond the existing
model download (ADR-0002: embeddings are local).

## Files touched

- `src/imat_rag/index/lance.py` — new helper `existing_children`.
- `src/imat_rag/index/search.py` — modify `build()`.
- `src/imat_rag/cli.py` — add `--fresh` option to the `index` command (line ~256).
- `tests/test_resume.py` — new test file (reuse `FakeEncoder`, `make_kb`,
  `a_chunk`, `seed` by importing them from `tests/test_search.py` — check that
  `tests/` is importable as a package or use `sys.path`/conftest the way
  existing tests do; if importing across test modules is awkward, copy the
  four helpers into the new file).

## Global Constraints

- Do not modify `chunk_id` computation or the Lance table schema (no new
  columns — appending a row with a new field to an existing LanceDB table
  fails).
- All writes to the children table on resume use append, never drop, unless
  `fresh=True`.
- `build()` keeps returning `(len(children), len(parents))` — total children
  in the index, not just newly embedded ones.
- Match the file's existing docstring style: explain *why*, prose over jargon.
- Test command: `uv run pytest tests/test_resume.py -x` during work;
  `uv run pytest` (full suite) before the final commit.

---

### Task 1: Read existing children fingerprints from the index

**Files:**
- Modify: `src/imat_rag/index/lance.py`
- Test: `tests/test_resume.py` (new)

**Interfaces:**
- Consumes: `lance.CHILDREN`, `lance.TEXT_FIELD` (both exist).
- Produces: `existing_children(table: Any) -> dict[str, str]` — maps every
  stored `chunk_id` to its stored `text` (which is `embedding_text`). Returns
  `{}` for an empty table.

- [ ] **Step 1: Write the failing test**

Create `tests/test_resume.py`:

```python
from __future__ import annotations

from pathlib import Path

from imat_rag.config import Paths
from imat_rag.index import lance
from imat_rag.index.embed import EmbedConfig
from imat_rag.index.search import build
from tests.test_search import FakeEncoder, a_chunk, make_kb, seed


def test_existing_children_maps_ids_to_text(tmp_path: Path) -> None:
    paths = make_kb(tmp_path)
    seed(paths)
    build(paths, EmbedConfig(), FakeEncoder())
    db = lance.connect(paths.index)
    table = db.open_table(lance.CHILDREN)
    assert lance.existing_children(table)  # non-empty
    for cid, text in lance.existing_children(table).items():
        assert cid and text
```

If `from tests.test_search import ...` fails, run `uv run pytest tests/test_resume.py -x`
to see the error and fix the import (e.g. add `sys.path.insert(0, str(Path(__file__).parent))`
or copy the helpers).

- [ ] **Step 2: Run test, verify it fails**

Run: `uv run pytest tests/test_resume.py -x`
Expected: FAIL — `AttributeError: module 'imat_rag.index.lance' has no attribute 'existing_children'`

- [ ] **Step 3: Implement**

Add to `src/imat_rag/index/lance.py`, after `vectors_of`:

```python
def existing_children(table: Any) -> dict[str, str]:
    """What the children table already holds, by id: id → embedded text.

    The basis of resumption: a chunk whose id and text both survive into the
    new run was embedded already and must not be paid for again. Text is
    compared as well as id because chunk_id does not cover the breadcrumb.
    """
    count = table.count_rows()
    if not count:
        return {}
    rows = (
        table.search().select(["chunk_id", TEXT_FIELD]).limit(count).to_list()
    )
    return {str(row["chunk_id"]): str(row[TEXT_FIELD]) for row in rows}
```

- [ ] **Step 4: Run test, verify it passes**

Run: `uv run pytest tests/test_resume.py -x`
Expected: PASS

- [ ] **Step 5: Commit**

```
git add src/imat_rag/index/lance.py tests/test_resume.py
git commit -m "feat: read existing children fingerprints for resume

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 2: Make `build()` resume by default, `fresh` to rebuild

**Files:**
- Modify: `src/imat_rag/index/search.py` (the `build` function, lines 107-144)
- Test: `tests/test_resume.py`

**Interfaces:**
- Consumes: `lance.existing_children(table)` (Task 1), `lance.literal(value)`
  (exists, line 127).
- Produces: `build(paths, config=None, encoder=None, progress=None, fresh=False) -> tuple[int, int]`
  (one new trailing param; same return meaning, now
  "children in the index").

- [ ] **Step 1: Write the failing tests**

Append to `tests/test_resume.py`. Use a counting wrapper so encoder calls are
observable:

```python
class CountingEncoder:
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
    assert enc.calls == 0          # model work: zero
    assert children == 3           # c1, c2, c3 from seed()
    db = lance.connect(paths.index)
    table = db.open_table(lance.CHILDREN)
    assert table.count_rows() == 3  # not 6


def test_resume_replaces_a_changed_chunk_and_drops_the_stale_one(
    tmp_path: Path,
) -> None:
    from imat_rag.ingest.chunk import chunk_id as cid
    from imat_rag.ingest.store import BookChunks, Manifest, write_chunks, write_manifest

    paths = make_kb(tmp_path)
    seed(paths)
    build(paths, EmbedConfig(), FakeEncoder())

    # same pages, new text -> new content-addressed id
    old_id = cid("bishop", 1, 2, "mixture models")
    new_text = "mixture models with gaussian components"
    new_id = cid("bishop", 1, 2, new_text)

    chunks = [
        a_chunk("p1", "mixture models and expectation maximisation", is_parent=True),
        a_chunk(new_id, new_text, parent_id="p1"),   # replaces c1
        a_chunk("c2", "expectation maximisation gaussian", parent_id="p1"),
        a_chunk("p2", "riemannian manifold curvature", is_parent=True,
                book_slug="do-carmo", courses=("GI",)),
        a_chunk("c3", "riemannian manifold", parent_id="p2",
                book_slug="do-carmo", courses=("GI",)),
    ]
    write_chunks(paths, "bishop", [c for c in chunks if c.book_slug == "bishop"])
    write_chunks(paths, "do-carmo", [c for c in chunks if c.book_slug == "do-carmo"])
    write_manifest(paths, Manifest(books=[
        BookChunks(slug="bishop", source_sha256="b", stage_key="k",
                   chunks=3, parents=1, children=2),
        BookChunks(slug="do-carmo", source_sha256="d", stage_key="k",
                   chunks=2, parents=1, children=1),
    ]))

    build(paths, EmbedConfig(), FakeEncoder())
    db = lance.connect(paths.index)
    table = db.open_table(lance.CHILDREN)
    ids = {row["chunk_id"] for row in table.search().select(["chunk_id"]).limit(100).to_list()}
    assert new_id in ids
    assert old_id not in ids        # stale row deleted
    assert table.count_rows() == 3  # c2, c3, new row — no duplicates


def test_fresh_rebuilds_everything(tmp_path: Path) -> None:
    paths = make_kb(tmp_path)
    seed(paths)
    build(paths, EmbedConfig(), FakeEncoder())
    enc = CountingEncoder(FakeEncoder())
    build(paths, EmbedConfig(), enc, fresh=True)
    assert enc.calls > 0
    db = lance.connect(paths.index)
    table = db.open_table(lance.CHILDREN)
    assert table.count_rows() == 3
```

Notes for the implementer:
- `write_manifest`/`BookChunks`/`Manifest` come from `imat_rag.ingest.store`
  (same imports as `test_search.py:11`).
- `seed()` (test_search.py:60-95) writes chunks for two books but a manifest
  listing only `bishop`, and `test_building_writes_children_and_parents`
  asserts the built index covers exactly that. Run the seed test once and
  align the expected counts above with what the corpus actually yields —
  the numbers assume the bishop-only manifest semantics; trust the tests you
  just ran, not these comments.

- [ ] **Step 2: Run tests, verify they fail**

Run: `uv run pytest tests/test_resume.py -x`
Expected: FAIL — `build() got an unexpected keyword argument 'fresh'` (and
the resume tests fail because build currently drops the table and re-embeds).

- [ ] **Step 3: Implement**

Replace `build()` in `src/imat_rag/index/search.py` (keep the guard for empty
children exactly as is — an empty corpus leaves the existing table untouched):

```python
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
```

Careful points:
- `overwrite=fresh and done == 0` reproduces the old drop-on-first-batch
  behavior only in fresh mode. In resume mode `overwrite` is always False;
  `write_table` creates the table when it does not exist, so the no-prior-
  table case needs no special handling.
- `done` starts at `len(children) - len(todo)` so the progress line counts
  skipped chunks as already done — the total stays `len(children)`.
- Return value changed from "rows written this run" to "children in index".
  Callers only print it; `cli.py` prints `indexed {children} children`.

- [ ] **Step 4: Run tests, verify they pass**

Run: `uv run pytest tests/test_resume.py -x`
Expected: PASS (all tests)

Then run the full existing suite to catch regressions:
Run: `uv run pytest`
Expected: PASS — in particular `test_rebuilding_replaces_rather_than_duplicating`
(`tests/test_search.py:153`) now passes via the resume path (second build is
a no-op); row counts must be unchanged. If any test asserts on the return
value of `build()` meaning per-run writes, update that assertion to the new
"total in index" meaning and note it in the commit message.

- [ ] **Step 5: Commit**

```
git add src/imat_rag/index/search.py tests/test_resume.py
git commit -m "feat: resume index build, skip already-embedded chunks

build() now appends only chunks missing or text-changed since the last
run, deletes stale rows, and always rebuilds the FTS index. fresh=True
keeps the old drop-and-rebuild behavior.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 3: Expose `--fresh` on the CLI

**Files:**
- Modify: `src/imat_rag/cli.py` (the `index` command, line ~256)
- Test: `tests/test_cli.py` (add one test, following its existing style)

**Interfaces:**
- Consumes: `build(..., fresh=...)` (Task 2). Check what `cli.py` imports
  `build` as (it calls `build_index(resolved, progress=report)` — find the
  import alias at the top of the file and pass `fresh=` under that name).

- [ ] **Step 1: Write the failing test**

Follow the pattern of an existing CLI test in `tests/test_cli.py` (look at
how it invokes commands — `CliRunner` or direct function call — and copy it):

```python
def test_index_passes_fresh_through(tmp_path: Path, monkeypatch) -> None:
    calls = {}

    def fake_build(paths, progress=None, fresh=False, **kw):
        calls["fresh"] = fresh
        return 0, 0

    monkeypatch.setattr("imat_rag.cli.build_index", fake_build)
    # monkeypatch _resolve to return a Paths-like stub with .index
    # run the index command with and without --fresh, assert calls["fresh"]
    # is False then True. Use whatever invocation style test_cli.py uses.
```

Adapt names (`build_index`, `_resolve`) to what `cli.py` actually defines.
The test's job: default is resume (`fresh=False`), `--fresh` sets it True.

- [ ] **Step 2: Run test, verify it fails**

Run: `uv run pytest tests/test_cli.py -x`
Expected: FAIL — unexpected keyword or option missing.

- [ ] **Step 3: Implement**

In `src/imat_rag/cli.py`:

```python
@app.command()
def index(
    fresh: bool = typer.Option(
        False, "--fresh", help="Drop the index and embed everything again"
    ),
) -> None:
    """Embed every child chunk and build the searchable index.

    Resumes an interrupted build: chunks already in the index are skipped.
    """
    resolved = _resolve()

    def report(done: int, total: int) -> None:
        typer.echo(f"  embedded {done}/{total}", nl=False)
        typer.echo("\r", nl=False)

    typer.echo("loading BGE-M3 (first run downloads ~2.2 GB)...")
    children, parents = build_index(resolved, progress=report, fresh=fresh)
    typer.echo(f"\nindexed {children} children and {parents} parent sections")
    typer.echo(f"index at {resolved.index}")
```

- [ ] **Step 4: Run test, verify it passes**

Run: `uv run pytest tests/test_cli.py -x`
Expected: PASS

- [ ] **Step 5: Commit**

```
git add src/imat_rag/cli.py tests/test_cli.py
git commit -m "feat: rag index --fresh flag

Default is now resume; --fresh restores full rebuild.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 4: Final verification

- [ ] Run the full suite: `uv run pytest` — all green.
- [ ] Smoke-test resume semantics against a scratch index only (never against
      the real `master_kb/derived/index` while a build may be running): build
      a seeded tmp KB twice, assert second build embeds nothing.
- [ ] Confirm `git status` clean and commits present: `git log --oneline -4`

## Review Focus (for whoever reviews the output)

1. **Stale deletion before append** — order matters; a delete after append
   would remove the new row when ids collide after a revert.
2. **FTS always rebuilt** — a killed run can die after the last commit but
   before `build_fts`; skipping rebuild when `todo` is empty would leave a
   table that hybrid search cannot query.
3. **No schema change** — resumption reads `chunk_id` + `text` only; adding
   columns would break `table.add()` on the existing table.
4. **Return-value semantic change** in `build()` (per-run → total); grep for
   other callers before finalizing (currently only `cli.py` and tests).
5. **`chunk_id` computation untouched** — it is a content address also used
   by refresh/supersession logic (`vectors_of`, `remove_book`).