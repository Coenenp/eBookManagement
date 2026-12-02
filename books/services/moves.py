"""Move-planning and move-execution service for the approved-book pipeline.

This is the single source of truth for ``move_approved``. Both the management
command and the moves page (UI) call :func:`plan_moves` (dry-run plan) and
:func:`run_moves` (execute the plan). ``fit_path`` and the pattern/target
helpers live here too, so the command stays a thin printer.
"""

import shutil
import uuid
from pathlib import Path, PurePosixPath, PureWindowsPath

from django.conf import settings
from django.db.models import Case, Count, IntegerField, Max, Value, When

from books.models import Book, FileMove, ScanFolder
from books.services.common import canonical_uuid
from books.utils.authors import author_file_as
from books.utils.renaming_engine import RenamingEngine, is_renamable
from books.utils.safe_move import NeedsReview, safe_move_book
from books.utils.safe_move.archive import default_archive_root, roots_overlap
from books.utils.safe_move.book import _cover_flag
from books.utils.safe_move.recovery import _archive_matches, _archive_present, _revert_db
from books.utils.safe_move.routine import _remove, _sha256

# The moves plan page shows at most this many rows; the exact total is still
# reported separately (see ``plan_moves``' ``count_total``).
MOVES_PAGE_LIMIT = 200

# A move in one of these states is still in flight; recover it with
# ``recover_file_moves --apply`` rather than re-selecting the book.
UNRESOLVED_STATES = (
    FileMove.State.PLANNED,
    FileMove.State.QUEUED,
    FileMove.State.TMP_WRITTEN,
    FileMove.State.TMP_VERIFIED,
    FileMove.State.ARCHIVED,
    FileMove.State.COMMITTED,
    FileMove.State.DB_UPDATED,
)

# Known-language books come first, then ``und``, then the empty value.
LANGUAGE_ORDER = Case(
    When(finalmetadata__language="und", then=Value(1)),
    When(finalmetadata__language="", then=Value(2)),
    When(finalmetadata__language__isnull=True, then=Value(2)),
    default=Value(0),
    output_field=IntegerField(),
)

# Per-content-type approved layout (used when neither --folder-pattern nor
# --filename-pattern is supplied).
EBOOK_SERIES_FOLDER = "${language_name}/Books/${author.sortname}/${bookseries.title}"
EBOOK_SERIES_FILENAME = "${author.sortname} - ${bookseries.title} #${bookseries.number} - ${title}.${ext}"
EBOOK_STANDALONE_FOLDER = "${language_name}/Books/${author.sortname}"
EBOOK_STANDALONE_FILENAME = "${author.sortname} - ${title}.${ext}"
COMIC_SERIES_FOLDER = "${language_name}/Comics/${bookseries.title}"
COMIC_SERIES_FILENAME = "${bookseries.title} #${bookseries.number} - ${title}.${ext}"
COMIC_STANDALONE_FOLDER = "${language_name}/Comics/${title}"
COMIC_STANDALONE_FILENAME = "${title}.${ext}"


def fit_path(target, limit=240):
    """Shorten an over-long ``target`` path to at most ``limit`` characters.

    Deterministic and lossless below the limit: at or under ``limit`` the path
    is returned unchanged. Above it, the filename stem (the title part) is
    shortened first — never below 20 characters plus the extension — and then
    the folder components are shortened from the deepest up. A backslash or a
    drive letter marks a Windows path (``PureWindowsPath``); otherwise the path
    is treated as POSIX. The drive or UNC root is always preserved, and after
    shortening no component ends in a trailing space or dot.
    """
    s = str(target)
    if len(s) <= limit:
        return s
    windows = "\\" in s or (len(s) >= 2 and s[0].isalpha() and s[1] == ":")
    cls = PureWindowsPath if windows else PurePosixPath
    p = cls(s)
    anchor = p.anchor
    stem = p.stem
    ext = p.suffix
    dirs = list(p.parts[1:-1])

    def _joined():
        return str(cls(anchor).joinpath(*dirs, stem + ext))

    # 1. Shorten the filename stem, keeping at least 20 characters + ext.
    while len(_joined()) > limit and len(stem) > 20:
        stem = stem[:-1]

    # 2. Shorten folder components from the deepest up.
    while len(_joined()) > limit:
        shortened = False
        for i in range(len(dirs) - 1, -1, -1):
            if len(dirs[i]) > 1:
                dirs[i] = dirs[i][:-1]
                shortened = True
                break
        if not shortened:
            break

    # 3. Strip trailing spaces and dots from every component.
    stem = stem.rstrip(" .")
    dirs = [d.rstrip(" .") for d in dirs]
    return str(cls(anchor).joinpath(*dirs, stem + ext))


def _build_queryset(scan_folder=None, language=None, content_type=None):
    qs = Book.objects.select_related("finalmetadata", "scan_folder")
    qs = qs.filter(finalmetadata__is_reviewed=True)
    if scan_folder:
        qs = qs.filter(scan_folder__path=scan_folder)
    if language:
        qs = qs.filter(finalmetadata__language__iexact=language)
    if content_type:
        qs = qs.filter(content_type=content_type)
    qs = qs.annotate(lang_order=LANGUAGE_ORDER).order_by(
        "lang_order",
        "scan_folder__name",
        "finalmetadata__final_series",
        "finalmetadata__final_series_number",
        "finalmetadata__final_title",
    )
    return qs


