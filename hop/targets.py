from __future__ import annotations

import os.path
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Sequence
from urllib.parse import urlparse

if TYPE_CHECKING:
    from hop.backends import SessionBackend
    from hop.session import ProjectSession

# Permissive on purpose: any path-shaped token may match. Existence filtering
# happens outside this module (via ``backend.paths_exist`` from the focused
# hop session) so the regex stays generous and the resolver stays pure.
#
# Screen text separates rows the way kitty's hints kitten does: ``\r`` after a
# soft-wrapped row, ``\n`` after any other, and ``\0`` padding a row that
# doesn't reach the last column. Like kitty's own URL matching, a URL reads on
# across a row end it fills, and a file path only across a soft wrap. A URL
# leaves out trailing punctuation, as in "see https://example.com.".
VISIBLE_OUTPUT_TARGET_PATTERN = re.compile(
    r"""
    (?P<url>https?://(?:[^\s\0<>"'`)\]}]|[\r\n](?=[^\s\0<>"'`)\]}]))+(?<![.,;:!?\r\n]))
    |
    (?P<rails>Processing\s+[A-Z][A-Za-z0-9_:]*Controller\#[A-Za-z_][A-Za-z0-9_]*)
    |
    (?P<rails_bare>[A-Z][A-Za-z0-9_:]*Controller\#[A-Za-z_][A-Za-z0-9_]*)
    |
    (?:\w+\()?
    (?P<file>
        [~./]?[-a-zA-Z0-9_./]
        (?:[-a-zA-Z0-9_+\-,./@\[\]$]|[:\r](?=[-a-zA-Z0-9_+\-,./@\[\]$]))*
        (?:\([-a-zA-Z0-9_+\-,./@\[\]$]*\)[-a-zA-Z0-9_+\-,./@\[\]$]*)*
        (?:",\s+line\s+\d+)?
    )
    \)?
    """,
    re.VERBOSE,
)

_PYTHON_TRACEBACK_LINE_SUFFIX = re.compile(r'",\s+line\s+(\d+)$')

_NAMES_SOMETHING = re.compile(r"\w")

RAILS_REFERENCE_PATTERN = re.compile(
    r"^(?:Processing\s+)?(?P<controller>[A-Z][A-Za-z0-9_:]*Controller)#(?P<action>[A-Za-z_][A-Za-z0-9_]*)$"
)


@dataclass(frozen=True, slots=True)
class ResolvedUrlTarget:
    url: str


@dataclass(frozen=True, slots=True)
class ResolvedFileTarget:
    path: Path
    line_number: int | None = None

    @property
    def editor_target(self) -> str:
        if self.line_number is None:
            return str(self.path)
        return f"{self.path}:{self.line_number}"


ResolvedTarget = ResolvedUrlTarget | ResolvedFileTarget


@dataclass(frozen=True, slots=True)
class SyntacticUrlTarget:
    url: str


@dataclass(frozen=True, slots=True)
class SyntacticFileTarget:
    path_text: str
    line_number: int | None = None


@dataclass(frozen=True, slots=True)
class SyntacticRailsRefTarget:
    controller: str
    action: str


SyntacticTarget = SyntacticUrlTarget | SyntacticFileTarget | SyntacticRailsRefTarget


def parse_visible_output_target(selection: str) -> SyntacticTarget | None:
    """Pure-string parse of a selection into a syntactic target.

    Returns ``None`` for empty input. The output union tells the caller
    what kind of target was recognized; turning it into a dispatchable
    ``ResolvedTarget`` (which may require backend I/O, e.g. for Rails
    refs) is the job of ``resolve_target``.
    """

    cleaned_selection = selection.strip()
    if not cleaned_selection:
        return None

    url = _normalize_url(cleaned_selection)
    if url is not None:
        return SyntacticUrlTarget(url=url)

    rails_match = RAILS_REFERENCE_PATTERN.match(cleaned_selection)
    if rails_match is not None:
        return SyntacticRailsRefTarget(
            controller=rails_match.group("controller"),
            action=rails_match.group("action"),
        )

    path_text, line_number = _split_file_target(cleaned_selection)
    return SyntacticFileTarget(path_text=path_text, line_number=line_number)


