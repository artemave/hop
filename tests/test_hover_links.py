from __future__ import annotations

import io
import json
import unicodedata
from pathlib import Path

import pytest

from hop import cli
from hop.hover_links import (
    EXISTENCE_TTL_SECONDS,
    MAX_CACHED_PATHS,
    CellRange,
    HoverLink,
    LinkPaint,
    PathExistence,
    PathLookup,
    Row,
    ViewportLinks,
    action_for_clicked_url,
    hop_url,
    line_text,
    logical_line_rows,
    paint_operations,
    parse_hop_url,
    viewport_lines,
)
from hop.session import ProjectSession
from hop.state import CommandBackendRecord, record_session
from hop.window_cwd import WindowCwd


class KittyLikeLine:
    """A row laid out the way kitty's ``Line`` does: a wide character fills
    its cell plus a zero-width continuation cell carrying the same text,
    unused cells read as ``\\0``, and ``width`` fails on them like kitty's."""

    def __init__(self, cells: list[tuple[str, int]], columns: int, *, wraps: bool = False) -> None:
        self.cells = cells + [("\0", 0)] * (columns - len(cells))
        self.wraps = wraps

    def __len__(self) -> int:
        return len(self.cells)

    def __getitem__(self, x: int) -> str:
        return self.cells[x][0]

    def width(self, x: int) -> int:
        text, width = self.cells[x]
        if text == "\0":
            raise SystemError("error return without exception set")
        return width

    def hyperlink_ids(self) -> tuple[int, ...]:
        return (0,) * len(self.cells)

    def last_char_has_wrapped_flag(self) -> bool:
        return self.wraps


def draw(text: str, columns: int = 40, *, soft_wrap: bool = True) -> list[Row]:
    """Wrap ``text`` into rows like kitty: a wide character that doesn't fit
    the row's last cell leaves it empty and starts the next row. Without
    ``soft_wrap`` the rows are broken the way a TUI breaks them itself."""

    rows: list[list[tuple[str, int]]] = [[]]
    for character in text:
        if unicodedata.combining(character):
            previous, width = rows[-1][-1]
            rows[-1][-1] = (previous + character, width)
            continue
        wide = unicodedata.east_asian_width(character) in "WF"
        if len(rows[-1]) + (2 if wide else 1) > columns:
            rows.append([])
        rows[-1].extend([(character, 2), (character, 0)] if wide else [(character, 1)])
    return [
        Row.from_line(KittyLikeLine(cells, columns, wraps=soft_wrap and y < len(rows) - 1))
        for y, cells in enumerate(rows)
    ]


def show(viewport: ViewportLinks, *lines: list[Row], window_cwd: WindowCwd = WindowCwd()) -> None:
    """Show a viewport made of ``lines``, each a logical line's rows."""

    viewport.show(viewport_lines([row for line in lines for row in line]), session_name="demo", window_cwd=window_cwd)


def look_up(existence: PathExistence, viewport: ViewportLinks, existing: set[str]) -> None:
    """Record what a lookup of the viewport's pending candidates finds, the
    way the watcher does once its helper exits."""

    lookup = viewport.pending
    if lookup is not None:
        existence.record(lookup.candidates, set(lookup.candidates) & existing, lookup.session_name, lookup.window_cwd)
    viewport.refresh()


def resolved_links(existing: set[str], rows: list[Row]) -> list[HoverLink]:
    existence = PathExistence()
    viewport = ViewportLinks(existence)
    show(viewport, rows)
    look_up(existence, viewport, existing)
    return viewport.links_for(rows)


# --- line layout -------------------------------------------------------------


def test_line_text_maps_each_character_to_its_cell() -> None:
    text, cells = line_text(draw("a中b e\u0301x", columns=8))

    assert text == "a中b e\u0301x "
    assert cells == [(0, 0), (0, 1), (0, 3), (0, 4), (0, 5), (0, 5), (0, 6), (0, 7)]


