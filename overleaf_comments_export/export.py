from __future__ import annotations

import json
import logging
import os
import re
import shutil
from bisect import bisect_right
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable

from . import __version__
from .anchors import build_line_starts, resolve_anchor
from .history import CONTEXT as HISTORY_CONTEXT, Past, locate_lost, mostly_there, recover_anchors
from .annotate import ANNOTATE_STYLES, annotate_document
from .client import OVERLEAF_BASE, OverleafClient, UserFacingError, base_url_for, parse_project_id
from .filenames import place_docs
from .model import (
    AnchoredComment,
    DocText,
    Message,
    SourceContext,
    Thread,
    TrackedChange,
)
from .render import render_markdown, render_response_letter
from .docorder import flatten, locate, pick_root_path, reachable
from .sections import (enclosing_float, find_floats, find_headings,
                       nearest_heading)
from .sheets import write_xlsx
from .viewer import render_viewer
from .since import (SINCE_FILENAME, compare, load_previous, render_since,
                    short_ids)

SCHEMA_VERSION = "1.3"
# Characters of surrounding text captured on either side of an anchor. The
# renderer clips this to ~70 chars for compact mode and shows the full window
# for detailed mode, so the larger capture costs us at most a few KB per
# project but gives detailed mode actual extra context to show.
CONTEXT_CHARS_BEFORE = 160
CONTEXT_CHARS_AFTER = 160

logger = logging.getLogger("overleaf_comments_export")


def _to_ms(value: Any) -> int | None:
    """Accept ms-int, numeric string, or ISO 8601 string. Return ms since epoch."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        s = value.strip()
        if s.isdigit() or (s.startswith("-") and s[1:].isdigit()):
            return int(s)
        try:
            iso = s.replace("Z", "+00:00")
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp() * 1000)
        except ValueError:
            return None
    return None

ProgressCallback = Callable[[str], None]
# Returns True when the user has asked for the export to stop.
CancelCheck = Callable[[], bool]


class ExportCancelled(BaseException):
    """The user asked for the export to stop.

    Not an error, and nothing is left behind. Every file is written into a
    staging folder and moved into place in one step at the very end, so
    stopping at any point leaves the chosen folder exactly as it was. This
    briefly carried a list of what had already landed, back when output went
    straight to the destination and the promise of an empty folder was not
    one the code could keep.
    """


def _noop_progress(_: str) -> None:
    pass


def _stop_if_asked(should_cancel: CancelCheck | None) -> None:
    """Cooperative cancellation.

    A network call already in flight cannot be interrupted from here, and
    neither can reading a browser's cookie store, so the checks sit at every
    step boundary and inside the loops that do the repeated work. In practice
    that is where an export spends its time, so stopping takes effect within a
    document rather than at the very end.
    """
    if should_cancel is not None and should_cancel():
        raise ExportCancelled()


@dataclass
class ExportResult:
    project_id: str
    markdown_path: Path
    json_path: Path
    log_path: Path
    thread_count: int
    open_count: int
    resolved_count: int
    tracked_change_count: int
    stale_anchor_count: int
    jsonl_path: Path | None = None
    by_reviewer_dir: Path | None = None
    agents_path: Path | None = None
    response_letter_path: Path | None = None
    annotated_dir: Path | None = None
    annotated_pdf_path: Path | None = None
    source_dir: Path | None = None
    xlsx_path: Path | None = None
    viewer_path: Path | None = None
    since_path: Path | None = None
    since_summary: str | None = None
    # Overleaf's own name for the project. The window remembers it so a paper
    # can be picked from a list by name rather than by a 24-character id.
    project_title: str = ""


def _build_user_map(threads_raw: dict[str, Any]) -> dict[str, dict[str, str]]:
    users: dict[str, dict[str, str]] = {}
    for thread in threads_raw.values():
        if not isinstance(thread, dict):
            continue
        for msg in thread.get("messages", []) or []:
            uid = msg.get("user_id") or msg.get("userId")
            if not uid:
                continue
            user = msg.get("user") or {}
            name = (
                user.get("name")
                or " ".join(
                    p for p in [user.get("first_name"), user.get("last_name")] if p
                ).strip()
                or None
            )
            email = user.get("email")
            existing = users.setdefault(str(uid), {})
            if name and not existing.get("name"):
                existing["name"] = name
            if email and not existing.get("email"):
                existing["email"] = email
    return users


def _parse_threads(threads_raw: dict[str, Any]) -> dict[str, Thread]:
    out: dict[str, Thread] = {}
    for tid, t in threads_raw.items():
        if not isinstance(t, dict):
            continue
        messages: list[Message] = []
        for m in t.get("messages", []) or []:
            user = m.get("user") or {}
            name = (
                user.get("name")
                or " ".join(
                    p for p in [user.get("first_name"), user.get("last_name")] if p
                ).strip()
                or None
            )
            messages.append(
                Message(
                    id=str(m.get("id") or m.get("_id") or ""),
                    content=m.get("content") or "",
                    timestamp_ms=_to_ms(m.get("timestamp")) or 0,
                    user_id=str(m.get("user_id") or m.get("userId") or ""),
                    user_name=name,
                    user_email=user.get("email"),
                    edited_at_ms=_to_ms(m.get("edited_at")),
                )
            )
        out[tid] = Thread(
            id=tid,
            messages=messages,
            resolved=bool(t.get("resolved", False)),
            resolved_at_ms=_to_ms(t.get("resolved_at")),
            resolved_by_user_id=(
                str(t["resolved_by_user_id"]) if t.get("resolved_by_user_id") else None
            ),
        )
    return out


def safe_relative(pathname: str, doc_id: str) -> Path:
    """A project path turned into something safe to write inside the export.

    The name reaches us from Overleaf's file tree or, when that is unavailable,
    from a download's Content-Disposition and the project's path list. None of
    those is checked by anyone before it arrives here, and a name like
    `../../elsewhere` would write outside the folder the user chose. Overleaf
    is not hostile, but writing files is not the place to rely on that.
    """
    if pathname.startswith("<unknown-"):
        return Path(f"unknown-{doc_id}.tex")
    # Split the string rather than parsing it as a path. Path semantics differ
    # by platform: on Windows the root of "/etc/passwd" is a backslash, which a
    # filter written for "/" lets through, and the absolute path that comes out
    # replaces the output folder entirely when joined to it.
    parts = [
        part for part in pathname.replace("\\", "/").split("/")
        if part not in ("", ".", "..") and not (len(part) == 2 and part[1] == ":")
    ]
    return Path(*parts) if parts else Path(f"unknown-{doc_id}.tex")


def _build_doc_text(doc_id: str, pathname: str, text: str) -> DocText:
    # Always extract LaTeX headings — the doc text we get from Overleaf IS
    # LaTeX, even when our file-tree mapping fell back to "<unknown-...>".
    line_starts = build_line_starts(text)
    headings = find_headings(text, line_starts)
    return DocText(
        doc_id=doc_id,
        pathname=pathname,
        text=text,
        line_starts=line_starts,
        headings=headings,
        floats=find_floats(text, line_starts),
    )


_WHITESPACE_RE = re.compile(r"\s+")


def _normalize_ws(s: str) -> str:
    return _WHITESPACE_RE.sub(" ", s).strip()


def _extract_context(
    doc: DocText,
    offset: int,
    anchored_text: str,
    line_no: int,
    *,
    before: int = CONTEXT_CHARS_BEFORE,
    after: int = CONTEXT_CHARS_AFTER,
) -> SourceContext:
    """Build a compact char-window snippet around the anchor.

    Slices `before` chars before the offset and `after` chars after the
    end of the anchored text. Newlines/extra whitespace are collapsed so the
    snippet renders on a single line. If we couldn't resolve `anchored_text`
    to a slice of the doc, the anchor field is the original phrase verbatim.
    """
    text = doc.text
    n_text = len(text)
    if n_text == 0:
        return SourceContext(anchor=anchored_text, line_no=line_no)

    n_anchor = len(anchored_text)
    end_offset = offset + n_anchor

    # If the doc text doesn't match at offset, we still want a useful snippet
    # — center on whatever's at `offset`.
    actual_anchor = anchored_text
    if not (
        n_anchor > 0
        and 0 <= offset <= n_text - n_anchor
        and text[offset:end_offset] == anchored_text
    ):
        # Fall back to whatever's at the offset (anchored_text may be empty
        # or stale). Use a short clip so we still bound the snippet.
        if n_anchor == 0:
            anchor_clip_len = min(40, max(0, n_text - offset))
            actual_anchor = text[offset : offset + anchor_clip_len]
            end_offset = offset + anchor_clip_len
        # If anchored_text was non-empty but didn't match, keep it as the
        # nominal anchor — the inline renderer will show it in brackets.

    before_slice = text[max(0, offset - before) : offset]
    after_slice = text[end_offset : min(n_text, end_offset + after)]

    return SourceContext(
        before=_normalize_ws(before_slice),
        anchor=_normalize_ws(actual_anchor) if actual_anchor else anchored_text,
        after=_normalize_ws(after_slice),
        truncated_before=offset > before,
        truncated_after=end_offset < n_text - after,
        line_no=line_no,
    )


def _suggested_deletion(changes: list[dict], offset: int, past: Past | None) -> str:
    """The commented words, when it is only suggested that they be deleted.

    Overleaf empties such a comment just as it does when the text really goes,
    but it has not moved: the pending deletion sits at the same offset, holding
    the words. Without the history, everything it would delete stands for them.
    """
    for change in changes:
        op = change.get("op") or {}
        deleted = op.get("d")
        if deleted and op.get("p") == offset:
            if past is None:
                return deleted
            for quote in (past.original, past.last):
                if quote and quote.text and quote.text in deleted:
                    return quote.text
    return ""


def _deletion_context(doc: DocText, offset: int, deleted: str, line_no: int) -> SourceContext:
    """Context for a tracked deletion.

    The deleted text is no longer in the document, so it can't be located by
    offset — it *is* the anchor, sitting between the surrounding live text.
    """
    text = doc.text
    offset = max(0, min(offset, len(text)))
    return SourceContext(
        before=_normalize_ws(text[max(0, offset - CONTEXT_CHARS_BEFORE) : offset]),
        anchor=_normalize_ws(deleted),
        after=_normalize_ws(text[offset : offset + CONTEXT_CHARS_AFTER]),
        truncated_before=offset > CONTEXT_CHARS_BEFORE,
        truncated_after=offset + CONTEXT_CHARS_AFTER < len(text),
        line_no=line_no,
    )


def _thread_matches_reviewer(thread: Thread | None, reviewer_filter: list[str]) -> bool:
    """True if the thread has at least one message from any reviewer in the
    filter list. `reviewer_filter` is a list of case-insensitive substrings
    matched against the message author's name OR email."""
    if not reviewer_filter or thread is None:
        return True
    needles = [r.lower().strip() for r in reviewer_filter if r and r.strip()]
    if not needles:
        return True
    for msg in thread.messages:
        hay = " ".join(
            x for x in (msg.user_name, msg.user_email, msg.user_id) if x
        ).lower()
        if any(n in hay for n in needles):
            return True
    return False