def _skip_reason(book):
    if book.scan_folder is None:
        return "no scan folder"
    row = FileMove.objects.filter(book=book).order_by("-pk").first()
    if row is None:
        return None
    if row.state in UNRESOLVED_STATES:
        return f"unresolved {row.state} (recover_file_moves --apply)"
    if row.state == FileMove.State.NEEDS_REVIEW:
        return "needs_review"
    if row.state in (FileMove.State.FAILED, FileMove.State.FAILED_VERIFICATION):
        return "failed"
    if row.state in (FileMove.State.PENDING_DELETION, FileMove.State.PURGED):
        return "completed"
    return None  # rolled_back -> eligible


def _patterns_for(book):
    """Return (folder_pattern, filename_pattern) for a book, or (None, None)."""
    fm = book.finalmetadata
    series = (fm.final_series if fm else None) or ""
    if book.content_type == "ebook":
        if series:
            return EBOOK_SERIES_FOLDER, EBOOK_SERIES_FILENAME
        return EBOOK_STANDALONE_FOLDER, EBOOK_STANDALONE_FILENAME
    if book.content_type == "comic":
        if series:
            return COMIC_SERIES_FOLDER, COMIC_SERIES_FILENAME
        return COMIC_STANDALONE_FOLDER, COMIC_STANDALONE_FILENAME
    return None, None


def _resolve_patterns(book, folder_pattern, filename_pattern):
    if folder_pattern is None and filename_pattern is None:
        return _patterns_for(book)
    default_folder, default_filename = _patterns_for(book)
    if folder_pattern is None:
        folder_pattern = default_folder
    if filename_pattern is None:
        filename_pattern = default_filename
    return folder_pattern, filename_pattern


def move_base_dir(book):
    """The move target's base directory for ``book``.

    The resolved ``DESTINATION_ROOT`` when set; otherwise the book's scan
    folder path. This is the single place that decides where organised books
    land, so every other target/prefix computation reads it through here.
    """
    root = getattr(settings, "DESTINATION_ROOT", None)
    if root:
        return Path(root).resolve()
    return Path(book.scan_folder.path)


def move_location_text():
    """The moves plan page's 'where files land' text.

    ``Files are moved to: <root>`` when ``DESTINATION_ROOT`` is set, otherwise
    ``Files are moved inside each scan folder``. The whole text comes from this
    one function so the template never decides it.
    """
    root = getattr(settings, "DESTINATION_ROOT", None)
    if root:
        return f"Files are moved to: {root}"
    return "Files are moved inside each scan folder"


def _compute_target(book, folder_pattern, filename_pattern):
    folder_pattern, filename_pattern = _resolve_patterns(
        book, folder_pattern, filename_pattern
    )
    engine = RenamingEngine()
    base_dir = move_base_dir(book)
    folder = engine.process_template(folder_pattern, book) if folder_pattern else ""
    filename = engine.process_template(filename_pattern, book, filename=True)
    target = base_dir / folder / filename if folder else base_dir / filename
    return fit_path(str(target), limit=232)


def _cover_flags(book):
    """Return the cover review flags for a book ([] when the cover is fine)."""
    final_cover_path = book.finalmetadata.final_cover_path if book.finalmetadata else ""
    flag = _cover_flag(final_cover_path) if final_cover_path else "cover-missing"
    return [flag] if flag is not None else []


def _is_inside(path, root):
    """True when resolved ``path`` is ``root`` or a descendant of it."""
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
        return True
    except (ValueError, OSError, RuntimeError):
        return False


def _destination_root_guards(entries, skipped):
    """Apply destination-root refusals and the target-collision rule to a plan.

    ``entries`` is the list of planned-entry dicts in plan order. Returns
    ``(entries, skipped, whole_refused)`` where entries whose target violates a
    destination root rule (or collides with an earlier target, comparing with
    ``casefold``) have moved to ``skipped`` (``{"id", "reason"}``). The collision
    rule always applies — the destination root set or unset — because two books
    in one scan folder can collide today. ``whole_refused`` is True when an
    overlapping root refused every entry (so ``total`` is zeroed rather than
    only reduced by the refused entries).
    """
    root = getattr(settings, "DESTINATION_ROOT", None)
    root_path = Path(root).resolve() if root else None
    whole_refused = False

    if root_path is not None:
        # (c) A root that overlaps any active scan folder or the archive root
        # (in either direction, or equal) refuses the whole plan.
        active_paths = list(
            ScanFolder.objects.filter(is_active=True).values_list("path", flat=True)
        )
        forbidden = list(active_paths)
        configured_archive = getattr(settings, "ARCHIVE_ROOT", None)
        if configured_archive:
            forbidden.append(str(configured_archive))
        for folder_path in active_paths:
            forbidden.append(default_archive_root(folder_path))
        if any(roots_overlap(root_path, f) for f in forbidden):
            whole_refused = True
            skipped = skipped + [
                {"id": e["id"], "reason": "destination root overlaps a scan folder or the archive root"}
                for e in entries
            ]
            return [], skipped, whole_refused

        kept = []
        for entry in entries:
            target = entry.get("target")
            if target is None:
                kept.append(entry)
                continue
            # (b) The target must not land inside any active scan folder.
            if any(_is_inside(target, sf) for sf in active_paths):
                skipped.append({"id": entry["id"], "reason": "move target is inside an active scan folder"})
                continue
            # (a) The target (normalised, parent segments resolved) must lie
            # inside the root.
            if not _is_inside(target, root_path):
                skipped.append({"id": entry["id"], "reason": "move target is outside the destination root"})
                continue
            kept.append(entry)
        entries = kept

    # (d) Target collision (casefold): the first entry with a target keeps it,
    # every later entry with an equal target is skipped. A ``None`` target is
    # ignored (never skipped as a collision).
    final = []
    seen = set()
    for entry in entries:
        target = entry.get("target")
        if target is None:
            final.append(entry)
            continue
        key = target.casefold()
        if key in seen:
            skipped.append({"id": entry["id"], "reason": "target-collision"})
            continue
        seen.add(key)
        final.append(entry)

    return final, skipped, whole_refused