def test_line_text_joins_wrapped_rows_across_a_wide_character_that_did_not_fit() -> None:
    rows = draw("abcd中x", columns=5)

    text, cells = line_text(rows)

    assert text == "abcd中x  "
    assert cells[3:6] == [(0, 3), (1, 0), (1, 2)]


def test_logical_line_rows_spans_the_rows_wrapped_onto_the_hovered_one() -> None:
    wrapping_rows = {1, 2}

    def wraps(y: int) -> bool:
        return y in wrapping_rows

    assert logical_line_rows(2, 5, wraps) == range(1, 4)
    assert logical_line_rows(0, 5, wraps) == range(0, 1)
    assert logical_line_rows(4, 5, wraps) == range(4, 5)


def test_viewport_lines_joins_the_rows_of_each_logical_line() -> None:
    rows = draw("abcdefg", columns=4) + draw("xy", columns=4)

    assert viewport_lines(rows) == ["abcdefg ", "xy  "]


def test_a_full_row_continues_onto_a_row_that_does_not_start_blank() -> None:
    full = draw("abcd", columns=4)
    partial = draw("ab", columns=4)
    indented = draw(" xy", columns=4)
    last = draw("xy", columns=4)

    assert viewport_lines(full + last) == ["abcd\nxy  "]
    assert viewport_lines(full + indented + partial + last) == ["abcd", " xy ", "ab  ", "xy  "]


# --- viewport lookup -----------------------------------------------------------


def test_a_shown_viewport_leaves_candidates_of_unknown_existence_pending() -> None:
    viewport = ViewportLinks(PathExistence())
    first = draw("app.rb gone.rb https://example.com")
    second = draw("lib.rb")

    show(viewport, first, second, window_cwd=WindowCwd(process="/work"))

    assert viewport.links_for(first) == [HoverLink("https://example.com", (CellRange(0, 15, 33),))]
    assert viewport.links_for(second) == []
    assert viewport.pending == PathLookup("demo", WindowCwd(process="/work"), ("app.rb", "gone.rb", "lib.rb"))


def test_refresh_links_the_candidates_a_lookup_found() -> None:
    existence = PathExistence()
    viewport = ViewportLinks(existence)
    first = draw("app.rb gone.rb https://example.com")
    second = draw("lib.rb")
    show(viewport, first, second)

    look_up(existence, viewport, {"app.rb", "lib.rb"})

    assert viewport.links_for(first) == [
        HoverLink("app.rb", (CellRange(0, 0, 5),)),
        HoverLink("https://example.com", (CellRange(0, 15, 33),)),
    ]
    assert viewport.links_for(second) == [HoverLink("lib.rb", (CellRange(0, 0, 5),))]
    assert viewport.pending is None


def test_a_viewport_links_what_is_known_and_leaves_only_the_rest_pending() -> None:
    existence = PathExistence()
    existence.record(["a.rb", "b.rb"], {"a.rb"}, "demo", WindowCwd())
    viewport = ViewportLinks(existence)
    rows = draw("a.rb b.rb c.rb")

    show(viewport, rows)

    assert viewport.links_for(rows) == [HoverLink("a.rb", (CellRange(0, 0, 3),))]
    assert viewport.pending == PathLookup("demo", WindowCwd(), ("c.rb",))


def test_link_columns_account_for_wide_characters() -> None:
    assert resolved_links({"app.rb:3"}, draw("失败 app.rb:3")) == [HoverLink("app.rb:3", (CellRange(0, 5, 12),))]


def test_a_link_ending_in_a_wide_character_covers_both_of_its_cells() -> None:
    assert resolved_links(set(), draw("https://example.com/中")) == [
        HoverLink("https://example.com/中", (CellRange(0, 0, 21),)),
    ]


def test_a_soft_wrapped_target_links_a_range_on_each_row() -> None:
    assert resolved_links({"app/models/user.rb:3"}, draw("see app/models/user.rb:3 ok", columns=10)) == [
        HoverLink("app/models/user.rb:3", (CellRange(0, 4, 9), CellRange(1, 0, 9), CellRange(2, 0, 3))),
    ]