def _change_matches_reviewer(change: TrackedChange, reviewer_filter: list[str]) -> bool:
    if not reviewer_filter:
        return True
    needles = [r.lower().strip() for r in reviewer_filter if r and r.strip()]
    if not needles:
        return True
    hay = " ".join(
        x for x in (change.user_name, change.user_email, change.user_id) if x
    ).lower()
    return any(n in hay for n in needles)


_WINDOWS_DEVICE = re.compile(r"con|prn|aux|nul|com[1-9]|lpt[1-9]|clock\$")


def _slug_reviewer(name: str) -> str:
    """Filesystem-safe slug for a reviewer name."""
    out = []
    for ch in name.lower():
        if ch.isalnum():
            out.append(ch)
        elif ch in (" ", "-", "_", ".", "@"):
            out.append("-")
    s = "".join(out).strip("-")
    while "--" in s:
        s = s.replace("--", "-")
    s = s[:60] or "reviewer"
    # Windows will not create con.md or nul.md, whatever the extension, and
    # the failed write ended the whole export. Con is a real first name.
    return f"{s}-reviewer" if _WINDOWS_DEVICE.fullmatch(s) else s


def _apply_document_order(client, project_id, doc_texts, doc_id_to_path,
                          root_doc_id, anchored, changes, progress,
                          extra_texts=None) -> str | None:
    """Number floats and name sections across the whole document, not per file.

    Only the files carrying comments were downloaded, and that is not enough:
    a file with no comments in it still holds figures that decide what number
    the next one gets. The rest of the chain is fetched here.

    The pieces are then spliced into the single document LaTeX reads, and the
    headings and float counters are worked out over that. Doing it file by
    file is not equivalent, because `\\input` happens at a point: a file pulled
    in halfway through the root inherits only the headings above that point.

    If any part of the chain cannot be read, no number is claimed at all. A
    missing number sends nobody anywhere. A wrong one sends them to the wrong
    figure.

    `extra_texts` is text already read, by path, for files with no comments
    in them, so they are not downloaded twice.

    Returns the path of the root document, when it is known.
    """
    by_path = {d.pathname: d for d in doc_texts.values()}
    path_to_doc_id = {v: k for k, v in doc_id_to_path.items()}
    texts = {p: d.text for p, d in by_path.items()}
    extra = dict(extra_texts or {})

    def read(path: str) -> str | None:
        if path in extra:
            return extra[path]
        doc_id = path_to_doc_id.get(path)
        if not doc_id:
            return None
        try:
            return client.download_doc_text(project_id, doc_id)
        except Exception as e:
            logger.warning("Could not read %s for numbering: %s", path, e)
            return None

    root_path = doc_id_to_path.get(root_doc_id or "")
    if not root_path:
        # overleaf.com no longer says which file is the root, and pyoverleaf's
        # tree never did. Without this, every multi-file paper returned here
        # and kept its figures counted per file. The paper is the one file
        # that is a whole document on its own, which takes reading every .tex
        # file, the ones with no comments included. They are small.
        unread = sorted(p for p in {*path_to_doc_id, *extra}
                        if p.lower().endswith(".tex") and p not in texts)
        if unread:
            progress(f"Reading {len(unread)} more file(s) to find which one is the paper…")
            for path in unread:
                text = read(path)
                if text is not None:
                    texts[path] = text
        root_path = pick_root_path(texts)
        if not root_path:
            return None

    if root_path not in texts:
        text = read(root_path)
        if text is None:
            logger.warning("Could not read the root document %s", root_path)
            return root_path
        texts[root_path] = text

    # Includes nest, so widen the set until nothing new is named.
    for _ in range(8):
        wanted = [p for p in reachable(root_path, texts, {*path_to_doc_id, *extra})
                  if p not in texts]
        if not wanted:
            break
        got = False
        for path in wanted:
            text = read(path)
            if text is not None:
                texts[path] = text
                got = True
        if not got:
            break

    joined, marks, missing = flatten(root_path, texts)
    if not joined:
        return root_path

    if missing:
        progress(f"Could not read {len(missing)} included file(s), so figure and "
                 f"table numbers are left off rather than guessed.")
        logger.info("Unresolved includes: %s", ", ".join(sorted(set(missing))[:10]))
        for doc in doc_texts.values():
            for f in doc.floats:
                f.number = None
        return root_path

    files_read = len({p for p, _, _ in marks})
    if files_read < 2:
        return root_path                # one file: per-file numbering is right

    starts = build_line_starts(joined)
    floats = find_floats(joined, starts)
    headings = find_headings(joined, starts)

    def relocate(doc_id: str, offset: int) -> int | None:
        doc = doc_texts.get(doc_id)
        return None if doc is None else locate(marks, doc.pathname, offset)

    for c in anchored:
        at = relocate(c.doc_id, c.offset)
        if at is None:
            continue
        c.float_ref = enclosing_float(floats, at)
        c.nearest_heading = nearest_heading(headings, bisect_right(starts, at))
    for ch in changes:
        at = relocate(ch.doc_id, ch.offset)
        if at is not None:
            ch.nearest_heading = nearest_heading(headings, bisect_right(starts, at))

    progress(f"Read {files_read} file(s) in document order, so sections and "
             f"figure numbers follow the whole paper.")
    return root_path