def plan_moves(
    *,
    count_total=False,
    limit=50,
    scan_folder=None,
    language=None,
    content_type=None,
    folder_pattern=None,
    filename_pattern=None,
):
    """Return the move plan for approved books. Writes nothing.

    Returns a dict with two lists:

    * ``planned`` — one entry per book that will be move-attempted, each with
      ``id``, ``language``, ``source`` (current path), ``target`` (computed
      destination) and ``flags`` (cover review flags, ``[]`` when clean).
    * ``skipped`` — one entry per book that will not be moved, each with
      ``id`` and ``reason``.

    With ``count_total=False`` (the default) the scan stops as soon as
    ``limit`` books are planned, so ``skipped`` only holds the books scanned up
    to that point and the result has no ``total`` key.  With ``count_total=True``
    every approved book is scanned and the result carries an exact ``total`` of
    plannable books (``planned`` is still capped at ``limit``).

    Target-exists and cover flags are not applied here: those are dry-run
    reporting concerns (:func:`dry_run_report`) and runtime concerns
    (:func:`run_moves` re-checks target-exists; ``safe_move_book`` surfaces
    cover flags as ``NeedsReview``).
    """
    qs = _build_queryset(scan_folder=scan_folder, language=language, content_type=content_type)
    override = folder_pattern is not None or filename_pattern is not None

    planned = []
    skipped = []
    total = 0
    for book in qs:
        if not count_total and len(planned) >= limit:
            break
        if not is_renamable(book):
            continue
        reason = _skip_reason(book)
        if reason is None and not override:
            fp, _fn = _patterns_for(book)
            if fp is None:
                reason = "no pattern yet"
        if reason:
            skipped.append({"id": book.id, "reason": reason})
        else:
            if count_total:
                total += 1
            if len(planned) < limit:
                planned.append(book)

    entries = []
    for book in planned:
        try:
            target = _compute_target(book, folder_pattern, filename_pattern)
        except Exception:
            # A target that cannot be computed is left for run_moves, which
            # re-computes it and marks the book failed (see run_moves).
            target = None
        language_val = book.finalmetadata.language if book.finalmetadata else ""
        entries.append(
            {
                "id": book.id,
                "language": language_val,
                "source": book.file_path,
                "target": target,
                "flags": _cover_flags(book),
            }
        )

    before = len(entries)
    entries, skipped, whole_refused = _destination_root_guards(entries, skipped)
    removed = before - len(entries)

    result = {"planned": entries, "skipped": skipped}
    if count_total:
        # A whole-plan refusal (an overlapping root) zeroes the total rather
        # than only subtracting the entries that were in the page window.
        result["total"] = 0 if whole_refused else total - removed
    return result


def dry_run_report(plan):
    """Derive the dry-run view of a plan (target-exists and cover skips)."""
    planned_out = []
    dry_skips = []
    for entry in plan["planned"]:
        if entry["target"] is None:
            dry_skips.append({"id": entry["id"], "reason": "target error"})
        elif Path(entry["target"]).exists():
            dry_skips.append({"id": entry["id"], "reason": "target-exists"})
        elif entry["flags"]:
            dry_skips.append({"id": entry["id"], "reason": entry["flags"][0]})
        else:
            planned_out.append(entry)
    return {"planned": planned_out, "skipped": plan["skipped"] + dry_skips}


def _display_title_and_author(book, author_cache):
    """Return ``(title, author)`` for a book.

    ``title`` is the final title; ``author`` is ``author_file_as(final_author)``
    — the shared author-order function the renaming engine's ``${author.sortname}``
    also uses for a reviewed author (``Last, First`` from the stored order,
    otherwise ``sort_name``), so the skipped and status tables agree with the
    target path.  ``author_cache`` maps a final author name to its resolved
    order: each distinct name is resolved through ``author_file_as`` at most
    once (one cached lookup per name, so at most one page of rows), not in a
    single bulk query.  A co-authored book's resolved order can therefore
    differ from the engine's stored order for the target path.
    """
    fm = book.finalmetadata if book is not None else None
    title = (fm.final_title if fm else None) or ""
    if fm is None:
        return title, ""
    author = fm.final_author or ""
    if author not in author_cache:
        author_cache[author] = author_file_as(author) or ""
    return title, author_cache[author]


