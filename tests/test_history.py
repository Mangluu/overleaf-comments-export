"""Comments whose text was deleted, and finding them again.

Someone uninstalled the extension over this: every comment on their paper came
out on its last line. They had pasted a new version over the old one, Overleaf
had moved every comment to the end, and the export said nothing about it.

Python and the extension each replay the project's history, so both are held
to the same cases, and to a slow copy of the rules that shares no code with
either.
"""

from __future__ import annotations

import json
import random
import shutil
import subprocess
from dataclasses import asdict
from pathlib import Path

import pytest

from overleaf_comments_export import export as export_mod
from overleaf_comments_export.history import Quote, find_again, recover_anchors
from tests.test_export_wiring import FakeClient

CORE = Path(__file__).parent.parent / "browser-extension" / "src" / "export-core.js"
needs_node = pytest.mark.skipif(shutil.which("node") is None,
                                reason="node runs the extension's own core")

OLD = ("\\section{Intro}\nTouch input is fast and people like it.\n"
       "\\section{Method}\nWe ran twelve people through three conditions.\n"
       "\\section{Results}\nThe effect was large and surprising to us.\n")
NEW = OLD.replace("The effect was large and surprising to us.",
                  "Accuracy rose by nine points.").replace("\\section{Intro}\n",
                  "\\section{Intro}\nA new opening sentence.\nAnd another one.\n")


def _add(thread: str, words: str, text: str = OLD) -> dict:
    return {"operations": [{"pathname": "main.tex", "commentId": thread,
                            "ranges": [{"pos": text.index(words), "length": len(words)}]}]}


def _edit(*ops) -> dict:
    return {"operations": [{"pathname": "main.tex", "textOperation": list(ops)}]}


CREATED = {"operations": [{"pathname": "main.tex", "file": {"hash": "h1", "stringLength": len(OLD)}}]}
PASTED_OVER = [CREATED, _add("kept", "twelve people"), _add("rewritten", "large and surprising"),
               _edit(-len(OLD), NEW)]


def _python(changes, ids, blob=OLD):
    return {k: asdict(v) for k, v in
            recover_anchors(changes, ids, lambda h: blob if h == "h1" else None).items()}


def _extension(changes, ids, blob=OLD):
    script = ("const core = require(process.argv[1]);"
              "const { cases } = JSON.parse(require('fs').readFileSync(0, 'utf8'));"
              "(async () => { const out = [];"
              "for (const { changes, ids, blob } of cases) out.push(await core.recoverAnchors(changes, ids,"
              "  async (h) => { if (h !== 'h1') throw new Error('404'); return blob; }));"
              "process.stdout.write(JSON.stringify(out)); })();")
    many = isinstance(ids, list) and ids and isinstance(ids[0], list)
    cases = ([{"changes": c, "ids": i, "blob": b} for c, i, b in zip(changes, ids, blob)]
             if many else [{"changes": changes, "ids": ids, "blob": blob}])
    out = json.loads(subprocess.run(["node", "-e", script, str(CORE)], input=json.dumps({"cases": cases}),
                                    capture_output=True, encoding="utf-8", check=True).stdout)
    return out if many else out[0]


def test_a_paper_pasted_over_gives_back_what_each_comment_was_on():
    past = recover_anchors(PASTED_OVER, ["kept", "rewritten"], lambda h: OLD)
    assert past["kept"].original.text == "twelve people"
    assert past["rewritten"].original.text == "large and surprising"
    at, words = find_again(NEW, past["kept"].last)
    assert (at, words) == (NEW.index("twelve people"), "twelve people")
    assert find_again(NEW, past["rewritten"].last) is None, "that sentence is gone"


def test_words_found_twice_are_not_guessed_at():
    twice = "the same words here. " * 2
    assert find_again(twice, Quote("same words", "the ", " here. ")) is None
    # Once, but so short and so out of place that it could be anything.
    assert find_again("a fast car", Quote("fast", "Touch input is ", " and people")) is None
    # Twice, and only one of them is where it was.
    before, after = "A" * 60, "B" * 60
    text = f"some words, {before}some words{after}"
    assert find_again(text, Quote("some words", before, after)) == (72, "some words")
    # Twice, and either could be it.
    text = f"{before}some words{after}{before[5:]}some words{after}"
    assert find_again(text, Quote("some words", before, after)) is None


