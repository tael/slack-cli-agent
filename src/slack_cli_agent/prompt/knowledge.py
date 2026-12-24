# Files are reread on every request so edits take effect without a restart.

from __future__ import annotations

import dataclasses
import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from pathlib import Path

from .index_rows import MAX_WORD_ROWS, ROWS_MARK, match_rows, shown_row, split_rows
from .trigger_match import any_trigger_matches

# A knowledge file whose first line starts with this is loaded only if the
# request text contains one of the trigger words listed after it; files
# without this marker are always loaded.
WHEN_MARK = "<!-- when:"
#: A line the nightly learner appended ("- ... <!-- learn:... -->").
#: These are dated incident notes, not standing rules, so they leave the
#: prompt and stay one Grep away in the file they live in.
LEARN_MARK = "<!-- learn:"
#: The lines the learner writes above what it appends (learning/apply.py). A
#: document holding only these has no body of its own.
LEARN_SECTION_NOTE_WRITTEN = "가 대화에서 확인한 것을 날짜와 함께 쌓는다."
LEARN_SECTION_NOTE_REVERT = "틀린 것이 보이면 그 줄을 지우면 된다."
#: A comment line among the leading ones marks the file as first to keep when
#: the byte budget is tight.
PRIORITY_MARK = "<!-- priority: high -->"

#: The wiki index the knowledge mirror writes into `knowledge/` for a loader
#: that could not read `wiki/index.md` itself. Once the loader reads the index,
#: this copy would put the same text in the prompt twice, so it is skipped
#: whenever the index itself is there.
WIKI_INDEX_MIRROR = "_위키목차.md"

_SKIPPED_HEADER = (
    "# 지금 싣지 않은 주제별 지식\n\n"
    "아래 파일은 이번 요청 낱말과 맞지 않아 싣지 않았다.\n"
    "그 주제를 다루게 되면 파일을 직접 읽는다. 없는 것으로 답하지 않는다.\n\n"
)
#: Left out for lack of room, not for lack of relevance. Kept apart from
#: _SKIPPED_HEADER because telling the model "this didn't match your words"
#: about a file that did match would be a lie.
BUDGET_OMITTED_HEADER = (
    "# 자리가 없어 싣지 못한 지식\n\n"
    "아래 파일은 지침 상한에 걸려 이번에는 싣지 않았다.\n"
    "그 주제를 다루게 되면 파일을 직접 읽는다. 없는 것으로 답하지 않는다.\n\n"
)
_CHANNEL_HEADER = "# 이 채널의 지식\n\n앞에 적힌 것과 다르게 적힌 항목이 있으면 여기를 따른다.\n\n"
#: A per-bot channel rule that the knowledge mirror must not overwrite. The
#: mirror copies a sibling bot's `knowledge/` over this bot's every night, so a
#: rule meant for one bot only lives in `local/` instead and loads last, over
#: everything the mirror could have replaced.
_LOCAL_HEADER = (
    "# 이 봇만의 채널 규정\n\n앞에 적힌 것과 다르게 적힌 항목이 있으면 여기를 따른다.\n\n"
)
_RECORD_ONLY_HEADER = (
    "# 학습 기록만 있는 파일\n\n"
    "아래 파일은 본문 없이 학습 기록만 있어 싣지 않았다. 과거 정정이 필요하면 "
    "Grep 으로 키워드와 'learn:' 을 찾는다.\n\n"
)
_LEARNED_HEADER = (
    "# 학습이 쌓은 지식\n\n"
    "대화에서 확인한 것을 날짜와 함께 쌓은 것이다. 사람이 쓴 지식과 어긋나면\n"
    "사람이 쓴 쪽을 따른다.\n\n"
)


@dataclass(frozen=True)
class KnowledgeDocument:
    """One knowledge file as it would be sent, with the path to name it by.

    The path is what a budget-omitted note points at, so the model can read
    the file itself instead of answering as if it did not exist. Documents
    stay separate all the way to rendering: merging several into one would
    drop them together and name only the first in that note.
    """

    path: Path
    text: str
    #: Learned knowledge gets one shared header, printed once above the first
    #: of them that survives the budget.
    learned: bool = False
    #: Loaded because its `when:` words matched this request, not on every
    #: turn. The system prompt puts these after the fixed sections so the
    #: part every request in a channel shares stays byte-identical for the
    #: prompt cache.
    selected: bool = False
    #: Channel knowledge or local overlay: judged first against the budget.
    pinned: bool = False
    #: Index rows taken out of `text` (ROWS_MARK).
    rows: tuple[str, ...] = ()
    #: Nothing but learner lines: `text` is empty and only the path is named.
    record_only: bool = False

    @property
    def size(self) -> int:
        return len(self.text.encode("utf-8"))