def plan_rows(plan, limit=MOVES_PAGE_LIMIT):
    """One display dict per planned book of a ``plan_moves`` result.

    ``plan`` is the dict ``plan_moves`` returns.  Returns a dict with:

    * ``rows`` — at most ``limit`` dicts, in plan order, each with ``id``,
      ``title``, ``last_name``, ``first_name``, ``series``, ``series_number``,
      ``language``, ``format``, ``cover`` (a JPEG data URI thumbnail or None),
      ``source``, ``folder``, ``filename`` and ``flags`` (the plan's cover
      flags).
    * ``total`` — the exact number of planned books (not capped).
    * ``shown`` — ``len(rows)``.
    * ``skipped`` — the plan's skipped list, each with ``id``, ``reason``,
      ``title`` and ``author``.
    """
    from books.models import Book
    from books.services.common import _cover_data_uri, _split_sortname, _target_parts
    from books.utils.renaming_engine import RenamingEngine

    entries = list(plan.get("planned", []))
    total = plan.get("total", len(entries))
    entries = entries[:limit]
    skipped = list(plan.get("skipped", []))

    book_ids = [e["id"] for e in entries] + [s["id"] for s in skipped]
    books = {
        b.id: b
        for b in Book.objects.select_related("finalmetadata", "scan_folder")
        .filter(id__in=book_ids)
    }

    engine = RenamingEngine()
    rows = []
    for entry in entries:
        book = books.get(entry["id"])
        fm = book.finalmetadata if book is not None else None
        last_name = ""
        first_name = ""
        if book is not None:
            engine.current_book = book
            sortname = engine._get_author_sortname() or ""
            last_name, first_name = _split_sortname(sortname)
        cover_path = (fm.final_cover_path if fm else None) or ""
        folder, filename = _target_parts(entry.get("target"), book)
        rows.append(
            {
                "id": entry["id"],
                "title": (fm.final_title if fm else None) or "",
                "last_name": last_name,
                "first_name": first_name,
                "series": (fm.final_series if fm else None) or "",
                "series_number": (fm.final_series_number if fm else None) or "",
                "language": entry.get("language") or "",
                "format": book.file_format if book is not None else "",
                "cover": _cover_data_uri(cover_path),
                "source": entry.get("source") or "",
                "folder": folder,
                "filename": filename,
                "flags": list(entry.get("flags") or []),
            }
        )

    skipped_out = []
    author_cache = {}
    for skip in skipped:
        book = books.get(skip["id"])
        title, author = _display_title_and_author(book, author_cache)
        skipped_out.append(
            {"id": skip["id"], "reason": skip["reason"], "title": title, "author": author}
        )

    return {
        "rows": rows,
        "total": total,
        "shown": len(rows),
        "skipped": skipped_out,
    }


def run_moves(plan, *, folder_pattern=None, filename_pattern=None, callback=None, stop_check=None):
    """Execute a move plan through ``safe_move_book`` and the FileMove journal.

    Returns a dict with the per-book ``results`` (in execution order), the
    ``extra_skipped`` books discovered at runtime (not approved, target now
    exists, recomputed target differs, book deleted), the counts
    ``moved``/``needs_review``/``failed``/``skipped`` and the run's ``batch_id``.

    ``callback``, when given, is called as ``callback(book_id, result, index,
    total)`` after each attempted book, where ``result`` is one of ``"moved"``,
    ``"needs_review"``, ``"failed"``, ``"plan changed"``, ``"not approved"``,
    ``"target-exists"`` or ``"deleted"``. ``stop_check``, when given, is a
    no-argument callable evaluated between books; when it returns truthy the run
    ends cleanly and the remaining books are reported as ``"not run"``.
    """
    batch_id = str(uuid.uuid4())
    moved = needs_review = failed = 0
    extra_skipped = []
    results = []
    planned = plan["planned"]
    total = len(planned)

    def _notify(book_id, result, index):
        if callback is not None:
            callback(book_id, result, index, total)

    for index, entry in enumerate(planned):
        book_id = entry["id"]

        # Stop check, evaluated between books (never before the first).
        if index > 0 and stop_check is not None and stop_check():
            for rest in planned[index:]:
                results.append({"id": rest["id"], "result": "not run"})
            break

        try:
            book = Book.objects.get(pk=book_id)
        except Book.DoesNotExist:
            # A book deleted between plan and run is skipped, not fatal.
            extra_skipped.append({"id": book_id, "reason": "deleted"})
            _notify(book_id, "deleted", index)
            continue

        # Re-check approval immediately before the move.
        if not is_renamable(book):
            extra_skipped.append({"id": book.id, "reason": "not approved"})
            _notify(book.id, "not approved", index)
            continue

        max_pk_before = FileMove.objects.aggregate(mx=Max("pk"))["mx"] or 0
        notify = None  # (result) to report after this book's bookkeeping is done
        try:
            target = _compute_target(book, folder_pattern, filename_pattern)
            planned_target = entry.get("target")
            # Execute the target shown in the plan; refuse a book whose
            # recomputed target has since changed.
            if planned_target is not None and target != planned_target:
                extra_skipped.append({"id": book.id, "reason": "plan changed"})
                notify = "plan changed"
            elif Path(target).exists():
                extra_skipped.append({"id": book.id, "reason": "target-exists"})
                notify = "target-exists"
            else:
                cover_path = book.finalmetadata.final_cover_path if book.finalmetadata else None
                safe_move_book(book, target, cover_path=cover_path)
                moved += 1
                results.append({"id": book.id, "result": "moved"})
                notify = "moved"
        except NeedsReview as exc:
            needs_review += 1
            results.append({"id": book.id, "result": "needs_review", "codes": list(exc.codes)})
            notify = "needs_review"
        except Exception as exc:
            failed += 1
            results.append({"id": book.id, "result": "failed", "error": str(exc)})
            notify = "failed"
        finally:
            # Tag only this book's journal rows created during the call
            # (the main move plus its companions) with the run's batch id.
            FileMove.objects.filter(book=book, pk__gt=max_pk_before).update(batch_id=batch_id)
        # The callback runs after the book's bookkeeping so a raising callback
        # can never turn a completed move into a failure or double-count it.
        _notify(book.id, notify, index)

    skipped = len(plan["skipped"]) + len(extra_skipped)
    return {
        "results": results,
        "extra_skipped": extra_skipped,
        "moved": moved,
        "needs_review": needs_review,
        "failed": failed,
        "skipped": skipped,
        "batch_id": batch_id,
    }