def _commit(stage: Path, out_dir: Path) -> int:
    """Move a finished export into the folder the user chose.

    Renames rather than copies, which is why the staging folder lives inside
    the destination: both are on the same filesystem, so moving a 40 MB
    annotated PDF costs nothing.
    """
    moved = 0
    for item in sorted(stage.iterdir()):
        target = out_dir / item.name
        if item.is_dir():
            # os.replace refuses a directory that is not empty, so the old one
            # goes first. A previous annotated/ holding files this run did not
            # produce would otherwise survive and look current.
            shutil.rmtree(target, ignore_errors=True)
        os.replace(item, target)
        moved += 1
    return moved


def _iter_doc_ranges(ranges_payload: Any):
    if isinstance(ranges_payload, list):
        docs = ranges_payload
    elif isinstance(ranges_payload, dict):
        docs = ranges_payload.get("docs") or ranges_payload.get("ranges") or []
    else:
        docs = []
    for entry in docs:
        if not isinstance(entry, dict):
            continue
        doc_id = entry.get("id") or entry.get("_id") or entry.get("doc_id")
        if not doc_id:
            continue
        ranges = entry.get("ranges") or {}
        yield (
            str(doc_id),
            ranges.get("comments") or [],
            ranges.get("changes") or [],
        )


def run_export(
    project_url: str,
    out_dir: Path,
    *,
    project_title: str | None = None,
    base_url: str | None = None,
    browser: str = "auto",
    cookie_value: str | None = None,
    cookie_name: str | None = None,
    verbose: bool = False,
    include_raw: bool = False,
    include_open: bool = True,
    include_resolved: bool = True,
    include_changes: bool = True,
    reviewer_filter: list[str] | None = None,
    render_mode: str = "compact",
    write_jsonl: bool = True,
    write_xlsx_sheet: bool = False,
    write_viewer: bool = False,
    per_reviewer_reports: bool = False,
    response_letter: bool = False,
    annotated_tex: bool = False,
    annotated_pdf: bool = False,
    include_source: bool = False,
    annotate_style: str = "highlight",
    stable: bool = False,
    since: str | Path | None = None,
    write_since: bool = True,
    progress: ProgressCallback | None = None,
    should_cancel: CancelCheck | None = None,
) -> ExportResult:
    """Programmatic entry point used by both the CLI and the GUI."""
    progress = progress or _noop_progress
    out_dir = Path(out_dir).expanduser()
    # Checked before anything is fetched. Choosing a folder you cannot write to
    # is an ordinary mistake, and it used to surface as a raw PermissionError
    # with an Errno in it, which the window reports as an unexpected bug.
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        probe = out_dir / ".oce-write-test"
        probe.write_text("", encoding="utf-8")
        probe.unlink()
    except OSError as e:
        raise UserFacingError(
            f"Nothing can be written to that folder.\n\n{out_dir}\n\n"
            "Pick somewhere else, for example a new folder on your Desktop. "
            f"The system said: {e.strerror or e}"
        ) from e
    # Read the previous export now, because comments.json is about to be
    # overwritten by this one. With no --since given, the previous export in
    # this same folder is the thing anyone actually means.
    previous: dict | None = None
    previous_from = ""
    if write_since:
        wanted = Path(since).expanduser() if since else out_dir
        previous = load_previous(wanted)
        if since and previous is None:
            raise UserFacingError(
                f"No previous export to compare against here.\n\n{wanted}\n\n"
                "Point --since at an export folder, or at the comments.json "
                "inside one."
            )
        if previous is not None:
            p = Path(wanted)
            previous_from = str(p if p.is_file() else p / "comments.json")

    # Everything is written into a folder of its own and moved into place at
    # the very end. Before this, output went straight to the destination one
    # file at a time, so stopping an export or losing the disk part-way left a
    # folder holding some files from this run and some from the last one.
    #
    # Inside out_dir rather than the system temp folder, so the move at the
    # end is a rename on the same filesystem and not a copy of a PDF.
    #
    # ponytail: files are renamed one by one, so the whole bundle is not
    # swapped in a single atomic step. It shrinks the window from the length
    # of an export, which can include a compile taking a minute, to the few
    # milliseconds it takes to rename them. A single step would mean writing
    # into a sibling directory and swapping two directories, which changes
    # where the log lives and what happens to files the user put there.
    stage = out_dir / f".oce-writing-{os.getpid()}"
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True, exist_ok=True)

    # Removed however this ends. A cancelled or failed export leaves the
    # folder the user chose exactly as it was, rather than a hidden folder
    # holding a half-written PDF.
    try:

        log_path = out_dir / "comments.log"

        # Drop the handler from any previous export in this process before adding
        # this one. The window can run several exports, and without this each run
        # left its handler attached: the file from the first run went on receiving
        # lines from every later run, and the open handles accumulated.
        for old in [h for h in logger.handlers if getattr(h, "_oce_export_log", False)]:
            logger.removeHandler(old)
            old.close()
        handler_file = logging.FileHandler(log_path, mode="w", encoding="utf-8")
        handler_file._oce_export_log = True  # type: ignore[attr-defined]
        handler_file.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
        )
        handler_file.setLevel(logging.DEBUG if verbose else logging.INFO)
        logger.addHandler(handler_file)
        logger.setLevel(logging.DEBUG if verbose else logging.INFO)

        project_id = parse_project_id(project_url)
        progress(f"Project id: {project_id}")
        logger.info("Project id: %s", project_id)

        # The server the link names, unless the caller named another.
        base_url = base_url or base_url_for(project_url)
        if base_url != OVERLEAF_BASE:
            progress(f"Server: {base_url}")
        client = OverleafClient(base_url=base_url, cookie_name=cookie_name)
        client.should_cancel = should_cancel
        if cookie_value:
            progress("Authenticating with the pasted session cookie…")
        else:
            progress(f"Authenticating via {browser} browser cookie…")
        client.connect(browser=browser, cookie_value=cookie_value)
        used = getattr(client, "browser_used", None)
        if browser == "auto" and used:
            progress(f"Signed in with the Overleaf session from {used}.")

        _stop_if_asked(should_cancel)
        progress("Fetching threads…")
        threads_raw = client.get_threads(project_id)
        progress(f"Got {len(threads_raw)} thread(s).")
        logger.info("Got %d threads.", len(threads_raw))

        resolved_ids = set(client.get_resolved_thread_ids(project_id))
        for tid in resolved_ids:
            if tid in threads_raw and isinstance(threads_raw[tid], dict):
                threads_raw[tid]["resolved"] = True

        user_map = _build_user_map(threads_raw)
        threads = _parse_threads(threads_raw)

        _stop_if_asked(should_cancel)
        progress("Fetching project file tree…")
        metadata = client.get_project_metadata(project_id)
        doc_id_to_path: dict[str, str] = {}
        if metadata.get("files"):
            for entry in client.flatten_files(metadata["files"], debug_logger=logger.info):
                doc_id_to_path[entry["doc_id"]] = entry["pathname"]
        if not doc_id_to_path:
            progress("The project page lists no files, so each file's own "
                     "download will name it.")
        project_display_name = metadata.get("name") or project_title or project_id
        progress(f"Mapped {len(doc_id_to_path)} doc(s) to paths. Project: {project_display_name}")

        _stop_if_asked(should_cancel)
        progress("Fetching project ranges (anchors + tracked changes)…")
        ranges_payload = client.get_project_ranges(project_id)
        if ranges_payload is not None:
            logger.info(
                "ranges payload type=%s len=%s",
                type(ranges_payload).__name__,
                (len(ranges_payload) if hasattr(ranges_payload, "__len__") else "?"),
            )

        anchored: list[AnchoredComment] = []
        changes: list[TrackedChange] = []
        referenced_thread_ids: set[str] = set()
        doc_texts: dict[str, DocText] = {}
        # Text read only to put the paper in order, by path: the files with no
        # comments in them, which document order needs as much as the rest.
        extra_texts: dict[str, str] = {}

        if ranges_payload:
            # One entry per document in the project, whether or not anything
            # in it is commented on, which is what makes reading the rest of a
            # paper possible without a file tree.
            docs_with_anchors = list(_iter_doc_ranges(ranges_payload))
            commented = [(d, c, ch) for d, c, ch in docs_with_anchors if c or ch]
            progress(f"Downloading text for {len(commented)} doc(s) with anchors…")

            texts: dict[str, str] = {}
            names: dict[str, str | None] = {}
            for doc_id, _comments, _changes in commented:
                _stop_if_asked(should_cancel)
                try:
                    texts[doc_id], names[doc_id] = client.download_doc(project_id, doc_id)
                except Exception as e:
                    label = doc_id_to_path.get(doc_id) or doc_id
                    logger.warning("Could not download doc %s (%s): %s", doc_id, label, e)
                    progress(f"  skipped {label}: {e}")

            # Names for whatever the file tree did not cover. Each download
            # named its own file, and the project's path list supplies folders.
            if any(doc_id not in doc_id_to_path for doc_id in texts):
                doc_paths = client.get_doc_paths(project_id)
                read_for_order: dict[str, str] = {}
                # A paper in several files is only put in order if every part
                # is read, the parts with no comments included, and nothing else
                # says which one is the paper. They are small text files.
                if (not metadata.get("rootDocId")
                        and sum(p.lower().endswith(".tex") for p in doc_paths) > 1):
                    rest = [d for d, _, _ in docs_with_anchors if d not in texts]
                    if rest:
                        progress(f"Reading {len(rest)} more file(s) to put the paper in order…")
                    for doc_id in rest:
                        _stop_if_asked(should_cancel)
                        try:
                            read_for_order[doc_id], names[doc_id] = client.download_doc(project_id, doc_id)
                        except Exception as e:
                            logger.warning("Could not read %s for numbering: %s", doc_id, e)
                placed = place_docs({d: n for d, n in names.items() if d not in doc_id_to_path},
                                    doc_paths)
                doc_id_to_path.update(placed)
                for doc_id, text in read_for_order.items():
                    if doc_id in doc_id_to_path:
                        extra_texts[doc_id_to_path[doc_id]] = text
                logger.info("Named %d file(s) from their downloads.", len(placed))

            lost_ids = [
                str((c.get("op") or {}).get("t") or c.get("t") or "")
                for _, comments_list, _ in commented for c in comments_list
                if not (c.get("op") or {}).get("c")
            ]
            recovered: dict[str, Past] = {}
            if lost_ids:
                _stop_if_asked(should_cancel)
                progress(f"{len(lost_ids)} comment(s) are on text that has since been "
                         "deleted. Looking them up in the project's history…")
                try:
                    recovered = recover_anchors(
                        client.get_history(project_id), lost_ids,
                        lambda blob_hash: client.get_blob(project_id, blob_hash))
                except Exception as e:
                    # Not in a shape this knows. The comments are still
                    # exported, marked as having lost their place.
                    logger.warning("Could not use the project's history: %s", e)

            for doc_id, comments_list, changes_list in commented:
                if doc_id not in texts:
                    continue
                pathname = doc_id_to_path.get(doc_id) or f"<unknown-{doc_id}>"
                doc = _build_doc_text(doc_id, pathname, texts[doc_id])
                doc_texts[doc_id] = doc

                for c in comments_list:
                    op = c.get("op") or {}
                    thread_id = op.get("t") or c.get("t")
                    if not thread_id:
                        continue
                    offset = int(op.get("p", 0))
                    anchored_text = op.get("c") or ""
                    past = None if anchored_text else recovered.get(str(thread_id))
                    suggested = "" if anchored_text else _suggested_deletion(changes_list, offset, past)
                    text_deleted = not anchored_text and not suggested
                    there = locate_lost(doc.text, past) if text_deleted else None
                    if there:
                        offset, anchored_text = there
                    resolved_offset, line, col, stale = resolve_anchor(doc, offset, anchored_text)
                    heading = nearest_heading(doc.headings, line)
                    context = _extract_context(doc, resolved_offset, anchored_text, line)
                    if suggested:
                        # Still in the paper until someone accepts the change,
                        # and exactly where it always was.
                        stale, anchored_text = False, suggested
                        context = _deletion_context(doc, resolved_offset, suggested, line)
                    elif past and not (there and mostly_there(there[1], past.original.text)):
                        # Its words and what was around them, as they were. What
                        # is there now is something else, or a scrap of them.
                        was = past.original
                        anchored_text = was.text
                        context = SourceContext(
                            before=_normalize_ws(was.before),
                            anchor=_normalize_ws(was.text),
                            after=_normalize_ws(was.after),
                            truncated_before=len(was.before) == HISTORY_CONTEXT,
                            truncated_after=len(was.after) == HISTORY_CONTEXT,
                            line_no=line,
                        )
                    anchored.append(
                        AnchoredComment(
                            thread_id=str(thread_id),
                            short_id="",  # assigned below in stable sort order
                            doc_id=doc_id,
                            pathname=pathname,
                            offset=resolved_offset,
                            anchored_text=anchored_text,
                            line_no=line,
                            col=col,
                            nearest_heading=heading,
                            stale=stale,
                            text_deleted=text_deleted,
                            context=context,
                            float_ref=enclosing_float(doc.floats, resolved_offset),
                        )
                    )
                    referenced_thread_ids.add(str(thread_id))

                for ch in changes_list:
                    op = ch.get("op") or {}
                    meta = ch.get("metadata") or {}
                    if "i" in op:
                        kind, content = "insertion", op.get("i") or ""
                    elif "d" in op:
                        kind, content = "deletion", op.get("d") or ""
                    else:
                        continue
                    offset = int(op.get("p", 0))
                    ro, line, col, _ = resolve_anchor(
                        doc, offset, content if kind == "insertion" else ""
                    )
                    heading = nearest_heading(doc.headings, line)
                    uid = str(meta.get("user_id") or "") or None
                    user = user_map.get(uid or "", {}) if uid else {}
                    if kind == "insertion":
                        context = _extract_context(doc, ro, content, line)
                    else:
                        context = _deletion_context(doc, ro, content, line)
                    changes.append(
                        TrackedChange(
                            id=str(ch.get("id") or ch.get("_id") or ""),
                            short_id="",  # assigned below
                            doc_id=doc_id,
                            pathname=pathname,
                            kind=kind,
                            content=content,
                            offset=offset,
                            line_no=line,
                            col=col,
                            nearest_heading=heading,
                            user_id=uid,
                            user_name=user.get("name"),
                            user_email=user.get("email"),
                            timestamp_ms=_to_ms(meta.get("ts")),
                            context=context,
                        )
                    )
        else:
            progress(
                "Ranges payload unavailable — Markdown will list threads without "
                "file/line anchors."
            )

        # ---- Put the files in the order LaTeX reads them ----
        #
        # Two things depend on that order and on nothing in any single file:
        # which section a comment sits under, when the heading is in the root
        # and the prose is in an included file, and what number a figure
        # carries, since LaTeX counts straight through the whole document.
        # Counted per file the numbers restart, so a comment on Figure 2 was
        # reported as Figure 1.
        root_path = _apply_document_order(
            client, project_id, doc_texts, doc_id_to_path,
            metadata.get("rootDocId"), anchored, changes, progress,
            extra_texts=extra_texts)

        orphan_threads = [
            thread for tid, thread in threads.items() if tid not in referenced_thread_ids
        ]

        # Stable IDs assigned BEFORE filtering so they're consistent across runs.
        anchored.sort(key=lambda c: (c.pathname, c.line_no, c.col, c.offset))
        for i, c in enumerate(anchored, 1):
            c.short_id = f"C{i:03d}"
        changes.sort(key=lambda ch: (ch.pathname, ch.line_no, ch.col, ch.offset))
        for i, ch in enumerate(changes, 1):
            ch.short_id = f"T{i:03d}"

        # ---- Apply filters ----
        reviewer_filter = reviewer_filter or []
        pre_filter_anchored = list(anchored)
        pre_filter_changes = list(changes)

        def keep_comment(c: AnchoredComment) -> bool:
            t = threads.get(c.thread_id)
            if t is not None:
                if t.resolved and not include_resolved:
                    return False
                if not t.resolved and not include_open:
                    return False
            if reviewer_filter and not _thread_matches_reviewer(t, reviewer_filter):
                return False
            return True

        anchored = [c for c in anchored if keep_comment(c)]
        if not include_changes:
            changes = []
        else:
            changes = [ch for ch in changes if _change_matches_reviewer(ch, reviewer_filter)]

        # Orphan threads: also filter by open/resolved + reviewer
        def keep_orphan(t: Thread) -> bool:
            if t.resolved and not include_resolved:
                return False
            if not t.resolved and not include_open:
                return False
            if reviewer_filter and not _thread_matches_reviewer(t, reviewer_filter):
                return False
            return True

        orphan_threads = [t for t in orphan_threads if keep_orphan(t)]

        filtered_msg_bits = []
        if not include_open:
            filtered_msg_bits.append("open hidden")
        if not include_resolved:
            filtered_msg_bits.append("resolved hidden")
        if not include_changes:
            filtered_msg_bits.append("tracked changes hidden")
        if reviewer_filter:
            filtered_msg_bits.append(f"reviewer filter: {', '.join(reviewer_filter)}")
        if filtered_msg_bits:
            progress(
                f"Filter applied ({'; '.join(filtered_msg_bits)}): "
                f"{len(pre_filter_anchored)}→{len(anchored)} comments, "
                f"{len(pre_filter_changes)}→{len(changes)} tracked changes"
            )

        title = project_title or metadata.get("name") or project_id
        # Everything downstream of here sees only the threads that survived the
        # filters. It used to get the whole dictionary, so --reviewer and
        # --no-resolved dropped comments from the Markdown while comments.json
        # still carried the excluded discussions in full, and the summary counted
        # reviewers nobody had asked to see. The browser extension has always
        # narrowed the set here; this brings Python into line with it.
        visible_thread_ids = {c.thread_id for c in anchored} | {t.id for t in orphan_threads}
        visible_threads = {tid: t for tid, t in threads.items() if tid in visible_thread_ids}
        thread_count_after = len(visible_thread_ids)
        # Over threads, not over anchors. Counting anchors made a thread with no
        # anchor invisible, so a project whose ranges could not be read reported
        # thread_count 1 with open_count 0, and it would have counted a thread
        # twice if one ever carried two anchors. The Markdown has always counted
        # threads, so the two outputs of one export disagreed.
        open_count = sum(1 for t in visible_threads.values() if not t.resolved)
        resolved_count = sum(1 for t in visible_threads.values() if t.resolved)
        stale_count = sum(1 for c in anchored if c.stale)

        mode_lit = "detailed" if (render_mode or "").lower() == "detailed" else "compact"
        markdown = render_markdown(
            project_title=title,
            project_id=project_id,
            threads=visible_threads,
            anchored=anchored,
            orphan_threads=orphan_threads,
            changes=changes,
            mode=mode_lit,
            stable=stable,
        )

        # A dated filename makes every run a new file, so git shows additions
        # instead of a diff. In stable mode there is one file that gets updated.
        # The last chance to stop before anything is written. After this the files
        # start appearing, and a half-written export folder is worse than none.
        _stop_if_asked(should_cancel)
        md_path = stage / ("comments.md" if stable else f"comments-{date.today().isoformat()}.md")
        md_path.write_text(markdown, encoding="utf-8")
        progress(f"Wrote {md_path.name}")

        json_payload = _build_structured_json(
            project_id=project_id,
            project_title=title,
            threads=visible_threads,
            anchored=anchored,
            changes=changes,
            orphan_threads=orphan_threads,
            doc_id_to_path=doc_id_to_path,
            open_count=open_count,
            resolved_count=resolved_count,
            stale_count=stale_count,
            threads_raw=threads_raw,
            ranges_payload=ranges_payload,
            include_raw=include_raw,
            user_map=user_map,
            stable=stable,
        )
        json_payload["filters_applied"] = {
            "include_open": include_open,
            "include_resolved": include_resolved,
            "include_changes": include_changes,
            "reviewer_filter": reviewer_filter,
            "render_mode": mode_lit,
        }
        since_path: Path | None = None
        since_summary: str | None = None
        if previous is not None:
            changed = compare(previous, json_payload)
            since_summary = changed.summary()
            progress(since_summary)
            if changed.comparable:
                json_payload["since"] = {"compared_with": previous_from,
                                         **short_ids(changed)}
            since_path = stage / SINCE_FILENAME
            since_path.write_text(
                render_since(changed, project_title=title,
                             previous_path=(
                                 "the previous export in this folder"
                                 if Path(previous_from).parent == out_dir
                                 else previous_from),
                             stable=stable),
                encoding="utf-8")
            progress(f"Wrote {since_path.name}")

        json_path = stage / "comments.json"
        json_path.write_text(json.dumps(json_payload, indent=2, default=str), encoding="utf-8")
        progress(f"Wrote {json_path.name}")

        # JSONL companion (one comment per line, self-contained)
        if write_jsonl:
            # Derived from the payload that was just built, rather than assembled
            # a second time from the objects. The two used to be written by
            # separate code and had drifted into different record shapes: this one
            # carried no schema_version, no type, no project and no orphan
            # threads, all of which the browser extension emitted. Deriving it
            # means they cannot disagree again.
            jsonl_path = stage / "comments.jsonl"
            head = {"schema_version": json_payload["schema_version"],
                    "project": json_payload["project"]}
            with jsonl_path.open("w", encoding="utf-8") as f:
                for c in json_payload["comments"]:
                    rec = {**head, "type": "comment", **c,
                           "thread": json_payload["threads"].get(c["thread_id"])}
                    f.write(json.dumps(rec, default=str))
                    f.write("\n")
                for tid in json_payload.get("orphan_thread_ids") or []:
                    rec = {**head, "type": "orphan_thread",
                           "thread": json_payload["threads"].get(tid)}
                    f.write(json.dumps(rec, default=str))
                    f.write("\n")
            progress(f"Wrote {jsonl_path.name} ({len(anchored)} record(s))")

        xlsx_path: Path | None = None
        if write_xlsx_sheet:
            xlsx_path = stage / "comments.xlsx"
            try:
                write_xlsx(json_payload, xlsx_path)
                progress(f"Wrote {xlsx_path.name}")
            except RuntimeError as err:
                # openpyxl is optional, so a missing one is a message rather
                # than a failed export. Everything else is already written.
                xlsx_path = None
                progress(str(err))

        viewer_path: Path | None = None
        if write_viewer:
            viewer_path = stage / "comments.html"
            viewer_path.write_text(render_viewer(json_payload), encoding="utf-8")
            progress(f"Wrote {viewer_path.name} — one file, opens anywhere, "
                     f"nothing to install")

        # Per-reviewer sub-reports
        if per_reviewer_reports:
            by_reviewer_dir = stage / "by-reviewer"
            by_reviewer_dir.mkdir(exist_ok=True)
            reviewers: dict[str, str] = {}  # display name -> slug
            for t in visible_threads.values():
                for m in t.messages:
                    name = m.user_name or m.user_email or m.user_id
                    if not name:
                        continue
                    reviewers.setdefault(name, _slug_reviewer(name))
            for change in changes:
                name = change.user_name or change.user_email or change.user_id
                if name:
                    reviewers.setdefault(name, _slug_reviewer(name))
            # "A B", "A-B", "A_B" and "A.B" all slug to "a-b", so two reviewers
            # produced one file and the second silently replaced the first. Names
            # that collide get a short suffix rather than losing a report.
            taken: dict[str, int] = {}
            for name, slug in list(reviewers.items()):
                taken[slug] = taken.get(slug, 0) + 1
                if taken[slug] > 1:
                    reviewers[name] = f"{slug}-{taken[slug]}"

            written = 0
            for reviewer_name, slug in reviewers.items():
                sub_anchored = [
                    c for c in anchored
                    if _thread_matches_reviewer(visible_threads.get(c.thread_id), [reviewer_name])
                ]
                sub_changes = [
                    ch for ch in changes
                    if _change_matches_reviewer(ch, [reviewer_name])
                ]
                sub_orphans = [
                    t for t in orphan_threads
                    if _thread_matches_reviewer(t, [reviewer_name])
                ]
                if not sub_anchored and not sub_changes and not sub_orphans:
                    continue
                # Only this reviewer's threads. Handing over all of them made
                # every one of these files report whole-project totals in its
                # front matter, so a report headed with one person's name said
                # there were 83 threads and four reviewers.
                sub_threads = {
                    tid: t for tid, t in visible_threads.items()
                    if _thread_matches_reviewer(t, [reviewer_name])
                }
                sub_md = render_markdown(
                    project_title=f"{title} — {reviewer_name}",
                    project_id=project_id,
                    threads=sub_threads,
                    anchored=sub_anchored,
                    orphan_threads=sub_orphans,
                    changes=sub_changes,
                    mode=mode_lit,
                    stable=stable,
                )
                (by_reviewer_dir / f"{slug}.md").write_text(sub_md, encoding="utf-8")
                written += 1
            progress(f"Wrote {written} per-reviewer report(s) into by-reviewer/")

        letter_path: Path | None = None
        if response_letter:
            letter_path = stage / "response-letter.md"
            letter_path.write_text(
                render_response_letter(title, project_id, visible_threads, anchored, stable=stable),
                encoding="utf-8",
            )
            progress(f"Wrote {letter_path.name}")

        annotated_dir: Path | None = None
        if annotated_tex:
            annotated_dir = stage / "annotated"
            by_doc: dict[str, list[AnchoredComment]] = {}
            for c in anchored:
                by_doc.setdefault(c.doc_id, []).append(c)
            written = 0
            for doc_id, doc_comments in sorted(by_doc.items()):
                _stop_if_asked(should_cancel)
                doc = doc_texts.get(doc_id)
                if doc is None:
                    continue
                annotated, n = annotate_document(
                    doc.text, doc_comments, visible_threads,
                    style=annotate_style if annotate_style in ANNOTATE_STYLES else "highlight",
                )
                # Mirror the project layout so \input paths still resolve.
                rel = safe_relative(doc.pathname, doc_id)
                target = annotated_dir / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(annotated, encoding="utf-8")
                written += 1
                progress(f"  annotated {rel} with {n} comment(s)")
            progress(
                f"Wrote {written} annotated source file(s) into annotated/ "
                f"— compile one to get a PDF carrying the comments"
            )

        annotated_pdf_path: Path | None = None
        if annotated_pdf:
            _stop_if_asked(should_cancel)
            progress("Fetching the PDF Overleaf built…")
            try:
                pdf = client.download_compiled_pdf(
                    project_id, metadata.get("rootDocId"), root_path)
            except UserFacingError:
                raise
            except Exception as e:
                logger.warning("Could not get the compiled PDF: %s", e)
                pdf = None
            if pdf is None:
                progress(
                    "Overleaf had no PDF to give. Open the project and press "
                    "Recompile once, then run this again."
                )
            else:
                # The comments belong to whichever document holds most of them;
                # the PDF is one file however many sources it was built from.
                from .pdfannotate import PdfAnnotationUnavailable, annotate_pdf

                sources = {doc_id: d.text for doc_id, d in doc_texts.items()}
                if not sources:
                    progress("No commented source to match against, skipping the PDF.")
                else:
                    try:
                        out_bytes, placed = annotate_pdf(pdf, sources, anchored, visible_threads)
                    except PdfAnnotationUnavailable as e:
                        raise UserFacingError(str(e)) from e
                    annotated_pdf_path = stage / "commented.pdf"
                    annotated_pdf_path.write_bytes(out_bytes)
                    marked = sum(1 for p in placed if p.highlighted)
                    progress(
                        f"Wrote {annotated_pdf_path.name} — {marked} of {len(placed)} "
                        f"comment(s) marked on the page, all {len(placed)} listed at the end"
                    )
                    if marked < len(placed):
                        logger.info(
                            "Not marked: %s",
                            ", ".join(f"{p.comment.short_id} ({p.reason})"
                                      for p in placed if not p.highlighted),
                        )

        source_dir: Path | None = None
        if include_source and doc_texts:
            # Written byte for byte as it was downloaded, because `offset` and
            # `line` in comments.json index into exactly this text. An assistant
            # asked to rewrite a paragraph can then read the paragraph, rather than
            # working from the short window around the anchor.
            source_dir = stage / "source"
            for doc_id, doc in sorted(doc_texts.items()):
                target = source_dir / safe_relative(doc.pathname, doc_id)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(doc.text, encoding="utf-8")
            progress(
                f"Wrote {len(doc_texts)} commented file(s) into source/ — the "
                f"offsets in comments.json point into these"
            )

        agents_path = stage / "agents.md"
        agents_path.write_text(
            _build_agents_md(title, project_id, json_path.name, md_path.name,
                             has_source=source_dir is not None,
                             since_name=since_path.name if since_path else None),
            encoding="utf-8")
        progress(f"Wrote {agents_path.name}")

        if stale_count:
            progress(f"{stale_count} comment(s) have an approximate line, because "
                     "their text was moved or deleted.")

        # Nothing above this line touched the folder the user chose. Everything
        # appears at once, or not at all.
        moved = _commit(stage, out_dir)
        progress(f"Put {moved} file(s) and folder(s) into {out_dir}")

        def final(path: Path | None) -> Path | None:
            return out_dir / path.relative_to(stage) if path is not None else None

        return ExportResult(
            project_id=project_id,
            project_title=title,
            markdown_path=final(md_path),
            json_path=final(json_path),
            log_path=log_path,
            thread_count=thread_count_after,
            open_count=open_count,
            resolved_count=resolved_count,
            tracked_change_count=len(changes),
            stale_anchor_count=stale_count,
            jsonl_path=(out_dir / "comments.jsonl") if write_jsonl else None,
            by_reviewer_dir=(out_dir / "by-reviewer") if per_reviewer_reports else None,
            agents_path=final(agents_path),
            response_letter_path=final(letter_path),
            annotated_dir=final(annotated_dir),
            annotated_pdf_path=final(annotated_pdf_path),
            source_dir=final(source_dir),
            xlsx_path=final(xlsx_path),
            viewer_path=final(viewer_path),
            since_path=final(since_path),
            since_summary=since_summary,
        )
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def _iso(ms: int | None) -> str | None:
    if not ms:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat()