KNOWLEDGE_ALL = "all"
KNOWLEDGE_FIXED = "fixed"
KNOWLEDGE_SELECTED = "selected"
#: The fixed documents every channel shares, and the pinned ones only one
#: channel has. The two together are KNOWLEDGE_FIXED.
KNOWLEDGE_FIXED_COMMON = "fixed_common"
KNOWLEDGE_CHANNEL = "channel"


class KnowledgeLoader:
    def __init__(
        self,
        persona_file: Path,
        knowledge_dir: Path,
        domain_file: Path | None = None,
        learned_dir: Path | None = None,
        local_dir: Path | None = None,
        always_skills: Collection[str] = (),
        wiki_dir: Path | None = None,
        defer_learn_lines: bool = True,
    ) -> None:
        # True keeps learner-appended lines out of the prompt and leaves a
        # pointer to grep them (LEARN_MARK).
        self._defer_learn_lines = defer_learn_lines
        self._persona_file = persona_file
        self._knowledge_dir = knowledge_dir
        self._domain_file = domain_file
        self._learned_dir = learned_dir
        # None means this bot keeps no mirror-exempt overlay. When set, a
        # `<channel>.md` here loads last, after knowledge and learned, so it wins
        # over anything the nightly mirror could have replaced. Channel-scoped
        # only: common `_*.md` belongs in the mirrored `knowledge/`.
        self._local_dir = local_dir
        # Common knowledge files named after one of these (stem with its
        # leading "_" stripped, e.g. "_metabase.md" -> "metabase") load even
        # when their own `when:` marker doesn't match this request's words.
        # A trigger match is one way in; standing clearance named here is
        # another, and the two don't cancel each other out.
        self._always_skills = frozenset(always_skills)
        # None means this bot keeps no wiki. When set, `index.md` here loads on
        # every turn regardless of `when:` words, after common knowledge and
        # before the channel file; the pages it lists are opened by the model.
        self._wiki_dir = wiki_dir

    def persona_text(self, include_domain: bool = False) -> str:
        parts: list[str] = []
        if self._persona_file.exists():
            parts.append(self._persona_file.read_text(encoding="utf-8"))
        if include_domain and self._domain_file and self._domain_file.exists():
            parts.append(self._domain_file.read_text(encoding="utf-8"))
        return "\n\n".join(parts).strip()

    def knowledge_text(self, channel_slug: str, prompt: str = "") -> str:
        return self.knowledge_within(channel_slug, prompt, budget=None)

    def knowledge_within(
        self, channel_slug: str, prompt: str = "", budget: int | None = None,
    ) -> str:
        """The same text, dropped to whole documents that fit in `budget` bytes.

        Whole documents rather than a character cut: a knowledge file is one
        unit of meaning and cutting it mid-sentence detaches the exception from
        the rule it belongs to. None means no cap.
        """
        return self.knowledge_selection(channel_slug, prompt, budget)[0]

    def knowledge_selection(
        self, channel_slug: str, prompt: str = "", budget: int | None = None,
        part: str = KNOWLEDGE_ALL, chat: bool = False,
    ) -> tuple[str, tuple[KnowledgeDocument, ...]]:
        """The text plus what the budget left out, for the caller that has to
        report it. A budget of 0 or less renders nothing at all -- printing the
        omission list there would add bytes to a prompt that already has none
        to spare.

        `part` narrows it to the documents that load on every turn
        (KNOWLEDGE_FIXED) or to the ones this request's words picked plus the
        list of the ones they did not (KNOWLEDGE_SELECTED). The two together
        carry what KNOWLEDGE_ALL carries.

        `chat` is a chat channel's request (`mode: chat` or `chat: active`):
        learner lines stay in, and `always_skills` does not pull in a topic
        file its `when:` words did not match."""
        documents, skipped = self.documents(channel_slug, prompt, chat=chat)
        if part == KNOWLEDGE_FIXED:
            documents, skipped = tuple(d for d in documents if not d.selected), ()
        elif part == KNOWLEDGE_FIXED_COMMON:
            documents, skipped = tuple(d for d in documents if not d.selected and not d.pinned), ()
        elif part == KNOWLEDGE_CHANNEL:
            documents, skipped = tuple(d for d in documents if d.pinned), ()
        elif part == KNOWLEDGE_SELECTED:
            documents = tuple(d for d in documents if d.selected)
        if budget is not None and budget <= 0:
            return "", documents
        kept, omitted = _within_budget(documents, budget, skipped)
        return _render(kept, omitted, skipped), tuple(omitted)

    def matched_text(self, channel_slug: str, prompt: str = "", chat: bool = False) -> str:
        """The documents this request's `when:` words picked, without the list
        of the ones they did not."""
        documents, _ = self.documents(channel_slug, prompt, chat=chat)
        return _render([doc for doc in documents if doc.selected], (), ())

    def matching_index_rows(self, channel_slug: str, prompt: str = "", chat: bool = False) -> str:
        """The index rows this request asks about, "" when none. Only documents
        this request loads are searched."""
        documents, _ = self.documents(channel_slug, prompt, chat=chat)
        return _render_rows([doc for doc in documents if doc.rows], prompt)

    def documents(
        self, channel_slug: str, prompt: str = "", chat: bool = False,
    ) -> tuple[tuple[KnowledgeDocument, ...], tuple[Path, ...]]:
        """Every document this request would carry, in send order.

        Split out so the caller can decide what fits; the loader stays the one
        place that knows where documents come from and how they are labelled.
        """
        skipped: list[Path] = []
        wiki = self._wiki_index()
        always = frozenset() if chat else self._always_skills
        documents = list(self._from_dir(
            self._knowledge_dir, channel_slug, prompt, skipped,
            after_common=wiki, skip_names={WIKI_INDEX_MIRROR} if wiki else frozenset(),
            always_skills=always,
        ))
        learned = (
            self._from_dir(
                self._learned_dir, channel_slug, prompt, skipped, always_skills=always,
            )
            if self._learned_dir is not None
            else []
        )
        documents += [dataclasses.replace(doc, learned=True) for doc in learned]
        documents += self._local_overlay(channel_slug)
        if self._defer_learn_lines and not chat:
            documents = [d for doc in documents if (d := _defer_learn_lines(doc)) is not None]
        return tuple(documents), tuple(skipped)

    def _local_overlay(self, channel_slug: str) -> list[KnowledgeDocument]:
        """The per-bot channel rule, headed and placed last. Empty when there is
        no local directory, no channel, or no file: a missing overlay is the
        normal case, not an error."""
        if self._local_dir is None or not channel_slug:
            return []
        local_file = self._local_dir / f"{channel_slug}.md"
        text = _read_or_none(local_file)
        if text is None:
            return []
        return [KnowledgeDocument(path=local_file, text=_LOCAL_HEADER + text, pinned=True)]

    def _wiki_index(self) -> list[KnowledgeDocument]:
        """The wiki index with `~/` paths spelled out. Read takes absolute paths
        only, so a `~/.<bot>/persona/wiki/<page>.md` left as written is a page
        the model cannot open."""
        if self._wiki_dir is None:
            return []
        index = self._wiki_dir / "index.md"
        text = _read_or_none(index)
        if text is None:
            return []
        home = Path.home()
        try:
            tilde = "~/" + str(self._wiki_dir.relative_to(home))
        except ValueError:
            tilde = None
        if tilde is not None:
            text = text.replace(tilde, str(self._wiki_dir))
        return [KnowledgeDocument(path=index, text=text)]

    def _from_dir(
        self, directory: Path, channel_slug: str, prompt: str, skipped: list[Path],
        after_common: Sequence[KnowledgeDocument] = (),
        skip_names: Collection[str] = frozenset(),
        always_skills: Collection[str] = frozenset(),
    ) -> list[KnowledgeDocument]:
        parts: list[KnowledgeDocument] = []
        low = (prompt or "").lower()
        if directory.is_dir():
            for common in sorted(directory.glob("_*.md")):
                if common.name in skip_names:
                    continue
                text = _read_or_none(common)
                if text is None:
                    # An iCloud symlink target that is not downloaded yet raises
                    # OSError 11. One unreadable knowledge file is a gap in the
                    # prompt, not a reason to answer nothing.
                    skipped.append(common)
                    continue
                triggers = self._triggers(text)
                always = common.stem.lstrip("_") in always_skills
                if triggers is not None and not always and not any_trigger_matches(triggers, low):
                    skipped.append(common)
                    continue
                parts.append(_without_rows(KnowledgeDocument(
                    path=common, text=text, selected=triggers is not None and not always,
                )))
        parts.extend(after_common)
        if channel_slug:
            channel_file = directory / f"{channel_slug}.md"
            channel_text = _read_or_none(channel_file)
            if channel_text is not None:
                parts.append(KnowledgeDocument(
                    path=channel_file,
                    text=_CHANNEL_HEADER + channel_text,
                    pinned=True,
                ))
        return parts

    @staticmethod
    def _triggers(text: str) -> list[str] | None:
        for line in text.lstrip().split("\n"):
            line = line.strip()
            if line.startswith(WHEN_MARK):
                body = line[len(WHEN_MARK) :].split("-->", 1)[0]
                return [w.strip().lower() for w in body.split(",") if w.strip()]
            if not (line.startswith("<!--") and line.endswith("-->")):
                return None
        return None