def resolve_target(
    syntactic: SyntacticTarget,
    *,
    session: ProjectSession,
    backend: SessionBackend,
    terminal_cwd: Path | str | None,
) -> ResolvedTarget | None:
    """Turn a syntactic target into a dispatchable ``ResolvedTarget``.

    ``terminal_cwd`` is the namespace against which a relative file path
    absolutizes. Pass a cwd (e.g. ``hop.focused.selection_base_cwd``)
    when the caller knows the editor's filesystem namespace; pass ``None``
    to keep the path text untouched and let the editor resolve relatives
    against its own cwd (the CLI's case — hop runs on the host but nvim
    runs in the backend).

    For Rails refs, this reads the controller file via ``backend.read_file``
    and looks for ``def <action>`` in it. Returns ``None`` if the file
    is missing or the action isn't defined; the caller decides whether to
    filter (kitten highlighting) or raise (CLI).
    """

    if isinstance(syntactic, SyntacticUrlTarget):
        return ResolvedUrlTarget(url=syntactic.url)

    terminal_directory = Path(terminal_cwd).expanduser().resolve(strict=False) if terminal_cwd is not None else None

    if isinstance(syntactic, SyntacticRailsRefTarget):
        path = rails_controller_path(syntactic, terminal_cwd=terminal_directory)
        # Local import to avoid a config → backends → targets cycle: this
        # module is imported by backends-adjacent code at module load.
        from hop.backends import BackendFileNotFoundError

        try:
            content = backend.read_file(session, path)
        except BackendFileNotFoundError:
            return None
        line_number = rails_action_line(content, syntactic.action)
        if line_number is None:
            return None
        return ResolvedFileTarget(path=path, line_number=line_number)

    return ResolvedFileTarget(
        path=resolve_file_candidate(syntactic.path_text, terminal_cwd=terminal_directory),
        line_number=syntactic.line_number,
    )


def rails_controller_path(ref: SyntacticRailsRefTarget, *, terminal_cwd: Path | None) -> Path:
    return resolve_file_candidate(
        f"app/controllers/{_underscore_constant_path(ref.controller)}.rb", terminal_cwd=terminal_cwd
    )


def rails_action_line(controller_source: str, action: str) -> int | None:
    """The line defining ``action`` in ``controller_source``, if any."""

    # action is parser-constrained to [A-Za-z_][A-Za-z0-9_]*, so the
    # word-boundary suffix \b plus a literal interpolation is safe.
    pattern = re.compile(rf"^\s*def\s+{action}\b")
    for line_number, line_text in enumerate(controller_source.splitlines(), start=1):
        if pattern.match(line_text):
            return line_number
    return None


@dataclass(frozen=True, slots=True)
class VisibleOutputMatch:
    start: int
    end: int
    selection: str


def find_visible_output_targets(text: str) -> list[VisibleOutputMatch]:
    """Every target-shaped token in ``text``, with its span in ``text``."""

    matches: list[VisibleOutputMatch] = []
    for match in VISIBLE_OUTPUT_TARGET_PATTERN.finditer(text):
        group_name = next(name for name in ("url", "rails", "rails_bare", "file") if match.group(name))
        start, end = match.span(group_name)
        selection = _without_row_breaks(match.group(group_name))
        matches.append(VisibleOutputMatch(start=start, end=end, selection=selection))
    return matches


def existing_visible_output_targets(
    text: str,
    paths_exist: Callable[[list[str]], set[str]],
) -> list[VisibleOutputMatch]:
    """The targets in ``text`` worth offering: every URL, plus the file and
    Rails refs ``paths_exist`` confirms."""

    return existing_visible_output_targets_per_text([text], paths_exist)[0]


def existing_visible_output_targets_per_text(
    texts: Sequence[str],
    paths_exist: Callable[[list[str]], set[str]],
) -> list[list[VisibleOutputMatch]]:
    """``existing_visible_output_targets`` for each of ``texts``, with one
    ``paths_exist`` call covering all of them."""

    per_text = [(text, find_visible_output_targets(text)) for text in texts]
    candidate_parts = [
        {m: _candidate_parts(text, m) for m in matches if not _is_url_selection(m.selection)}
        for text, matches in per_text
    ]
    candidates = list(
        dict.fromkeys(part.selection for splits in candidate_parts for parts in splits.values() for part in parts)
    )
    existing: set[str] = paths_exist(candidates) if candidates else set()
    return [_offered(matches, splits, existing) for (_, matches), splits in zip(per_text, candidate_parts, strict=True)]


