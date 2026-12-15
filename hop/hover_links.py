"""Hover links: the hints kitten's targets, as hyperlinks under the mouse.

The kitty watcher at ``hop/kitten/hover_links/main.py`` shows each window's
viewport to a ``ViewportLinks`` whenever its text changes, and paints the
hovered logical line (the hovered row plus the rows soft-wrapped onto it)
from what that lookup found.
"""

from __future__ import annotations

import json
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol, Sequence
from urllib.parse import quote, unquote

from hop.errors import HopError
from hop.focused import session_paths_exist
from hop.targets import VisibleOutputMatch, existing_visible_output_targets_per_text
from hop.window_cwd import WindowCwd

HOP_URL_PREFIX = "hop://"
OPEN_ACTION = "open"
MAX_CACHED_PATHS = 8192
EXISTENCE_TTL_SECONDS = 30.0


class KittyLine(Protocol):
    """The slice of kitty's ``Line`` a hover lookup reads."""

    def __len__(self) -> int: ...

    def __getitem__(self, x: int) -> str: ...

    def width(self, x: int) -> int: ...

    def hyperlink_ids(self) -> tuple[int, ...]: ...

    def last_char_has_wrapped_flag(self) -> bool: ...


@dataclass(frozen=True, slots=True)
class Row:
    """A snapshot of one screen row.

    ``screen.visual_line(y)`` hands out one shared ``Line`` that the next
    call overwrites, so a multi-row line has to be copied row by row.
    ``cells`` holds each cell's ``(text, width)``: a wide character's
    continuation cell carries the same text with width 0, and an empty
    cell is ``("\\0", 0)``. ``wraps`` tells whether the row soft-wraps onto
    the next.
    """

    cells: tuple[tuple[str, int], ...]
    hyperlink_ids: tuple[int, ...]
    wraps: bool = False

    @classmethod
    def from_line(cls, line: KittyLine) -> Row:
        cells: list[tuple[str, int]] = []
        for x in range(len(line)):
            text = line[x]
            # kitty's ``Line.width`` fails with a SystemError on an empty cell.
            cells.append((text, 0 if text == "\0" else line.width(x)))
        return cls(cells=tuple(cells), hyperlink_ids=line.hyperlink_ids(), wraps=line.last_char_has_wrapped_flag())


def hop_url(action: str, argument: str) -> str:
    return f"{HOP_URL_PREFIX}{action}/{quote(argument, safe='/:')}"


def parse_hop_url(url: str) -> tuple[str, str] | None:
    """``(action, argument)`` of a ``hop://<action>/<argument>`` URL."""

    if not url.startswith(HOP_URL_PREFIX):
        return None
    action, _, argument = url.removeprefix(HOP_URL_PREFIX).partition("/")
    return action, unquote(argument)


def action_for_clicked_url(url: str) -> tuple[str, str] | None:
    """What a click on ``url`` in a hop session should do, or ``None`` to
    leave it to kitty.

    A plain ``http(s)`` URL opens through hop too: kitty detects URLs in the
    text itself, so a click that lands before the hovered line's lookup has
    painted its ``hop://`` link — or on a program's own OSC 8 link — still
    reaches the session browser with the backend's localhost translation.
    """

    if url.startswith(("http://", "https://")):
        return OPEN_ACTION, url
    return parse_hop_url(url)


@dataclass(frozen=True, slots=True)
class CellRange:
    row: int
    first_column: int
    last_column: int


@dataclass(frozen=True, slots=True)
class HoverLink:
    selection: str
    ranges: tuple[CellRange, ...]

    @property
    def url(self) -> str:
        return hop_url(OPEN_ACTION, self.selection)


@dataclass(frozen=True, slots=True)
class LinkPaint:
    """One ``screen.set_hyperlink_for_range`` call; ``url=None`` clears."""

    row: int
    first_column: int
    last_column: int
    url: str | None


def logical_line_rows(row: int, row_count: int, joins: Callable[[int], bool]) -> range:
    """The visible rows forming the logical line that ``row`` is part of;
    ``joins(y)`` tells whether row ``y`` continues onto the next."""

    top = row
    while top > 0 and joins(top - 1):
        top -= 1
    bottom = row
    while bottom < row_count - 1 and joins(bottom):
        bottom += 1
    return range(top, bottom + 1)