def _serialize_context(ctx: SourceContext | None) -> dict[str, Any] | None:
    if ctx is None:
        return None
    return {
        "line": ctx.line_no,
        "before": ctx.before,
        "anchor": ctx.anchor,
        "after": ctx.after,
        "truncated_before": ctx.truncated_before,
        "truncated_after": ctx.truncated_after,
    }


def _thread_span(thread: Thread | None) -> tuple[str | None, str | None]:
    """First and last message times of a thread, as ISO strings."""
    if thread is None or not thread.messages:
        return None, None
    ordered = sorted(thread.messages, key=lambda m: m.timestamp_ms)
    return _iso(ordered[0].timestamp_ms), _iso(ordered[-1].timestamp_ms)


def _serialize_thread(
    thread: Thread, user_map: dict[str, dict[str, str]] | None = None
) -> dict[str, Any]:
    """Serialize a thread, tagging the first message as the comment itself and
    the rest as replies (Overleaf threads are flat, ordered by time)."""
    ordered = sorted(thread.messages, key=lambda x: x.timestamp_ms)
    resolver = user_map or {}
    resolved_by = resolver.get(thread.resolved_by_user_id or "", {})
    return {
        "id": thread.id,
        "resolved": thread.resolved,
        "resolved_at": _iso(thread.resolved_at_ms),
        "resolved_by": {
            "id": thread.resolved_by_user_id,
            "name": resolved_by.get("name"),
            "email": resolved_by.get("email"),
        }
        if thread.resolved_by_user_id
        else None,
        "reply_count": max(0, len(ordered) - 1),
        "messages": [
            {
                "id": m.id,
                "role": "comment" if i == 0 else "reply",
                "reply_index": None if i == 0 else i - 1,
                "user": {
                    "id": m.user_id,
                    "name": m.user_name,
                    "email": m.user_email,
                },
                "content": m.content,
                "timestamp": _iso(m.timestamp_ms),
                "edited_at": _iso(m.edited_at_ms),
            }
            for i, m in enumerate(ordered)
        ],
    }


