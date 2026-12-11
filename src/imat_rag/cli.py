"""Command line entry point."""

from __future__ import annotations

import functools
from datetime import datetime
from pathlib import Path

import typer

from imat_rag import config
from imat_rag.coverage import COURSE_NAMES
from imat_rag.coverage import coverage as report_coverage
from imat_rag.inbox import SourceRepoIsPublic
from imat_rag.inbox import ingest as take_inbox
from imat_rag.inbox import ingest_all as take_all_inboxes
from imat_rag.index.embed import load_encoder
from imat_rag.index.search import build as build_index
from imat_rag.index.search import search as run_search
from imat_rag.ingest.catalogue import Book, SourceTier, collect
from imat_rag.ingest.extract import ExtractConfig, describe, extract_book
from imat_rag.ingest.stage import DEFAULT_STAGING
from imat_rag.ingest.stage import sort_into as sort_inbox
from imat_rag.ingest.stage import take as take_staged
from imat_rag.ingest.staged import TIERS as STAGED_KINDS
from imat_rag.ingest.staged import academic_year, collect_staged, is_academic_year
from imat_rag.ingest.store import (
    ChunkConfig,
    Manifest,
    chunk_extracted_book,
    extracted_books,
    read_manifest,
    write_manifest,
)
from imat_rag.publish import CannotReachHub, NothingToPublish, RepositoryIsPublic
from imat_rag.publish import pull as pull_artifacts
from imat_rag.publish import push as push_artifacts
from imat_rag.refresh import NotInIntake, NotReady, Refreshed
from imat_rag.refresh import accept as accept_verdict
from imat_rag.refresh import pending as pending_decks
from imat_rag.refresh import refresh as refresh_deck
from imat_rag.refresh import reject as reject_verdict
from imat_rag.serve import serve as run_server
from imat_rag.supersession import REVIEW

app = typer.Typer(
    help="Retrieval over the MIA master's reading list.",
    no_args_is_help=True,
)


@app.callback()
def main() -> None:
    """Group the subcommands.

    Typer collapses an application with exactly one command into a bare
    command taking no subcommand name. This callback keeps ``rag <command>``
    working.
    """


_TIER_HELP = "basic, extra, staged, or one kind: " + ", ".join(STAGED_KINDS)

LEDGER_TIERS = {"basic": SourceTier.BASIC_BOOK, "extra": SourceTier.EXTRA_BOOK}
"""Tiers the bibliography ledgers describe. Everything else comes from intake."""


def _queue(resolved: config.Paths, tier: str) -> list[Book]:
    """The sources one `--tier` names, from whichever authority knows them.

    Books come from the ledgers, which is where a bibliography lives. Decks,
    exams and the rest come from `intake.json`, because no bibliography has a
    section for the slides of its own course.
    """
    if tier in LEDGER_TIERS:
        return collect(resolved, LEDGER_TIERS[tier])
    if tier == "staged":
        return collect_staged(resolved)
    if tier not in STAGED_KINDS:
        # Silence here would read as "no material", which is a different and
        # much more alarming answer than "you have misspelled the tier".
        message = (
            f"{tier!r} is not a tier; expected basic, extra, staged, "
            f"or one of {', '.join(STAGED_KINDS)}"
        )
        typer.secho(message, fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)
    return collect_staged(resolved, kinds=(tier,))


def _resolve() -> config.Paths:
    try:
        return config.resolve()
    except config.KnowledgeBaseNotFound as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc


@app.command()
def paths() -> None:
    """Show the resolved knowledge base and artifact locations."""
    resolved = _resolve()
    rows = [
        ("knowledge base", resolved.kb_root),
        ("courses", resolved.courses),
        ("extracted", resolved.extracted),
        ("figures", resolved.figures),
        ("chunks", resolved.chunks),
        ("index", resolved.index),
        ("manifest", resolved.manifest),
    ]
    width = max(len(label) for label, _ in rows)
    for label, path in rows:
        mark = " " if path.exists() else "?"
        typer.echo(f"{mark} {label.ljust(width)}  {path}")