#: The line count in the deferred-learning note. SystemPromptComposer's
#: fingerprint replaces it with a fixed value so one learned line added at
#: night does not reset every open session.
LEARN_NOTE_COUNT = re.compile(r"\(학습 기록 \d+줄은 지침에서 뺐다")
LEARN_NOTE_COUNT_FIXED = "(학습 기록 N줄은 지침에서 뺐다"
_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)


def _has_priority_mark(text: str) -> bool:
    """True when a leading run of `<!-- ... -->` lines holds the priority mark."""
    return _has_leading_mark(text, PRIORITY_MARK)


def _has_leading_mark(text: str, mark: str) -> bool:
    for line in text.lstrip().split("\n"):
        line = line.strip()
        if not (line.startswith("<!--") and line.endswith("-->")):
            return False
        if line == mark:
            return True
    return False


def _priority(doc: KnowledgeDocument) -> int:
    """Budget rank, higher is judged first."""
    if doc.pinned:
        return 3
    if _has_priority_mark(doc.text):
        return 2
    return 1 if doc.selected else 0


def _defer_learn_lines(doc: KnowledgeDocument) -> KnowledgeDocument | None:
    """The document without its learner lines, plus one line saying where
    they went. Unchanged when it has none. With no body left it is reduced to
    its path, or dropped when it has no learner line to point at."""
    lines = doc.text.split("\n")
    kept = [line for line in lines if LEARN_MARK not in line]
    moved = len(lines) - len(kept)
    if (moved or doc.learned) and not _has_body("\n".join(kept)):
        return dataclasses.replace(doc, text="", record_only=True) if moved else None
    if moved == 0:
        return doc
    # No line count: a learned line added at night changed the number and with
    # it the system prompt, so every new thread rewrote the whole cached block.
    note = (
        "\n(학습 기록은 지침에서 뺐다. 이 주제의 과거 정정이 필요하면 "
        f"Grep 으로 {doc.path} 에서 키워드와 'learn:' 을 찾는다.)\n"
    )
    return dataclasses.replace(doc, text="\n".join(kept).rstrip() + "\n" + note)