def test_a_url_carries_across_a_line_break_at_the_last_column() -> None:
    url = "https://example.com/abc"

    assert resolved_links(set(), draw(f"{url} ok", columns=10, soft_wrap=False)) == [
        HoverLink(url, (CellRange(0, 0, 9), CellRange(1, 0, 9), CellRange(2, 0, 2))),
    ]


def test_a_file_path_stops_at_a_line_break_at_the_last_column() -> None:
    rows = draw("app.rb", columns=6, soft_wrap=False) + draw("lib.rb", columns=6, soft_wrap=False)

    assert resolved_links({"app.rb", "lib.rb", "app.rblib.rb"}, rows) == [
        HoverLink("app.rb", (CellRange(0, 0, 5),)),
        HoverLink("lib.rb", (CellRange(1, 0, 5),)),
    ]


def test_showing_an_unchanged_viewport_again_leaves_it_to_refresh() -> None:
    existence = PathExistence()
    viewport = ViewportLinks(existence)
    rows = draw("a.rb")
    show(viewport, rows)
    existence.record(["a.rb"], {"a.rb"}, "demo", WindowCwd())

    show(viewport, rows)
    assert viewport.links_for(rows) == []

    viewport.refresh()
    assert viewport.links_for(rows) == [HoverLink("a.rb", (CellRange(0, 0, 3),))]


def test_the_same_viewport_is_pending_again_for_another_cwd() -> None:
    existence = PathExistence()
    viewport = ViewportLinks(existence)
    show(viewport, draw("app.rb"), window_cwd=WindowCwd(process="/a"))
    look_up(existence, viewport, set())

    show(viewport, draw("app.rb"), window_cwd=WindowCwd(process="/b"))

    assert viewport.pending == PathLookup("demo", WindowCwd(process="/b"), ("app.rb",))


# --- path existence ------------------------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_existence_tells_known_paths_from_unknown_ones() -> None:
    existence = PathExistence()
    existence.record(["a.rb", "b.rb"], {"a.rb"}, "demo", WindowCwd())

    assert existence.known(["a.rb", "b.rb", "c.rb"], "demo", WindowCwd()) == ({"a.rb"}, ["c.rb"])


def test_existence_is_remembered_per_session_and_cwd() -> None:
    existence = PathExistence()
    existence.record(["a.rb"], {"a.rb"}, "demo", WindowCwd(process="/a"))

    assert existence.known(["a.rb"], "demo", WindowCwd(process="/a", reported="/a/sub")) == (set(), ["a.rb"])
    assert existence.known(["a.rb"], "other", WindowCwd(process="/a")) == (set(), ["a.rb"])


def test_existence_is_unknown_again_once_it_expires() -> None:
    clock = Clock()
    existence = PathExistence(clock=clock)
    existence.record(["a.rb"], set(), "demo", WindowCwd())

    clock.now = EXISTENCE_TTL_SECONDS - 1
    assert existence.known(["a.rb"], "demo", WindowCwd()) == (set(), [])

    clock.now = EXISTENCE_TTL_SECONDS
    assert existence.known(["a.rb"], "demo", WindowCwd()) == (set(), ["a.rb"])


def test_existence_starts_over_once_full() -> None:
    existence = PathExistence()
    existence.record([f"file-{index}" for index in range(MAX_CACHED_PATHS)], set(), "demo", WindowCwd())

    existence.record(["one-more"], set(), "demo", WindowCwd())

    assert existence.known(["file-0", "one-more"], "demo", WindowCwd()) == (set(), ["file-0"])


# --- the lookup helper -----------------------------------------------------------


def _record_demo_session(tmp_path: Path, backend: CommandBackendRecord | None = None) -> Path:
    project = tmp_path / "demo"
    project.mkdir()
    record_session(ProjectSession(session_root=project, session_name="demo", workspace_name="s:demo"), backend=backend)
    return project


def test_hop_paths_exist_writes_the_candidates_that_exist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _record_demo_session(tmp_path)
    (project / "app.rb").write_text("")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(["app.rb", "gone.rb"])))
    write_path = tmp_path / "found.json"

    assert cli.main(["__paths-exist", "demo", WindowCwd(process=str(project)).as_kitten_arg(), str(write_path)]) == 0

    assert json.loads(write_path.read_text()) == ["app.rb"]