HARD = {
    "text hidden by a tracked deletion is not text": [
        CREATED, _add("c", "Touch input is fast"),
        _edit(OLD.index("input"), {"r": 6, "tracking": {"type": "delete", "userId": "u", "ts": "t"}},
              len(OLD) - OLD.index("input") - 6)],
    "deleted letter by letter": [
        CREATED, _add("c", "fast"),
        *[_edit(OLD.index("fast") + n - 1, -1, len(OLD) - OLD.index("fast") - 4) for n in (4, 3, 2, 1)]],
    "a renamed file": [
        CREATED, {"operations": [{"pathname": "main.tex", "newPathname": "paper.tex"}]},
        {"operations": [{"pathname": "paper.tex", "commentId": "c",
                         "ranges": [{"pos": OLD.index("fast"), "length": 4}]}]}],
    "an undo that brings the words back": [
        CREATED, _add("c", "fast"),
        _edit(OLD.index("fast"), -4, len(OLD) - OLD.index("fast") - 4),
        _edit(OLD.index("fast"), {"i": "fast", "commentIds": ["c"]}, len(OLD) - OLD.index("fast") - 4)],
    "a file the history no longer has": [
        {"operations": [{"pathname": "main.tex", "file": {"hash": "gone"}}]}, _add("c", "fast")],
    "an edit that does not fit the file": [CREATED, _edit(5, "x"), _add("c", "fast")],
    "nothing at all": [],
}


def test_the_awkward_histories():
    got = {name: _python(changes, ["c"]).get("c") for name, changes in HARD.items()}
    assert got["text hidden by a tracked deletion is not text"]["last"]["text"] == "Touch is fast"
    assert got["deleted letter by letter"]["original"]["text"] == "fast"
    assert got["deleted letter by letter"]["last"]["text"] == "f"
    assert got["a renamed file"]["original"]["text"] == "fast"
    assert got["an undo that brings the words back"]["last"]["text"] == "fast"
    for name in ("a file the history no longer has", "an edit that does not fit the file", "nothing at all"):
        assert got[name] is None, name


def _random_history(rng: random.Random):
    """A history and what a slow, obvious copy of the rules makes of it. Here
    every character remembers which comments it belongs to."""
    letters = "abcdef \n"
    blob = "".join(rng.choice(letters) for _ in range(rng.randint(5, 60)))
    doc = [[c, False, set()] for c in blob]           # letter, hidden, comments
    changes = [{"operations": [{"pathname": "main.tex", "file": {"hash": "h1"}}]}]
    expected: dict[str, dict] = {}

    def seen(cid):
        return "".join(c for c, hidden, ids in doc if cid in ids and not hidden)

    for step in range(rng.randint(1, 14)):
        if doc and (rng.random() < 0.3 or not expected):
            start = rng.randrange(len(doc))
            length = rng.randint(1, min(12, len(doc) - start))
            cid = f"c{step}"
            for cell in doc[start:start + length]:
                cell[2].add(cid)
            changes.append(_edit())
            changes[-1] = {"operations": [{"pathname": "main.tex", "commentId": cid,
                                           "ranges": [{"pos": start, "length": length}]}]}
            expected[cid] = {"original": seen(cid), "last": None}
            continue
        ops, new, read = [], [], 0
        before = {cid: seen(cid) for cid in expected}
        while True:
            kind = rng.random()
            left = len(doc) - read
            if kind < 0.3:
                text = "".join(rng.choice(letters) for _ in range(rng.randint(1, 6)))
                hidden = rng.random() < 0.1
                ops.append({"i": text, "tracking": {"type": "delete"}} if hidden else text)
                # Inside a comment when there is some of it on both sides.
                rest = doc[read:]
                inside = {cid for cid in expected
                          if any(cid in c[2] for c in new) and any(cid in c[2] for c in rest)}
                new += [[c, hidden, set(inside)] for c in text]
            elif left and kind < 0.6:
                n = rng.randint(1, min(left, 15))
                ops.append(-n)
                read += n
            elif left:
                n = rng.randint(1, left)
                track = rng.choice([None, None, None, "delete", "none"])
                ops.append({"r": n, "tracking": {"type": track}} if track else n)
                new += [[c, h if track is None else track == "delete", ids]
                        for c, h, ids in doc[read:read + n]]
                read += n
            elif ops:
                break
        doc = new
        changes.append(_edit(*ops))
        for cid, was in before.items():
            if was and not seen(cid):
                expected[cid]["last"] = was
    for cid in expected:
        if seen(cid):
            expected[cid]["last"] = seen(cid)
    return changes, blob, expected