def move_status(batch_id=None, limit=50):
    """Read-only status for the moves page. Writes nothing.

    Returns a dict:

    * ``counts_per_state`` — mapping of every ``FileMove`` state to its row
      count (states with no rows are absent).
    * ``counts_per_batch`` — mapping of ``batch_id`` to its row count (rows
      without a batch id are excluded).
    * ``review_rows`` — the latest rows in ``needs_review``, ``failed`` or
      ``failed_verification``, each with ``id``, ``book_id``, ``state``,
      ``error`` and ``review_flags``.
    * ``completed_rows`` — the latest rows in ``pending_deletion`` or
      ``purged``, each with ``id``, ``book_id``, ``state`` and ``target_path``.
    """
    qs = FileMove.objects.all()
    if batch_id:
        qs = qs.filter(batch_id=batch_id)

    counts_per_state = dict(
        qs.order_by()
        .values("state")
        .annotate(n=Count("id"))
        .values_list("state", "n")
    )

    counts_per_batch = dict(
        qs.exclude(batch_id="")
        .order_by()
        .values("batch_id")
        .annotate(n=Count("id"))
        .values_list("batch_id", "n")
    )

    review_states = (
        FileMove.State.NEEDS_REVIEW,
        FileMove.State.FAILED,
        FileMove.State.FAILED_VERIFICATION,
    )
    review_rows = list(
        qs.filter(state__in=review_states)
        .order_by("-pk")[:limit]
        .values("id", "book_id", "state", "error", "review_flags")
    )

    completed_states = (FileMove.State.PENDING_DELETION, FileMove.State.PURGED)
    completed_rows = list(
        qs.filter(state__in=completed_states)
        .order_by("-pk")[:limit]
        .values("id", "book_id", "state", "source_path", "target_path")
    )

    # One entry per completed move batch (rows in pending_deletion/purged),
    # newest first, so the undo page can offer each batch for a revert.
    completed_batches = [
        {
            "batch_id": r["batch_id"],
            "date": r["last"],
            "count": r["n"],
        }
        for r in (
            qs.filter(state__in=completed_states)
            .exclude(batch_id="")
            .order_by()
            .values("batch_id")
            .annotate(n=Count("id"), last=Max("created_at"))
            .order_by("-last")
        )
    ]

    return {
        "counts_per_state": counts_per_state,
        "counts_per_batch": counts_per_batch,
        "review_rows": review_rows,
        "completed_rows": completed_rows,
        "completed_batches": completed_batches,
    }