def test_hop_paths_exist_fails_when_the_backend_lookup_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    broken = CommandBackendRecord(name="broken", interactive_prefix="false", noninteractive_prefix="false")
    project = _record_demo_session(tmp_path, broken)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(["app.rb"])))
    write_path = tmp_path / "found.json"

    assert cli.main(["__paths-exist", "demo", WindowCwd(process=str(project)).as_kitten_arg(), str(write_path)]) == 1

    assert "paths_exist failed" in capsys.readouterr().err
    assert not write_path.exists()


# --- painting -----------------------------------------------------------------

LINK = HoverLink("app.rb", (CellRange(0, 2, 4), CellRange(1, 0, 1)))


def rows_with_ids(ids: list[list[int]]) -> list[Row]:
    return [Row(cells=(("x", 1),) * len(row_ids), hyperlink_ids=tuple(row_ids)) for row_ids in ids]


def test_paint_links_every_range_of_an_unlinked_target() -> None:
    rows = rows_with_ids([[0] * 6, [0] * 6])

    assert paint_operations([LINK], rows, lambda _hid: None) == [
        LinkPaint(0, 2, 4, LINK.url),
        LinkPaint(1, 0, 1, LINK.url),
    ]


def test_paint_leaves_a_target_that_already_carries_its_link() -> None:
    rows = rows_with_ids([[0, 0, 7, 7, 7, 0], [7, 7, 0, 0, 0, 0]])

    assert paint_operations([LINK], rows, {7: LINK.url}.get) == []


def test_paint_clears_the_whole_of_any_link_overlapping_a_target() -> None:
    rows = rows_with_ids([[0, 0, 0, 0, 5, 5], [5, 5, 5, 0, 9, 9]])

    assert paint_operations([LINK], rows, {5: "https://program.example/osc8"}.get) == [
        LinkPaint(0, 4, 5, None),
        LinkPaint(1, 0, 2, None),
        LinkPaint(0, 2, 4, LINK.url),
        LinkPaint(1, 0, 1, LINK.url),
    ]


def test_paint_repaints_a_target_covered_only_partly_by_its_own_link() -> None:
    rows = rows_with_ids([[0, 0, 7, 7, 0, 0], [0] * 6])

    assert paint_operations([LINK], rows, {7: LINK.url}.get) == [
        LinkPaint(0, 2, 3, None),
        LinkPaint(0, 2, 4, LINK.url),
        LinkPaint(1, 0, 1, LINK.url),
    ]


# --- hop:// URLs ---------------------------------------------------------------


def test_hop_url_round_trips_through_parse_hop_url() -> None:
    url = hop_url("open", "Processing UsersController#index")

    assert url == "hop://open/Processing%20UsersController%23index"
    assert parse_hop_url(url) == ("open", "Processing UsersController#index")


def test_hop_url_keeps_paths_readable() -> None:
    assert LINK.url == "hop://open/app.rb"
    assert hop_url("open", "/abs/app.rb:3") == "hop://open//abs/app.rb:3"
    assert parse_hop_url("hop://open//abs/app.rb:3") == ("open", "/abs/app.rb:3")


def test_parse_hop_url_ignores_other_links() -> None:
    assert parse_hop_url("https://example.com") is None


def test_a_clicked_hop_url_runs_its_action() -> None:
    assert action_for_clicked_url("hop://open/app.rb:3") == ("open", "app.rb:3")


def test_a_clicked_plain_web_url_opens_through_hop() -> None:
    assert action_for_clicked_url("http://0.0.0.0:3000") == ("open", "http://0.0.0.0:3000")
    assert action_for_clicked_url("https://example.com/a?b=1#c") == ("open", "https://example.com/a?b=1#c")


def test_other_clicked_urls_are_left_to_kitty() -> None:
    assert action_for_clicked_url("file:///etc/hosts") is None
    assert action_for_clicked_url("mailto:me@example.com") is None