@needs_node
def test_both_agree_with_a_slow_copy_of_the_rules():
    rng = random.Random(20261222)
    runs = [_random_history(rng) for _ in range(400)]
    extension = _extension([c for c, _, _ in runs], [list(e) or ["none"] for _, _, e in runs],
                           [b for _, b, _ in runs])
    for (changes, blob, expected), theirs in zip(runs, extension):
        ours = _python(changes, list(expected), blob)
        assert ours == theirs, json.dumps(changes)
        assert {cid: {"original": q["original"]["text"], "last": (q["last"] or {}).get("text")}
                for cid, q in ours.items()} == expected, json.dumps(changes)


@needs_node
def test_both_read_the_same_awkward_histories():
    for name, changes in {**HARD, "pasted over": PASTED_OVER}.items():
        ids = ["c", "kept", "rewritten"]
        assert _extension(changes, ids) == _python(changes, ids), name


@needs_node
def test_both_find_the_words_in_the_same_place():
    rng = random.Random(7)
    texts, quotes = [], []
    for _ in range(300):
        text = "".join(rng.choice("ab ") for _ in range(rng.randint(0, 200)))
        start = rng.randint(0, len(text))
        end = start + rng.randint(0, 50)
        texts.append(text if rng.random() < 0.7 else text[::-1])
        quotes.append(Quote(text[start:end], text[max(0, start - 60):start], text[end:end + 60]))
    script = ("const core = require(process.argv[1]);"
              "const { texts, quotes } = JSON.parse(require('fs').readFileSync(0, 'utf8'));"
              "process.stdout.write(JSON.stringify(texts.map((t, i) => {"
              "  const r = core.findAgain(t, quotes[i]); return r && [r.offset, r.text]; })));")
    out = subprocess.run(["node", "-e", script, str(CORE)],
                         input=json.dumps({"texts": texts, "quotes": [asdict(q) for q in quotes]}),
                         capture_output=True, encoding="utf-8", check=True).stdout
    ours = [find_again(t, q) for t, q in zip(texts, quotes)]
    assert json.loads(out) == [list(r) if r else None for r in ours]
    assert sum(r is not None for r in ours) > 50, "the test found nothing to compare"


# --- the whole export, on the paper that was pasted over -------------------

class PastedOver(FakeClient):
    """What Overleaf sends after a paste over the whole file: both comments
    at the very end, with no text."""
    history = PASTED_OVER
    now = NEW

    def get_threads(self, project_id):
        def thread(n, text):
            return {"messages": [{"id": f"m{n}", "content": text, "timestamp": 1_700_000_000_000 + n,
                                  "user_id": "u1", "user": {"name": "Ana"}}], "resolved": False}
        return {"kept": thread(1, "How recruited?"), "rewritten": thread(2, "Tone this down.")}

    def get_project_ranges(self, project_id):
        return [{"id": "doc1", "ranges": {"changes": [], "comments": [
            {"op": {"p": len(self.now), "c": "", "t": t}} for t in ("kept", "rewritten")]}}]

    def get_doc_paths(self, project_id):
        return ["main.tex"]

    def download_doc(self, project_id, doc_id):
        return self.now, "main.tex"

    def get_history(self, project_id):
        return self.history

    def get_blob(self, project_id, blob_hash):
        return OLD