def _build_structured_json(
    *,
    project_id: str,
    project_title: str,
    threads: dict[str, Thread],
    anchored: list[AnchoredComment],
    changes: list[TrackedChange],
    orphan_threads: list[Thread],
    doc_id_to_path: dict[str, str],
    open_count: int,
    resolved_count: int,
    stale_count: int,
    threads_raw: dict[str, Any],
    ranges_payload: Any,
    include_raw: bool = False,
    user_map: dict[str, dict[str, str]] | None = None,
    stable: bool = False,
) -> dict[str, Any]:
    """Produce a clean, AI-ingestion-friendly JSON document.

    Top-level shape:
      schema_version, project, pulled_at, summary, files (grouped),
      comments (flat with short_id), tracked_changes, orphan_threads,
      raw (the unprocessed payloads for advanced users).
    """
    by_file_comments: dict[str, list[AnchoredComment]] = {}
    for c in anchored:
        by_file_comments.setdefault(c.pathname, []).append(c)
    by_file_changes: dict[str, list[TrackedChange]] = {}
    for ch in changes:
        by_file_changes.setdefault(ch.pathname, []).append(ch)

    files: list[dict[str, Any]] = []
    for path in sorted(set(list(by_file_comments) + list(by_file_changes))):
        files.append(
            {
                "pathname": path,
                "doc_id": _doc_id_for_path(path, doc_id_to_path),
                "comment_count": len(by_file_comments.get(path, [])),
                "change_count": len(by_file_changes.get(path, [])),
                "comment_short_ids": [c.short_id for c in by_file_comments.get(path, [])],
                "change_short_ids": [ch.short_id for ch in by_file_changes.get(path, [])],
            }
        )

    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "tool_version": __version__,
        "project": {
            "id": project_id,
            "title": project_title,
        },
        **({} if stable else {"pulled_at": datetime.now(timezone.utc).isoformat()}),
        "summary": {
            "thread_count": len(threads),
            "open_count": open_count,
            "resolved_count": resolved_count,
            "tracked_change_count": len(changes),
            "stale_anchor_count": stale_count,
            "file_count": len(files),
            "reviewer_count": len(
                {
                    m.user_id
                    for t in threads.values()
                    for m in t.messages
                    if m.user_id
                }
            ),
        },
        # Threads are stored ONCE at the top level keyed by thread_id;
        # comments reference them via `thread_id`. This avoids duplicating
        # potentially long discussions inside every comment.
        "threads": {
            tid: _serialize_thread(threads[tid], user_map)
            for tid in sorted(threads)
        },
        "files": files,
        "comments": [
            {
                "short_id": c.short_id,
                "thread_id": c.thread_id,
                "doc_id": c.doc_id,
                "pathname": c.pathname,
                "line": c.line_no,
                "col": c.col,
                "offset": c.offset,
                "nearest_heading": c.nearest_heading,
        "enclosing_float": (
            {"kind": c.float_ref.kind, "number": c.float_ref.number,
             "label": c.float_ref.label, "caption": c.float_ref.caption}
            if c.float_ref else None
        ),
                "anchored_text": c.anchored_text,
                "stale": c.stale,
                "text_deleted": c.text_deleted,
                # When the point was first raised, and when the thread last
                # moved. The browser extension has emitted both under the same
                # schema version since it shipped.
                "created_at": _thread_span(threads.get(c.thread_id))[0],
                "last_activity_at": _thread_span(threads.get(c.thread_id))[1],
                "reply_count": max(
                    0, len(threads[c.thread_id].messages) - 1
                ) if c.thread_id in threads else 0,
                "context": _serialize_context(c.context),
            }
            for c in anchored
        ],
        "tracked_changes": [
            {
                "short_id": ch.short_id,
                "id": ch.id,
                "doc_id": ch.doc_id,
                "pathname": ch.pathname,
                "kind": ch.kind,
                "content": ch.content,
                "line": ch.line_no,
                "col": ch.col,
                "offset": ch.offset,
                "nearest_heading": ch.nearest_heading,
                "user": {
                    "id": ch.user_id,
                    "name": ch.user_name,
                    "email": ch.user_email,
                },
                "timestamp": _iso(ch.timestamp_ms),
                "context": _serialize_context(ch.context),
            }
            for ch in changes
        ],
        "orphan_thread_ids": sorted(t.id for t in orphan_threads),
    }
    if include_raw:
        payload["raw"] = {
            "threads": threads_raw,
            "ranges": ranges_payload,
            "doc_id_to_path": doc_id_to_path,
        }
    return payload