def _offered(
    matches: list[VisibleOutputMatch],
    candidate_parts: dict[VisibleOutputMatch, list[VisibleOutputMatch]],
    existing: set[str],
) -> list[VisibleOutputMatch]:
    offered: list[VisibleOutputMatch] = []
    for match in matches:
        if match not in candidate_parts:
            offered.append(match)
            continue
        picked: list[VisibleOutputMatch] = []
        for part in candidate_parts[match]:
            if part.selection in existing and all(part.end <= p.start or part.start >= p.end for p in picked):
                picked.append(part)
        offered.extend(sorted(picked, key=lambda p: p.start))
    return offered


def _candidate_parts(text: str, match: VisibleOutputMatch) -> list[VisibleOutputMatch]:
    """Every run of whole colon-separated segments of ``match``, with and
    without trailing periods, longest first.

    Colons and dots are legal in file names (``db-2026-02-02T14:10:07.dump``)
    but also join a path to its line number or to surrounding prose
    (``error:foo.rb``, ``see foo.rb.``), so which run names the file is only
    known once existence is checked.
    """

    colons = [i for i in range(match.start, match.end) if text[i] == ":"]
    starts = [match.start, *(i + 1 for i in colons)]
    ends = [*colons, match.end]
    spans = {
        span
        for first, start in enumerate(starts)
        for end in ends[first:]
        for span in ((start, end), (start, start + len(text[start:end].rstrip("."))))
    }
    parts = [
        VisibleOutputMatch(start=start, end=end, selection=_without_row_breaks(text[start:end]))
        for start, end in spans
        if _NAMES_SOMETHING.search(text, start, end)
    ]
    return sorted(parts, key=lambda p: (p.start - p.end, p.start))


def _without_row_breaks(token: str) -> str:
    return token.replace("\0", "").replace("\r", "").replace("\n", "")


def _is_url_selection(selection: str) -> bool:
    return selection.startswith(("http://", "https://"))


def _normalize_url(selection: str) -> str | None:
    parsed = urlparse(selection)
    if parsed.scheme not in {"http", "https"}:
        return None
    if not parsed.netloc:
        return None
    return selection


def _underscore_constant_path(value: str) -> str:
    return "/".join(_underscore_word(part) for part in value.split("::"))


def _underscore_word(value: str) -> str:
    underscored = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", value)
    underscored = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", underscored)
    return underscored.replace("-", "_").lower()


def _split_file_target(selection: str) -> tuple[str, int | None]:
    traceback_match = _PYTHON_TRACEBACK_LINE_SUFFIX.search(selection)
    if traceback_match is not None:
        return selection[: traceback_match.start()], int(traceback_match.group(1))
    path_text, separator, suffix = selection.rpartition(":")
    if separator and suffix.isdigit() and path_text:
        return path_text, int(suffix)
    return selection, None


def resolve_file_candidate(
    candidate: str,
    *,
    terminal_cwd: Path | None,
) -> Path:
    """Return the path the candidate string represents.

    With ``terminal_cwd`` set, relatives absolutize against that cwd — the
    result is a host- or backend-namespace absolute path, depending on what
    the caller supplied. With ``terminal_cwd=None`` the candidate is kept
    in its normalized-but-not-expanded form (no ``~`` expansion, no cwd
    join) so the editor resolves it against its own cwd.

    Existence is intentionally not checked here — the caller asks the active
    backend (via ``hop.focused.paths_exist``) which of its candidates exist.
    """

    normalized_candidate = _normalize_file_candidate(candidate)
    if terminal_cwd is None:
        return Path(normalized_candidate)
    expanded_candidate = Path(os.path.expanduser(normalized_candidate))
    if expanded_candidate.is_absolute():
        return expanded_candidate.resolve(strict=False)
    return (terminal_cwd / expanded_candidate).resolve(strict=False)


def _normalize_file_candidate(candidate: str) -> str:
    return _strip_git_diff_prefix(candidate)


def _strip_git_diff_prefix(candidate: str) -> str:
    if candidate.startswith("a/") or candidate.startswith("b/"):
        return candidate[2:]
    return candidate