def _has_body(text: str) -> bool:
    """Whether anything but headings, comments, blank lines and the learner's
    own notes is left."""
    text = text.removeprefix(_CHANNEL_HEADER).removeprefix(_LOCAL_HEADER)
    for line in _COMMENT.sub("", text).split("\n"):
        line = line.strip()
        if not line or line.startswith("#") or line == LEARN_SECTION_NOTE_REVERT:
            continue
        if not line.endswith(LEARN_SECTION_NOTE_WRITTEN):
            return True
    return False


def _without_rows(doc: KnowledgeDocument) -> KnowledgeDocument:
    """An index document without its rows, plus where to find them. Unchanged
    when it is not marked or has no rows."""
    if not _has_leading_mark(doc.text, ROWS_MARK):
        return doc
    kept, rows = split_rows(doc.text)
    if not rows:
        return doc
    note = (
        "\n\n(색인 행은 여기 싣지 않았다. 이번 요청에 맞는 행만 따로 싣는다. "
        "맞는 행이 없거나 다른 말로 물었으면 \"노트 없음\" 으로 답하기 전에 "
        f"Grep 으로 {doc.path.absolute()} 를 찾는다.)\n"
    )
    return dataclasses.replace(doc, text=kept.rstrip() + note, rows=rows)


def _render_rows(documents: Sequence[KnowledgeDocument], prompt: str) -> str:
    matches = [match_rows(doc.rows, prompt) for doc in documents]
    ranked = sorted(
        ((-score, d, row) for d, match in enumerate(matches) for row, score in match.partial),
    )
    blocks: list[str] = []
    for d, (doc, match) in enumerate(zip(documents, matches, strict=True)):
        picked = [*match.whole, *(row for _, owner, row in ranked[:MAX_WORD_ROWS] if owner == d)]
        if picked:
            lines = "\n".join(shown_row(doc.rows[row]) for row in picked)
            blocks.append(f"{doc.path.absolute()} 의 행\n{lines}")
    if not blocks:
        return ""
    cut = ranked[MAX_WORD_ROWS:]
    if cut:
        paths = ", ".join(str(documents[d].path.absolute()) for d in sorted({d for _, d, _ in cut}))
        blocks.append(f"낱말만 겹치는 행 {len(cut)}개는 싣지 않았다. 필요하면 Grep 으로 {paths} 를 찾는다.")
    return "# 이번 요청에 맞는 색인 행\n\n" + "\n\n".join(blocks)