@app.command()
def courses() -> None:
    """List the courses in the knowledge base."""
    for code, name in COURSE_NAMES.items():
        typer.echo(f"{code:<4} --> {name}")


@app.command()
def books(
    tier: str = typer.Option("basic", help=_TIER_HELP),
    probe: bool = typer.Option(False, help="Open each PDF to report pages and tier"),
) -> None:
    """List the corpus, as the ledgers and the intake record describe it."""
    resolved = _resolve()
    found = _queue(resolved, tier)

    for book in found:
        detail = ""
        if probe:
            described = describe(book)
            flags = " ".join(described.warnings)
            detail = f"{described.pages:>5}p {described.extraction_tier:<12} {flags}"
        typer.echo(f"{','.join(book.courses):<10} {book.slug[:58]:<58} {detail}")

    typer.echo(f"\n{len(found)} books in the {tier} tier")


@app.command()
def extract(
    slug: str = typer.Option("", help="Extract only this book"),
    limit: int = typer.Option(0, help="Stop after this many books (0 = all)"),
    tier: str = typer.Option("basic", help=_TIER_HELP),
    timeout: int = typer.Option(14400, help="Per-book timeout in seconds"),
) -> None:
    """Convert sources to Markdown. Safe to re-run: finished ones are skipped."""
    resolved = _resolve()
    queue = [b for b in _queue(resolved, tier) if not slug or b.slug == slug]
    if limit:
        queue = queue[:limit]
    if not queue:
        typer.secho("nothing to extract", fg=typer.colors.YELLOW, err=True)
        raise typer.Exit(code=1)

    done = skipped = failed = 0
    for position, book in enumerate(queue, start=1):
        typer.echo(f"[{position}/{len(queue)}] {book.slug}")
        try:
            meta = extract_book(resolved, book, ExtractConfig(), timeout=timeout)
        # One bad book must not abandon an eleven-hour run; the failure is
        # reported and the queue continues.
        except Exception as exc:  # noqa: BLE001  pylint: disable=broad-exception-caught
            failed += 1
            typer.secho(f"    failed: {exc}", fg=typer.colors.RED, err=True)
            continue
        if meta is None:
            skipped += 1
            typer.echo("    already current")
            continue
        done += 1
        typer.echo(
            f"    {meta.pages}p {meta.extraction_tier} "
            f"{meta.chars} chars {meta.figures} figures "
            f"pages {meta.page_span[0]}-{meta.page_span[1]}"
        )

    typer.echo(f"\nextracted {done}, already current {skipped}, failed {failed}")
    if failed:
        raise typer.Exit(code=1)


@app.command()
def chunk() -> None:
    """Chunk every extracted book and refresh the manifest."""
    resolved = _resolve()
    extracted = extracted_books(resolved)
    if not extracted:
        typer.secho("nothing extracted yet; run `rag extract`", fg=typer.colors.YELLOW)
        raise typer.Exit(code=1)

    entries = []
    for position, meta in enumerate(extracted, start=1):
        entry = chunk_extracted_book(resolved, meta)
        entries.append(entry)
        typer.echo(
            f"[{position}/{len(extracted)}] {entry.slug[:56]:<56} "
            f"{entry.chunks:>6} chunks ({entry.parents} parents)"
        )
    manifest = Manifest(chunk_config=ChunkConfig(), books=entries)
    write_manifest(resolved, manifest)
    typer.echo(f"\n{manifest.total_chunks} chunks across {len(manifest.books)} books")


@app.command()
def status() -> None:
    """Summarise what has been extracted and chunked so far."""
    resolved = _resolve()
    extracted = extracted_books(resolved)
    manifest = read_manifest(resolved)
    pages = sum(b.pages for b in extracted)
    scans = sum(1 for b in extracted if b.extraction_tier == "scan")

    typer.echo(f"extracted : {len(extracted)} books, {pages} pages, {scans} from scans")
    typer.echo(
        f"chunked   : {manifest.total_chunks} chunks across {len(manifest.books)} books"
    )
    for book in [b for b in extracted if b.warnings]:
        typer.echo(f"  ! {book.slug[:50]:<50} {'; '.join(book.warnings)}")