def rows_join(upper: Row, lower: Row) -> bool:
    """Whether ``lower`` continues the logical line ``upper`` is part of.

    Besides a soft wrap, that's a full row followed by one that doesn't
    start blank: TUIs break long lines themselves, and kitty's own URL
    detection carries a URL across such a break too.
    """

    return upper.wraps or (upper.cells[-1][0] not in _BLANK_CELLS and lower.cells[0][0] not in _BLANK_CELLS)


_BLANK_CELLS = ("\0", " ")


def line_text(rows: Sequence[Row]) -> tuple[str, list[tuple[int, int]]]:
    """The logical line's text and, per character, its ``(row, column)`` cell.

    ``str(line)`` can't be used: it drops the continuation cells of wide
    characters, so its offsets drift from cell columns after the first CJK
    character or emoji. A soft-wrapped row can end in empty cells (a wide
    character that didn't fit moves to the next row); those are skipped so
    a token split there still reads as one. A row that joins the next
    without a soft wrap ends in ``\\n``, as in the hints kitten's text, which
    a URL reads across and a file path stops at.
    """

    characters: list[str] = []
    cells: list[tuple[int, int]] = []
    for row_index, row in enumerate(rows):
        continued = row_index < len(rows) - 1
        end = len(row.cells)
        if continued and row.wraps:
            while end and row.cells[end - 1][0] == "\0":
                end -= 1
        for x, (text, width) in enumerate(row.cells[:end]):
            if text == "\0":
                characters.append(" ")
                cells.append((row_index, x))
            elif width:
                characters.extend(text)
                cells.extend([(row_index, x)] * len(text))
        if continued and not row.wraps:
            characters.append("\n")
            cells.append((row_index, end - 1))
    return "".join(characters), cells


def paint_operations(
    links: Sequence[HoverLink],
    rows: Sequence[Row],
    url_for_id: Callable[[int], str | None],
) -> list[LinkPaint]:
    """What to paint so each link covers its cells, and nothing overlaps it.

    A link already painted exactly is left alone, so repeated mouse moves
    don't redraw. Any other link touching a link's cells — a stale paint or
    the program's own OSC 8 link — is cleared across the whole logical line
    first, so no fragment of it survives next to ours.
    """

    ids = [list(row.hyperlink_ids) for row in rows]
    paints: list[LinkPaint] = []
    for link in links:
        covered = [ids[r.row][x] for r in link.ranges for x in range(r.first_column, r.last_column + 1)]
        if covered[0] and all(hid == covered[0] for hid in covered) and url_for_id(covered[0]) == link.url:
            continue
        for foreign_id in {hid for hid in covered if hid}:
            paints.extend(_clear_id(ids, foreign_id))
        for r in link.ranges:
            paints.append(LinkPaint(r.row, r.first_column, r.last_column, link.url))
    return paints


def _clear_id(ids: list[list[int]], hyperlink_id: int) -> list[LinkPaint]:
    paints: list[LinkPaint] = []
    for row, row_ids in enumerate(ids):
        x = 0
        while x < len(row_ids):
            if row_ids[x] != hyperlink_id:
                x += 1
                continue
            start = x
            while x < len(row_ids) and row_ids[x] == hyperlink_id:
                row_ids[x] = 0
                x += 1
            paints.append(LinkPaint(row, start, x - 1, None))
    return paints


_PathKey = tuple[str, WindowCwd, str]