def _read_or_none(path: Path) -> str | None:
    """None when the file is not there to read. A slug migration renames this
    file while a request is being served, so exists() then read_text() can hit
    the gap between the two, and a missing knowledge file must not stop the
    reply."""
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def _render(
    kept: Sequence[KnowledgeDocument],
    omitted: Sequence[KnowledgeDocument],
    skipped: Sequence[Path],
) -> str:
    parts: list[str] = []
    bodies = [doc for doc in kept if not doc.record_only]
    for i, doc in enumerate(bodies):
        first_learned = doc.learned and not any(d.learned for d in bodies[:i])
        parts.append(_LEARNED_HEADER + doc.text if first_learned else doc.text)
    if records := [f"- {doc.path}" for doc in kept if doc.record_only]:
        parts.append(_RECORD_ONLY_HEADER + "\n".join(records))
    if skipped:
        parts.append(_SKIPPED_HEADER + _name_lines(skipped))
    if omitted:
        parts.append(BUDGET_OMITTED_HEADER + _name_lines([doc.path for doc in omitted]))
    return "\n\n".join(parts).strip()


def _name_lines(paths: Sequence[Path]) -> str:
    lines = []
    for path in paths:
        line = f"- {path.stem.lstrip('_')} : {path}"
        heading = _heading(path)
        if heading:
            line += f" — {heading}"
        lines.append(line)
    return "\n".join(lines)


#: Headings of files left out, keyed by path and mtime so an edited file is
#: read again. `_within_budget` renders the omission list once per candidate
#: document, so reading the file every time would be one open per pair.
_HEADING_CACHE: dict[tuple[str, int], str] = {}


def _heading(path: Path) -> str:
    """The file's `# ` title, for a name that says what the file holds.

    A file-name slug alone does not tell the model whether the file answers
    the question in front of it, so a file left out for lack of room goes
    unopened. Empty when the file has no heading or cannot be read: a name
    without a title is still a usable pointer.
    """
    try:
        key = (str(path), path.stat().st_mtime_ns)
    except OSError:
        return ""
    cached = _HEADING_CACHE.get(key)
    if cached is not None:
        return cached
    text = _read_or_none(path)
    heading = ""
    if text is not None:
        for line in text.splitlines():
            if line.startswith("# "):
                heading = line[2:].strip()
                break
    _HEADING_CACHE[key] = heading
    return heading


def _within_budget(
    documents: Sequence[KnowledgeDocument],
    budget: int | None,
    skipped: Sequence[Path] = (),
) -> tuple[list[KnowledgeDocument], list[KnowledgeDocument]]:
    """Picks the documents whose rendered text fits in `budget` bytes.

    Not a prefix cut: a document that doesn't fit is skipped and the ones
    behind it are still considered. Documents are judged by priority, not
    file order, but kept and omitted come back in the order given.

    The size compared against the budget is the rendered text, headers and blank
    lines included. Counting document bodies alone let the omission note push the
    result past the budget it was supposed to keep.
    """
    if budget is None:
        return list(documents), []
    order = sorted(range(len(documents)), key=lambda i: (-_priority(documents[i]), i))
    kept_idx: set[int] = set()
    omitted_idx: set[int] = set()
    for i in order:
        pending = [j for j in order if j not in kept_idx and j != i and j not in omitted_idx]
        candidate = [documents[j] for j in sorted([*kept_idx, i])]
        rest = [documents[j] for j in sorted([*omitted_idx, *pending])]
        if _size(_render(candidate, rest, skipped)) <= budget:
            kept_idx.add(i)
        else:
            omitted_idx.add(i)
    kept = [documents[i] for i in sorted(kept_idx)]
    omitted = [documents[i] for i in sorted(omitted_idx)]
    return kept, omitted


def _size(text: str) -> int:
    return len(text.encode("utf-8"))