def status_view_data(batch_id=None, limit=50):
    """Wrap ``move_status`` into what the moves status page shows.

    Returns a dict with ``counts_per_state`` (mapping of every ``FileMove``
    state to its row count), ``in_flight`` / ``in_flight_count`` (the rows in an
    unresolved, recoverable state), ``needs_review_rows`` (``{id, book_id,
    title, author, flag_codes}``), ``failed_rows`` (``{id, book_id, title,
    author, error}``) and ``completed_rows`` (``{id, book_id, title, author,
    source, target}``).  The ``title``/``author`` are resolved with one bulk
    ``FinalMetadata`` lookup for every referenced book id (not one query per
    row).  The splitting is done here from ``move_status``'s rows, so the view
    holds no query logic.
    """
    from books.models import Book

    status = move_status(batch_id=batch_id, limit=limit)
    counts_per_state = status["counts_per_state"]
    in_flight_count = sum(counts_per_state.get(state, 0) for state in UNRESOLVED_STATES)

    needs_review_rows = [
        {"id": r["id"], "book_id": r["book_id"], "flag_codes": list(r["review_flags"] or [])}
        for r in status["review_rows"]
        if r["state"] == FileMove.State.NEEDS_REVIEW
    ]
    failed_rows = [
        {"id": r["id"], "book_id": r["book_id"], "error": r["error"]}
        for r in status["review_rows"]
        if r["state"] in (FileMove.State.FAILED, FileMove.State.FAILED_VERIFICATION)
    ]
    completed_rows = [
        {"id": r["id"], "book_id": r["book_id"], "source": r["source_path"], "target": r["target_path"]}
        for r in status["completed_rows"]
    ]

    book_ids = [r["book_id"] for r in needs_review_rows + failed_rows + completed_rows]
    books = {
        b.id: b
        for b in Book.objects.select_related("finalmetadata").filter(id__in=book_ids)
    }
    author_cache = {}

    def _attach(rows):
        for row in rows:
            row["title"], row["author"] = _display_title_and_author(
                books.get(row["book_id"]), author_cache
            )
        return rows

    needs_review_rows = _attach(needs_review_rows)
    failed_rows = _attach(failed_rows)
    completed_rows = _attach(completed_rows)

    return {
        "counts_per_state": counts_per_state,
        "in_flight": in_flight_count > 0,
        "in_flight_count": in_flight_count,
        "needs_review_rows": needs_review_rows,
        "failed_rows": failed_rows,
        "completed_rows": completed_rows,
    }


def _remove_empty_dirs(path, stop):
    """Remove ``path`` and its empty ancestors, stopping before ``stop``.

    Used after a revert deletes moved files: the folders left empty by the
    deletion are removed, but the scan folder root is preserved. When ``stop``
    is not an ancestor of ``path`` (or equal to it) nothing is removed at all,
    so a climb can never reach outside the scan folder.
    """
    stop_r = Path(stop).resolve()
    p = Path(path).resolve()
    try:
        p.relative_to(stop_r)
    except ValueError:
        return  # stop is not an ancestor of path: no cleanup
    while p != stop_r and p.is_dir():
        try:
            p.rmdir()  # only succeeds on an empty directory
        except OSError:
            break
        p = p.parent


def _target_modified(row):
    """True when the moved target still exists and no longer matches ``new_sha256``."""
    tgt = Path(row.target_path)
    if not tgt.is_file():
        return False  # already gone is fine
    return bool(row.new_sha256) and _sha256(tgt) != row.new_sha256


def _source_exists(row):
    """True when the source already exists with content that differs from the archive."""
    src = Path(row.source_path)
    if not src.is_file():
        return False
    return bool(row.archived_sha256) and _sha256(src) != row.archived_sha256


def _source_changed(row):
    """True when a keep-source row's source is missing or no longer hashes to
    ``original_sha256`` (deleting the target would remove the only copy)."""
    src = Path(row.source_path)
    if not src.is_file():
        return True
    return bool(row.original_sha256) and _sha256(src) != row.original_sha256


def _revert_stop_folder(row):
    """The empty-dir cleanup stop folder for one journal row.

    The destination root when ``DESTINATION_ROOT`` is set and the row's target
    lies inside it; otherwise the book's scan folder. A legacy row moved before
    the setting existed still sits inside the scan folder, so its cleanup stops
    there.
    """
    if row.book is None or row.book.scan_folder is None:
        return ""
    base = move_base_dir(row.book)
    try:
        Path(row.target_path).parent.resolve().relative_to(Path(base).resolve())
    except ValueError:
        return row.book.scan_folder.path
    return str(base)


