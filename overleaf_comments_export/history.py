"""Comments whose text was deleted, looked up in the project's history.

Overleaf only ever attaches a comment to some text. When that text goes,
because someone rewrote the sentence or pasted a new version over the whole
paper, it keeps the comment but not its text or its place, and drops it
wherever the deletion closed up. Often that is the last line, for every comment
at once.

The history still has both. The edit that added the comment says where it was,
and replaying the edits before it says what the words were. Mirrors
recoverAnchors and findAgain in the extension's export-core.js.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

CONTEXT = 60


@dataclass
class Quote:
    text: str
    before: str
    after: str


@dataclass
class Past:
    """original is what the reviewer selected. last is what is left of it in
    the history, or was just before it was deleted there. Look for that one
    first: the history often still has a comment on its words after the editor
    has lost them, 28 of the 76 lost on one real paper."""
    original: Quote
    last: Quote | None = None


@dataclass
class _File:
    raw: dict[str, Any]
    text: str | None = None
    # One character for each in text, "x" where a tracked deletion hides it.
    # Such text is still in the history, but not in the document anyone reads.
    hidden: str = ""
    queue: list[list[Any]] = field(default_factory=list)
    comments: dict[str, tuple[int, int]] = field(default_factory=dict)


def _quote(text: str, hidden: str, span: tuple[int, int]) -> Quote:
    def visible(start: int, end: int) -> str:
        start = max(0, start)
        return "".join(c for c, h in zip(text[start:end], hidden[start:end]) if h == " ")

    start, end = span
    return Quote(visible(start, end), visible(start - CONTEXT, start),
                 visible(end, end + CONTEXT))


def _marks(tracking: dict | None, length: int) -> str:
    return ("x" if (tracking or {}).get("type") == "delete" else " ") * length


def _apply_edit(file: _File, operation: list[Any], past: dict[str, Past]) -> None:
    old_text, old_hidden, was = file.text or "", file.hidden, dict(file.comments)
    text: list[str] = []
    hidden: list[str] = []
    read = 0  # in the text before this edit
    at = 0    # in the text after it
    for op in operation:
        rich = op if isinstance(op, dict) else {}
        inserted = op if isinstance(op, str) else rich.get("i")
        if isinstance(inserted, str):
            n = len(inserted)
            text.append(inserted)
            hidden.append(_marks(rich.get("tracking"), n))
            for cid, (start, end) in file.comments.items():
                joins = cid in (rich.get("commentIds") or ())
                if joins and not start <= at <= end:
                    start, end = at, at + n
                elif joins or start < at < end:
                    end += n
                elif at <= start:
                    start, end = start + n, end + n
                file.comments[cid] = (start, end)
            at += n
        elif isinstance(op, int) and op < 0:
            for cid, (start, end) in file.comments.items():
                file.comments[cid] = (start if start <= at else max(at, start + op),
                                      end if end <= at else max(at, end + op))
            read -= op
        else:
            n = op if isinstance(op, int) else rich["r"]
            text.append(old_text[read:read + n])
            hidden.append(_marks(rich["tracking"], n) if rich.get("tracking")
                          else old_hidden[read:read + n])
            read += n
            at += n
    # Every edit accounts for the whole file. If this one does not, the copy
    # here is not the file it was made to, and nothing read from it is true.
    if read != len(old_text):
        raise ValueError("history does not match")
    file.text, file.hidden = "".join(text), "".join(hidden)
    for cid, (start, end) in was.items():
        now = file.comments[cid]
        if " " in old_hidden[start:end] and " " not in file.hidden[now[0]:now[1]]:
            past[cid].last = _quote(old_text, old_hidden, (start, end))


def recover_anchors(
    changes: Iterable[dict[str, Any]],
    lost_ids: Iterable[str],
    read_blob: Callable[[str], str | None],
) -> dict[str, Past]:
    """What each lost comment was on, by thread id, where the history says.

    ponytail: a comment brought in with a restored version is stored beside
    the file (rangesHash), not as an edit, so it keeps only what came before
    the restore. Read that blob too if people report it.
    """
    wanted = set(lost_ids)
    files: dict[str, _File] = {}
    past: dict[str, Past] = {}

    def catch_up(file: _File) -> None:
        # A file is only read once a wanted comment turns up in it.
        if file.text is None:
            content = file.raw.get("content")
            if not isinstance(content, str):
                content = read_blob(file.raw["hash"])
            if content is None:
                raise ValueError("no copy of this file")
            file.text, file.hidden = content, " " * len(content)
        queue, file.queue = file.queue, []
        for operation in queue:
            _apply_edit(file, operation, past)

    def add(file: _File, op: dict[str, Any]) -> None:
        catch_up(file)
        cid, first, tail = op["commentId"], op["ranges"][0], op["ranges"][-1]
        span = (first["pos"], tail["pos"] + tail["length"])
        # Added again, under the same id, when its text is cut and pasted
        # somewhere else or a deletion is undone. It is wherever it was put
        # last, but what the reviewer selected is what it was put on first.
        past.setdefault(cid, Past(_quote(file.text or "", file.hidden, span)))
        for other in files.values():
            other.comments.pop(cid, None)
        file.comments[cid] = span

    # Whatever is wrong with one file costs that file and no other.
    broken = (ValueError, TypeError, KeyError, IndexError, AttributeError)

    def settle(file: _File | None) -> None:
        """Note what is left of each comment, before the file goes."""
        if file is None or not file.comments:
            return
        try:
            catch_up(file)
        except broken:
            return
        for cid, (start, end) in file.comments.items():
            if " " in file.hidden[start:end]:
                past[cid].last = _quote(file.text or "", file.hidden, (start, end))

    for change in changes:
        for op in change.get("operations") or []:
            path = op.get("pathname")
            file = files.get(path)
            if op.get("file"):
                settle(file)                # restored, or uploaded over
                files[path] = _File(op["file"])
            elif isinstance(op.get("newPathname"), str):
                files.pop(path, None)
                if op["newPathname"] and file:
                    settle(files.get(op["newPathname"]))
                    files[op["newPathname"]] = file
                else:
                    settle(file)
            elif file and op.get("textOperation"):
                file.queue.append(op["textOperation"])
            elif file and op.get("ranges") and op.get("commentId") in wanted:
                try:
                    add(file, op)
                except broken:
                    del files[path]

    for file in files.values():
        settle(file)
    return past


def mostly_there(words: str, original: str) -> bool:
    """Enough of what the reviewer selected to stand for it. A letter or two
    left over from a rewritten word marks the place, but quotes nothing."""
    return 2 * len(words.strip()) >= len(original.strip())


def locate_lost(text: str, past: Past | None) -> tuple[int, str] | None:
    """Where the comment belongs in today's text, and the words found there.

    What the history has left of it first, because its surroundings are the
    recent ones. A scrap of it is only better than nothing.
    """
    if past is None:
        return None
    last, original = past.last, past.original
    whole = last if last and mostly_there(last.text, original.text) else None
    return find_again(text, whole) or find_again(text, original) or find_again(text, last)


def find_again(text: str, quote: Quote | None) -> tuple[int, str] | None:
    """(offset, words) in today's text, or None when that is not certain.

    A wrong line is worse than none. Words found once still need something
    around them to match, because the copy that is left may not be the one that
    was commented on, and more of it the shorter they are. Words found twice
    need surroundings that clearly pick one of the two.

    On a real paper with 69 comments whose place was known, 67 were put on the
    right line, 2 were left alone, and none went to a wrong one.
    """
    if quote is None or not quote.text.strip():
        return None
    words, before, after = quote.text, quote.before, quote.after
    best, best_score, second = -1, -1, -1
    at = text.find(words)
    while at != -1:
        score = 0
        for a, b in zip(reversed(before), reversed(text[max(0, at - len(before)):at])):
            if a != b:
                break
            score += 1
        end = at + len(words)
        for a, b in zip(after, text[end:end + len(after)]):
            if a != b:
                break
            score += 1
        if score > best_score:
            best, best_score, second = at, score, best_score
        elif score > second:
            second = score
        at = text.find(words, at + 1)
    if best == -1:
        return None
    enough = 20 if second == -1 and len(words.strip()) >= 10 else 80
    sure = best_score >= enough and best_score >= 2 * second
    return (best, words) if sure else None