def _run(monkeypatch, tmp_path, client):
    monkeypatch.setattr(export_mod, "OverleafClient", client)
    export_mod.run_export("https://www.overleaf.com/project/" + "a" * 24, str(tmp_path),
                          response_letter=True)
    payload = json.loads((tmp_path / "comments.json").read_text(encoding="utf-8"))
    return ({c["thread_id"]: c for c in payload["comments"]},
            next(tmp_path.glob("comments-*.md")).read_text(encoding="utf-8"),
            next(tmp_path.glob("response*.md")).read_text(encoding="utf-8"))


def test_the_export_puts_back_what_it_can_and_says_what_it_cannot(monkeypatch, tmp_path):
    comments, markdown, letter = _run(monkeypatch, tmp_path, PastedOver)

    kept = comments["kept"]
    assert NEW[kept["offset"]:].startswith("twelve people")
    assert (kept["anchored_text"], kept["stale"], kept["text_deleted"]) == ("twelve people", False, True)
    assert kept["nearest_heading"] == "Method"

    lost = comments["rewritten"]
    assert (lost["anchored_text"], lost["stale"], lost["text_deleted"]) == ("large and surprising", True, True)
    assert lost["context"]["before"].endswith("The effect was")

    assert "**⚠ Place lost:** 1." in markdown and "**Place found again:** 1." in markdown
    assert "The effect was **▸large and surprising◂** to us." in markdown
    assert "text deleted, line approximate" in markdown
    assert "`main.tex` (text since rewritten)" in letter


def test_what_is_left_of_the_words_is_enough_to_place_it(monkeypatch, tmp_path):
    """Half the commented phrase was cut before the paste, so the reviewer's
    whole selection is nowhere in the paper, but what remained of it is."""
    cut = " and people"
    at = OLD.index(cut)

    class Trimmed(PastedOver):
        now = OLD.replace(cut, "")
        history = [CREATED, _add("kept", "fast and people"), _edit(at, -len(cut), len(OLD) - at - len(cut))]
    comments, _, _ = _run(monkeypatch, tmp_path, Trimmed)
    kept = comments["kept"]
    assert (kept["anchored_text"], kept["offset"], kept["stale"]) == ("fast", OLD.index("fast"), False)


@pytest.mark.parametrize("nothing_useful", [[], [{"operations": 5}], ["?"]])
def test_without_a_history_the_export_still_says_so(monkeypatch, tmp_path, nothing_useful):
    class NoHistory(PastedOver):
        history = nothing_useful
    comments, markdown, _ = _run(monkeypatch, tmp_path, NoHistory)
    assert all(c["stale"] and c["text_deleted"] for c in comments.values())
    assert "**⚠ Place lost:** 2." in markdown


# --- asking Overleaf for it ------------------------------------------------

class _Reply:
    def __init__(self, status=200, body=None, content=b""):
        self.status_code, self.ok, self._body, self.content = status, status < 400, body, content
        self.headers = {"Content-Type": "application/json"} if body is not None else {}

    def json(self):
        return self._body

    def raise_for_status(self):
        assert self.ok


def _client(monkeypatch, answer):
    from overleaf_comments_export.client import OverleafClient
    client, asked = OverleafClient(), []

    def request(url, **kwargs):
        asked.append(url.split("/project/p/")[1])
        return answer(asked[-1])
    monkeypatch.setattr(client, "_request", request)
    return client, asked


def test_every_page_of_the_history_is_read(monkeypatch):
    pages = {"0": _Reply(body={"changes": [1, 2], "hasMore": True}),
             "2": _Reply(body={"changes": [3], "hasMore": False})}
    client, asked = _client(monkeypatch, lambda path: pages[path.split("since=")[1].split("&")[0]])
    assert client.get_history("p") == [1, 2, 3]
    assert asked == ["changes?since=0&paginated=true", "changes?since=2&paginated=true"]


@pytest.mark.parametrize("status", [401, 404])
def test_a_history_that_cannot_be_read_does_not_stop_the_export(monkeypatch, status):
    client, _ = _client(monkeypatch, lambda path: _Reply(status))
    assert client.get_history("p") == []
    assert client.get_blob("p", "h") is None


def test_an_old_copy_of_a_file_is_read_as_utf8(monkeypatch):
    client, _ = _client(monkeypatch, lambda path: _Reply(content="naïve “words”".encode()))
    assert client.get_blob("p", "h") == "naïve “words”"