class PathExistence:
    """Which candidates exist, remembered per path across every window.

    A scrolled or redrawn viewport mostly repeats candidates it has already
    shown, so only the unseen (or expired) ones need a lookup.
    """

    def __init__(
        self,
        *,
        ttl: float = EXISTENCE_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl = ttl
        self._clock = clock
        self._known: dict[_PathKey, tuple[bool, float]] = {}

    def known(self, candidates: Sequence[str], session_name: str, window_cwd: WindowCwd) -> tuple[set[str], list[str]]:
        """The ``candidates`` known to exist, and those not known either way."""

        now = self._clock()
        existing: set[str] = set()
        unknown: list[str] = []
        for candidate in candidates:
            entry = self._known.get((session_name, window_cwd, candidate))
            if entry is None or now - entry[1] >= self._ttl:
                unknown.append(candidate)
            elif entry[0]:
                existing.add(candidate)
        return existing, unknown

    def record(self, candidates: Sequence[str], found: set[str], session_name: str, window_cwd: WindowCwd) -> None:
        now = self._clock()
        if len(self._known) + len(candidates) > MAX_CACHED_PATHS:
            self._known.clear()
        for candidate in candidates:
            self._known[(session_name, window_cwd, candidate)] = (candidate in found, now)


@dataclass(frozen=True, slots=True)
class PathLookup:
    session_name: str
    window_cwd: WindowCwd
    candidates: tuple[str, ...]


_ViewportKey = tuple[str, WindowCwd, tuple[str, ...]]


class ViewportLinks:
    """One window's visible targets.

    ``show`` hands over the viewport's logical lines whenever they may have
    changed. A candidate whose existence isn't known yet stays unlinked and
    is left in ``pending``; once a lookup has recorded it, ``refresh`` links
    it.
    """

    def __init__(self, existence: PathExistence) -> None:
        self._existence = existence
        self._shown: _ViewportKey | None = None
        self._resolved: dict[str, list[VisibleOutputMatch]] = {}
        self.pending: PathLookup | None = None

    def show(self, lines: Sequence[str], *, session_name: str, window_cwd: WindowCwd) -> None:
        key = (session_name, window_cwd, tuple(lines))
        if key == self._shown:
            return
        self._shown = key
        self._resolve(key)

    def refresh(self) -> None:
        if self.pending is not None:
            assert self._shown is not None
            self._resolve(self._shown)

    def links_for(self, rows: Sequence[Row]) -> list[HoverLink]:
        """The links of a logical line of the shown viewport.

        ``rows`` are the logical line's visible rows; each link's ranges
        index into them.
        """

        text, cells = line_text(rows)
        return [
            HoverLink(selection=match.selection, ranges=_cell_ranges(rows, cells[match.start : match.end]))
            for match in self._resolved[text]
        ]

    def _resolve(self, key: _ViewportKey) -> None:
        session_name, window_cwd, lines = key
        unknown: list[str] = []

        def known_to_exist(candidates: list[str]) -> set[str]:
            existing, missing = self._existence.known(candidates, session_name, window_cwd)
            unknown.extend(missing)
            return existing

        per_line = existing_visible_output_targets_per_text(lines, known_to_exist)
        self._resolved = dict(zip(lines, per_line, strict=True))
        self.pending = PathLookup(session_name, window_cwd, tuple(unknown)) if unknown else None


def run_paths_exist_helper(*, session_name: str, window_cwd: str, write_path: str) -> int:
    """Write the JSON list of which candidates, a JSON list on stdin, exist
    in the session, resolved from the window cwd ``WindowCwd.as_kitten_arg``
    encoded. Exits ``1`` when the backend lookup fails."""

    candidates: list[str] = json.load(sys.stdin)
    try:
        found = session_paths_exist(
            candidates, session_name=session_name, window_cwd=WindowCwd.from_kitten_arg(window_cwd)
        )
    except HopError as error:
        print(f"hop hover links: {error}", file=sys.stderr)
        return 1
    Path(write_path).write_text(json.dumps(sorted(found)), encoding="utf-8")
    return 0


def viewport_lines(rows: Sequence[Row]) -> list[str]:
    """The text of each logical line in ``rows``."""

    lines: list[str] = []
    top = 0
    for y in range(len(rows)):
        if y == len(rows) - 1 or not rows_join(rows[y], rows[y + 1]):
            lines.append(line_text(rows[top : y + 1])[0])
            top = y + 1
    return lines


def _cell_ranges(rows: Sequence[Row], cells: list[tuple[int, int]]) -> tuple[CellRange, ...]:
    ranges: list[CellRange] = []
    for row in sorted({row for row, _ in cells}):
        columns = [x for r, x in cells if r == row]
        last = max(columns)
        ranges.append(CellRange(row, min(columns), last + rows[row].cells[last][1] - 1))
    return tuple(ranges)