def revert_moves(batch_id=None, book_ids=None, execute=False):
    """Revert completed moves back to their archived originals.

    Selects the completed (``pending_deletion`` / ``purged``) journal rows for a
    ``batch_id`` or a list of ``book_ids`` (both optional; when neither is given
    nothing is selected). The plan is deduplicated, rows already ``rolled_back``
    are ignored, and every selected row must pass all of the following checks —
    otherwise the whole revert is refused and nothing changes:

    * ``unverifiable`` — the row has no ``new_sha256``; or ``archived_path`` is
      set and ``archived_sha256`` is empty; or ``archived_path`` is empty and
      ``original_sha256`` is empty (a keep-source row that cannot be verified).
    * ``archive-missing`` — the archived original is missing.
    * ``archive-hash-mismatch`` — the archive no longer hashes to the journal.
    * ``target-modified`` — the target still exists and no longer matches
      ``new_sha256`` (a target that is already gone is fine).
    * ``source-exists`` — the source already exists with different content than
      the archive (a source with the same hash is fine, so a rerun after a
      partial failure continues).
    * ``source-changed`` — a keep-source row (empty ``archived_path``) whose
      source is missing or no longer hashes to ``original_sha256``; deleting the
      target would remove the only verified copy.

    With ``execute=False`` (the default) the plan, the refusals and the counts
    are returned and nothing on disk or in the database changes. With
    ``execute=True`` each row's archived original is restored to ``source_path``,
    the moved file (``target_path``) is deleted, the folders left empty are
    removed, the ``BookFile``/``FinalMetadata`` paths are reset from
    ``previous_paths`` (via the shared safe-move ``_revert_db``) and the row is
    set ``rolled_back``, along with every journal row with the same move
    identity (the deduplicated duplicates). A keep-source row (empty
    ``archived_path``) skips the archive restore: its source stays in place and
    only its target is deleted (the DB paths are still reset with ``_revert_db``).
    Re-running on already-rolled-back
    rows reports nothing to do. An exception during one row's revert is caught:
    that row is reported in ``failed``, stays ``pending_deletion``, and the run
    stops there (already-reverted rows stay reverted).

    Returns ``{plan, refusals, failed, counts, dry_run}`` where ``plan`` is one
    entry per selected row, ``refusals`` lists ``{id, reason}``, ``failed``
    lists ``{id, reason}`` for rows whose revert raised, ``counts`` has
    ``planned``/``restored``/``refused``/``nothing_to_do``, and ``dry_run`` is
    True unless ``execute`` was passed.
    """
    S = FileMove.State
    revertable = (S.PENDING_DELETION, S.PURGED)

    qs = FileMove.objects.filter(state__in=revertable)
    if batch_id:
        qs = qs.filter(batch_id=batch_id)
    if book_ids:
        qs = qs.filter(book_id__in=book_ids)
    if not batch_id and not book_ids:
        qs = qs.none()

    # Deduplicate (by row, then by move identity) and keep a stable order.
    rows = []
    seen = set()
    for row in qs.order_by("pk"):
        key = (row.book_id, row.source_path, row.target_path, row.archived_path)
        if key in seen:
            continue
        seen.add(key)
        rows.append(row)

    plan = [
        {
            "id": row.id,
            "book_id": row.book_id,
            "kind": row.kind,
            "db_field": row.db_field,
            "source_path": row.source_path,
            "target_path": row.target_path,
            "archived_path": row.archived_path,
        }
        for row in rows
    ]

    # Refuse the whole revert when a row has no archive/new hash to verify
    # against, any archive is missing or hashes wrong, a target was modified in
    # place, or a source has reappeared with different content.
    refusals = []
    for row in rows:
        if (
            not row.new_sha256
            or (row.archived_path and not row.archived_sha256)
            or (not row.archived_path and not row.original_sha256)
        ):
            refusals.append({"id": row.id, "reason": "unverifiable"})
        elif not row.archived_path:
            # Keep-source row: no archive was ever written, so skip the archive
            # checks; the source must still verify, then the target check runs.
            if _source_changed(row):
                refusals.append({"id": row.id, "reason": "source-changed"})
            elif _target_modified(row):
                refusals.append({"id": row.id, "reason": "target-modified"})
        elif not _archive_present(row):
            refusals.append({"id": row.id, "reason": "archive-missing"})
        elif not _archive_matches(row):
            refusals.append({"id": row.id, "reason": "archive-hash-mismatch"})
        elif _target_modified(row):
            refusals.append({"id": row.id, "reason": "target-modified"})
        elif _source_exists(row):
            refusals.append({"id": row.id, "reason": "source-exists"})

    counts = {
        "planned": len(rows),
        "restored": 0,
        "refused": len(refusals),
        "nothing_to_do": len(rows) == 0,
    }

    failed = []

    if not execute:
        return {"plan": plan, "refusals": refusals, "failed": failed, "counts": counts, "dry_run": True}

    if refusals:
        # Refuse the whole revert: change nothing.
        return {"plan": plan, "refusals": refusals, "failed": failed, "counts": counts, "dry_run": False}

    cleanup = []  # (target_parent, scan_folder_root) for empty-folder removal
    for row in rows:
        try:
            if row.archived_path:
                # Restore the archived original to the (empty) source path.
                src = Path(row.source_path)
                src.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(row.archived_path, str(src))
            # A keep-source row (empty archived_path) has no archive copy: its
            # source stays in place, so only the moved target is deleted.
            _remove(row.target_path)
            _revert_db(row)  # reset BookFile/FinalMetadata paths from previous_paths
            # Roll back this row and every journal row with the same move
            # identity (the deduplicated duplicates) so a re-run finds nothing.
            FileMove.objects.filter(
                book_id=row.book_id,
                source_path=row.source_path,
                target_path=row.target_path,
                archived_path=row.archived_path,
            ).update(state=S.ROLLED_BACK)
            cleanup.append((Path(row.target_path).parent, _revert_stop_folder(row)))
            counts["restored"] += 1
        except Exception as exc:
            # Report this row and stop: already-reverted rows stay reverted and
            # this row stays pending_deletion for a later rerun.
            failed.append({"id": row.id, "reason": f"failed: {exc}"})
            break

    for parent, stop in cleanup:
        if stop:
            _remove_empty_dirs(parent, stop)

    return {"plan": plan, "refusals": refusals, "failed": failed, "counts": counts, "dry_run": False}