@app.command()
def coverage() -> None:
    """What the corpus does and does not contain, per course.

    The system is deliberately honest about its holes: a course with no
    acquired books gets no answer rather than one drawn from adjacent
    material.
    """
    for entry in report_coverage(_resolve()):
        if not entry.indexed:
            typer.secho(
                f"{entry.course:<4} {entry.name[:42]:<42} NO MATERIAL INDEXED",
                fg=typer.colors.YELLOW,
            )
            continue
        breakdown = ", ".join(
            f"{count} {kind}" for kind, count in sorted(entry.by_kind.items())
        )
        typer.echo(
            f"{entry.course:<4} {entry.name[:42]:<42} "
            f"{entry.books:>3} sources {entry.pages:>6} pages "
            f"{entry.chunks:>6} chunks"
        )
        typer.echo(f"{'':<47} {breakdown}")
        if entry.by_year:
            years = ", ".join(f"{year}: {n}" for year, n in entry.by_year.items())
            typer.echo(f"{'':<47} {years} · {entry.superseded} superseded")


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


@app.command()
def search(
    query: str = typer.Argument(..., help="What to look for"),
    limit: int = typer.Option(5, "--limit", "-k", help="How many passages"),
    course: str = typer.Option("", "--course", "-c", help="Scope to one course"),
    expand: bool = typer.Option(True, help="Return whole sections, not fragments"),
    full: bool = typer.Option(False, help="Print the whole passage"),
) -> None:
    """Search the corpus. Retrieval only — no model writes the answer."""
    resolved = _resolve()
    hits = run_search(resolved, query, limit=limit, course=course, expand=expand)
    if not hits:
        scope = f" for course {course}" if course else ""
        typer.secho(f"no material indexed{scope}", fg=typer.colors.YELLOW)
        raise typer.Exit(code=1)

    for position, hit in enumerate(hits, start=1):
        typer.secho(f"\n[{position}] {hit.citation}", fg=typer.colors.CYAN)
        typer.echo(
            f"    {hit.book_slug} · {'/'.join(hit.courses)} · score {hit.score:.3f}"
        )
        body = hit.text if full else hit.text[:400].replace("\n", " ")
        typer.echo(f"    {body}{'' if full else ' ...'}")


@app.command()
def inbox(
    repo: str = typer.Argument("", help="A contributor's repository, or all known"),
) -> None:
    """Take material from a contributor's repository into the corpus.

    Files are copied, never referenced: the source belongs to somebody else's
    account and may vanish. Nothing is guessed — a drop whose path does not say
    which course and which tier it belongs to is reported, not filed.
    """
    resolved = _resolve()
    try:
        reports = [take_inbox(resolved, repo)] if repo else take_all_inboxes(resolved)
    except (SourceRepoIsPublic, CannotReachHub) as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc

    if not reports:
        typer.secho(
            "no source repositories registered; pass one to add it",
            fg=typer.colors.YELLOW,
        )
        raise typer.Exit(code=1)

    for report in reports:
        typer.secho(f"\n{report.repo_id}", fg=typer.colors.CYAN)
        for drop in report.accepted:
            typer.echo(f"  + {drop.course}/{drop.kind:<7} {drop.filename}")
        for drop in report.stored:
            typer.echo(
                f"  ~ {drop.course}/{drop.kind:<7} {drop.filename} (not indexed yet)"
            )
        for drop in report.duplicates:
            typer.echo(f"  = {drop.filename} already in the corpus")
        for refused in report.rejected:
            typer.secho(f"  ! {refused.path}: {refused.reason}", fg=typer.colors.YELLOW)
        typer.echo(
            f"  {len(report.accepted)} taken, {len(report.stored)} stored, "
            f"{len(report.duplicates)} already held, {len(report.rejected)} refused"
        )

    typer.echo("\nnow run `rag extract`, `rag chunk`, `rag index`, `rag push`")