def _doc_id_for_path(path: str, doc_id_to_path: dict[str, str]) -> str | None:
    for did, p in doc_id_to_path.items():
        if p == path:
            return did
    return None


def _build_agents_md(project_title: str, project_id: str, json_name: str, md_name: str,
                     has_source: bool = False, since_name: str | None = None) -> str:
    """A short instruction file for AI agents who'll ingest this batch."""
    source_note = (
        "## The source itself\n\n"
        "The full text of every commented file is in `source/`, exactly as it\n"
        "is in the project. The `offset` and `line` on each comment index into\n"
        "those files, so you can read the whole paragraph a comment is about\n"
        "rather than the short window in `context`. Edit proposals should quote\n"
        "from there.\n\n"
    ) if has_source else ""
    since_note = (
        f"## What is new since last time\n\n"
        f"`{since_name}` lists only what changed since the previous export, and\n"
        f"`{json_name}` carries the same thing under `since` as lists of short\n"
        f"IDs: `new_comments`, `new_replies`, `edited`, `resolved`, `reopened`,\n"
        f"`new_tracked_changes`. When the user asks about new feedback, work\n"
        f"from those lists rather than the whole export. Note that `edited`\n"
        f"means the reviewer changed the wording of a comment you may already\n"
        f"have answered.\n\n"
    ) if since_name else ""
    no_source_note = (
        "" if has_source else
        "- The full `.tex` source of the paper. You only see a short window\n"
        "  around each anchor. If you need more, ask the user to re-run the\n"
        "  export with --include-source, which writes the commented files into\n"
        "  `source/`.\n"
    )
    return f"""# Agent brief — Overleaf comments for {project_title}

You are reading an Overleaf comment export produced by
`overleaf_comments_export`. Two files in this folder are relevant:

- `{md_name}` — human-readable Markdown, with YAML front-matter and
  comments grouped by file → section → line. Every comment has a stable
  short ID like `C001` (assigned in file → line order). The Markdown is the
  canonical user-facing view.
- `{json_name}` — the same data in structured form. Use this when you need
  to enumerate, filter, or programmatically address comments.

## JSON schema (key parts)

- `schema_version` (string)
- `project` — `{{ id, title }}`
- `summary` — counts (threads, open/resolved, tracked changes, stale, files,
  reviewers)
- `threads` — `{{ "<thread_id>": {{ id, resolved, resolved_at,
  resolved_by_user_id, messages: [...] }} }}` — stored once at top level,
  not duplicated inside each comment.
- `files` — list of `{{ pathname, doc_id, comment_count, change_count,
  comment_short_ids, change_short_ids }}`
- `comments` — list of `{{ short_id, thread_id, doc_id, pathname, line, col,
  offset, nearest_heading, enclosing_float, anchored_text, stale, text_deleted,
  created_at, last_activity_at, reply_count, context }}`. To get the
  discussion, look up `threads[thread_id]`.
- `tracked_changes` — list of `{{ short_id, id, doc_id, pathname, kind
  (insertion|deletion), content, line, col, offset, nearest_heading, user,
  timestamp, context }}`
- `orphan_thread_ids` — IDs of threads that don't anchor to live source.

`context` is a compact char-window snippet: `before`, `anchor`, `after`,
with `truncated_before`/`truncated_after` flags. `…` should be used in
rendered output where truncation is true.

## How to address comments

- Refer to comments by `short_id` (e.g., "C014"), not by `thread_id`.
- Each thread's FIRST message (`role: "comment"`) is the reviewer's actual
  ask. Later messages (`role: "reply"`, shown indented with `↳` in the
  Markdown) are follow-up discussion, often between co-authors. Answer the
  ask, taking the discussion into account; do not re-litigate sub-points the
  replies already settled.
- For each open comment, propose an edit to the .tex source. If the comment
  is a question, answer it; if it's a request, attempt the change.
- Stale comments (`stale: true`) may not point to the current location in the
  doc. Use `anchored_text` and `nearest_heading` to find the right spot.
- `text_deleted: true` means the text the comment was on was deleted or pasted
  over, so Overleaf no longer has it. With `stale: false` the place was found
  again from the project's history and can be trusted. With `stale: true` the
  line, section and offset are only where Overleaf left the comment, so ignore
  them and look for the passage that replaced it. Either way `anchored_text` and
  `context` hold the original wording, when the history had it, if that is not
  what the paper says now.
- Tracked changes (`T001`-prefixed) are not comment threads; they are
  insertions/deletions someone made with "Track Changes" enabled. Treat them
  as suggested edits to accept, reject, or modify.

{source_note}{since_note}## What you do NOT have

{no_source_note}- The ability to push edits back to Overleaf. Output any proposed edits as
  diffs or rewrites; the user will apply them.

Project ID for reference: `{project_id}`.
"""