def _parse_undo_selection(batch, book_ids):
    """Parse and validate an undo selection; return ``(batch_id, book_ids, error)``.

    ``batch`` is a raw batch id string and ``book_ids`` a raw comma separated
    string (both optional).  A batch id must be the canonical lowercase uuid
    form; a book ids list must be whole numbers and at most ``MOVES_PAGE_LIMIT``
    ids; at least one of the two must be present.  On any failure the returned
    ``error`` is True and the first two values are ``None``.
    """
    batch_id = (batch or "").strip() or None
    raw_ids = (book_ids or "").strip() or None

    if batch_id is not None:
        canonical = canonical_uuid(batch_id)
        if canonical is None or canonical != batch_id:
            return None, None, True

    parsed_ids = None
    if raw_ids is not None:
        parts = [p.strip() for p in raw_ids.split(",") if p.strip()]
        if not parts or any(not p.isdigit() for p in parts):
            return None, None, True
        parsed_ids = [int(p) for p in parts]
        if len(parsed_ids) > MOVES_PAGE_LIMIT:
            return None, None, True

    if batch_id is None and parsed_ids is None:
        return None, None, True

    return batch_id, parsed_ids, False


def _undo_plan_rows(plan):
    """One display dict per revert plan row, with title and author resolved via
    a single bulk ``Book``/``FinalMetadata`` lookup (not one query per row)."""
    from books.models import Book

    book_ids = [e["book_id"] for e in plan]
    books = {
        b.id: b
        for b in Book.objects.select_related("finalmetadata").filter(id__in=book_ids)
    }
    author_cache = {}
    rows = []
    for e in plan:
        book = books.get(e["book_id"])
        title, author = _display_title_and_author(book, author_cache)
        rows.append(
            {
                "id": e["id"],
                "book_id": e["book_id"],
                "title": title,
                "author": author,
                "source_path": e["source_path"],
                "target_path": e["target_path"],
                "archived_path": e["archived_path"],
            }
        )
    return rows


def undo_view_data(batch=None, book_ids=None):
    """The undo page's data: the completed batches and, when a selection is
    given and valid, the dry-run plan and refusals of ``revert_moves`` as
    display rows.  Writes nothing."""
    from books.services.move_jobs import current_job

    status = move_status()
    data = {
        "batches": status["completed_batches"],
        "batch_id": None,
        "book_ids": None,
        "selection_error": None,
        "rows": [],
        "refusals": [],
        "counts": None,
        "job": current_job(),
    }

    if not (batch or "").strip() and not (book_ids or "").strip():
        return data

    batch_id, parsed_ids, error = _parse_undo_selection(batch, book_ids)
    if error:
        data["selection_error"] = "refusing: invalid selection"
        return data

    data["batch_id"] = batch_id
    data["book_ids"] = parsed_ids
    result = revert_moves(batch_id=batch_id, book_ids=parsed_ids, execute=False)
    data["counts"] = result["counts"]
    data["refusals"] = [
        {"id": r["id"], "reason": r["reason"]} for r in result["refusals"]
    ]
    data["rows"] = _undo_plan_rows(result["plan"])
    return data


def undo_moves(batch_id=None, book_ids=None, typed_count=None):
    """Undo a selection of completed moves (the POST action of the undo page).

    Recomputes the dry run at POST time and refuses (changing nothing) with
    ``refusing: invalid selection``, ``refusing: nothing to undo``,
    ``refusing: N rows refused, nothing changed, see the dry run``,
    ``refusing: typed X, undo plans Y`` or ``refusing: a move run is in
    progress``.  A dry run with any refused row blocks the undo (before the
    typed count is checked) and never calls ``revert_moves(execute=True)``.
    When the execute still refuses every row (a change between the dry run and
    the execute), the refusal is returned with the same text pattern rather
    than a success.  Otherwise the revert runs and returns ``undone R of P
    moves`` (R restored, P planned) plus the failed rows and refusals.  The
    single implementation of the revert is :func:`revert_moves` (the same
    function the command calls).
    """
    from books.services.move_jobs import current_job

    batch_id, book_ids, error = _parse_undo_selection(batch_id, book_ids)
    if error:
        return {"refusal": "refusing: invalid selection"}

    if current_job() is not None:
        return {"refusal": "refusing: a move run is in progress"}

    dry = revert_moves(batch_id=batch_id, book_ids=book_ids, execute=False)
    planned = dry["counts"]["planned"]
    refused = dry["counts"]["refused"]
    if planned == 0:
        return {"refusal": "refusing: nothing to undo"}
    if refused:
        return {"refusal": f"refusing: {refused} rows refused, nothing changed, see the dry run"}
    if typed_count != planned:
        return {"refusal": f"refusing: typed {typed_count}, undo plans {planned}"}

    result = revert_moves(batch_id=batch_id, book_ids=book_ids, execute=True)
    restored = result["counts"]["restored"]
    refused = result["counts"]["refused"]
    if restored == 0 and refused:
        return {"refusal": f"refusing: {refused} rows refused, nothing changed, see the dry run"}
    return {
        "message": f"undone {restored} of {planned} moves",
        "restored": restored,
        "failed": result["failed"],
        "refusals": result["refusals"],
        "planned": planned,
    }