@app.command()
def stage(
    inbox_dir: str = typer.Argument(..., help="A flat directory of downloads"),
    into: str = typer.Option("", "--into", help="Where the sorted tree is built"),
) -> None:
    """Sort a flat drop of downloads into the tree the pipeline reads.

    Moodle gives one PDF at a time and no structure, so the name is the whole
    address: `<course>_<kind>_<topic>_<title>.pdf`. Nothing is guessed. A file
    named without its kind is left in the inbox and reported, because a
    guessed kind is a guessed tier and the tier decides which source wins.

    This touches no corpus. `rag take` is the step that does.
    """
    source = Path(inbox_dir)
    if not source.is_dir():
        typer.secho(f"{source} is not a directory", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)

    staging = Path(into) if into else _resolve().kb_root / DEFAULT_STAGING
    report = sort_inbox(source, staging)

    for named in report.sorted:
        typer.echo(f"  + {named.course}/{named.kind:<11} {named.topic}/{named.stem}")
    for named in report.already:
        typer.echo(f"  = {named.stem} already staged")
    for refused in report.unreadable:
        typer.secho(f"  ! {refused.filename}: {refused.reason}", fg=typer.colors.YELLOW)

    typer.echo(
        f"\n{len(report.sorted)} staged, {len(report.already)} already there, "
        f"{len(report.unreadable)} left to rename"
    )
    typer.echo(f"staging tree: {staging}")
    if report.unreadable:
        typer.echo("rename those in place, then run `rag stage` again")
    typer.echo("review the tree, then run `rag take`")


@app.command()
def take(
    from_dir: str = typer.Option("", "--from", help="The staging tree to take in"),
    pages: int = typer.Option(
        0, "--pages", help="Assume this page count instead of reading the PDFs"
    ),
    year: str = typer.Option(
        "", "--year", help="Course year it was taught in, e.g. 2026-27 (default: now)"
    ),
) -> None:
    """File a reviewed staging tree into the corpus and record it in the intake.

    The staging tree is the last moment a misnamed download is cheap to fix:
    once a file is in the corpus it has a slug, extracted Markdown and
    content-addressed chunk ids that all change when it is renamed.
    """
    taught = _academic_year(year)
    resolved = _resolve()
    staging = Path(from_dir) if from_dir else resolved.kb_root / DEFAULT_STAGING
    if not staging.is_dir() or not any(staging.rglob("*.pdf")):
        typer.secho(
            f"nothing staged in {staging}; run `rag stage` first",
            fg=typer.colors.YELLOW,
            err=True,
        )
        raise typer.Exit(code=1)

    report = take_staged(
        resolved, staging, pages_of=(lambda _: pages) if pages else None, year=taught
    )

    for named in report.taken:
        typer.echo(f"  + {named.course}/{named.kind:<11} {named.topic}/{named.stem}")
    for named in report.duplicates:
        typer.echo(f"  = {named.stem} already in the corpus")
    for refused in report.unreadable:
        typer.secho(f"  ! {refused.filename}: {refused.reason}", fg=typer.colors.YELLOW)

    typer.echo(
        f"\n{len(report.taken)} taken, {len(report.duplicates)} already held, "
        f"{len(report.unreadable)} refused"
    )
    if report.taken:
        typer.echo("now run `rag extract`, `rag chunk`, `rag index`, `rag push`")


def _academic_year(year: str) -> str:
    """The year given, checked, or the current course year."""
    if not year:
        return academic_year(datetime.now().astimezone().date())
    if not is_academic_year(year):
        # Vintages order as strings; `2026` would outrank every `2026-27`.
        typer.secho(
            f"{year!r} is not a course year; expected e.g. 2026-27",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=1)
    return year


@app.command()
def refresh(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    slug: str = typer.Argument("", help="One deck; default every one with no verdict"),
    accept: bool = typer.Option(False, "--accept", help="Confirm a reviewed verdict"),
    reject: bool = typer.Option(False, "--reject", help="Turn a supersession down"),
    report: bool = typer.Option(
        False, "--report", help="Write the diagnosis for a revised deck too"
    ),
    year: str = typer.Option("", "--year", help="Which course year is new"),
) -> None:
    """Measure whether this year's decks supersede last year's (ADR-0009).

    Graded without tokens: identical text, then the vectors the index already
    holds. A deck that changed a lot is recorded for review, with a short
    report in `derived/refresh/` for whoever judges it.
    """
    resolved = _resolve()
    if accept or reject:
        _decide(resolved, slug, accept=accept, reject=reject)
        return

    queue = [slug] if slug else pending_decks(resolved, _academic_year(year))
    if not queue:
        typer.echo(f"nothing to refresh for {_academic_year(year)}")
        return

    load = functools.cache(load_encoder)
    failed = 0
    for name in queue:
        try:
            done = refresh_deck(resolved, name, load=load, report=report)
        except NotInIntake as exc:
            typer.secho(str(exc), fg=typer.colors.RED, err=True)
            raise typer.Exit(code=1) from exc
        except NotReady as exc:
            failed += 1
            typer.secho(f"  ! {exc}", fg=typer.colors.YELLOW)
            continue
        _verdict(done)
    if failed and slug:
        raise typer.Exit(code=1)


def _decide(resolved: config.Paths, slug: str, *, accept: bool, reject: bool) -> None:
    if not slug or (accept and reject):
        typer.secho(
            "--accept and --reject take one deck, and not both",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=1)
    decide = accept_verdict if accept else reject_verdict
    if not decide(resolved, slug):
        typer.secho(f"no verdict recorded for {slug}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)
    typer.echo(f"{slug}: {'accepted' if accept else 'rejected'}")


def _verdict(done: Refreshed) -> None:
    record = done.record
    replaces = ", ".join(record.predecessors) or "nothing"
    typer.echo(
        f"  {record.successor}: {record.grade} (added {record.added:.2f}, "
        f"dropped {record.dropped:.2f}) supersedes {replaces}"
    )
    if done.indexed:
        typer.echo(f"    appended {done.indexed} children to the index")
    if done.report is not None:
        typer.echo(f"    report: {done.report}")
    if record.decided == REVIEW:
        typer.echo(
            f"    read it, then `rag refresh {record.successor} --accept` or --reject"
        )


@app.command()
def pull(
    revision: str = typer.Option(
        "", help="Pin an exact revision, or use the recorded one"
    ),
    sources: bool = typer.Option(False, help="Also fetch the source PDFs (~1.1 GB)"),
) -> None:
    """Download the corpus from the Hugging Face dataset repository."""
    typer.echo("downloading (~414 MB on a first pull, more with --sources)...")
    try:
        pointer = pull_artifacts(_resolve(), revision=revision, sources=sources)
    except CannotReachHub as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(f"pulled {pointer.repo_id} at {pointer.revision}")


@app.command()
def push(
    message: str = typer.Option("", "--message", "-m", help="Commit message"),
    sources: bool = typer.Option(True, help="Include the source PDFs"),
) -> None:
    """Publish the corpus, and record the revision for the group.

    Everything `master_kb` cannot keep in git goes up: the acquired PDFs and
    the derived artifacts, at the paths the knowledge base uses.
    """
    try:
        pointer = push_artifacts(_resolve(), message=message, sources=sources)
    except (NothingToPublish, RepositoryIsPublic, CannotReachHub) as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(f"pushed {pointer.repo_id} at {pointer.revision}")
    typer.echo(
        f"commit the pointer in {config.SIBLING_NAME} so the group can follow it"
    )


@app.command()
def serve(
    transport: str = typer.Option("stdio", help="stdio, sse or streamable-http"),
) -> None:
    """Expose search, fetch and coverage to an agent over MCP."""
    run_server(_resolve(), transport)


if __name__ == "__main__":
    app()
