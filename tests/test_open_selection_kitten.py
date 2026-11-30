import logging
from pathlib import Path
from typing import Iterator

import pytest

from hop.kitten.dispatch import LOGGER_NAME, dispatch_selected_match
from hop.kitten.hints import main
from hop.kitty import session_socket_address
from hop.session import resolve_project_session
from hop.state import CommandBackendRecord, record_session
from hop.window_cwd import WindowCwd


@pytest.fixture(autouse=True)
def _isolate_kitten_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:  # pyright: ignore[reportUnusedFunction]
    """``handle_result`` configures the kitten's logger for the life of the
    process: a file handler under ``$XDG_RUNTIME_DIR`` and ``propagate =
    False``. Point the file at ``tmp_path`` and undo both afterwards, so the
    real log stays clean and later tests' ``caplog`` still sees the records."""

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    log = logging.getLogger(LOGGER_NAME)
    handlers, level, propagate = list(log.handlers), log.level, log.propagate
    yield
    for handler in log.handlers:
        if handler not in handlers:
            handler.close()
    log.handlers[:] = handlers
    log.setLevel(level)
    log.propagate = propagate


def _mark(text: str, session_root: Path, window_cwd: WindowCwd | None = None) -> list[dict[str, object]]:
    """Run ``mark`` the way the open-selection kitten launches it: against a
    recorded host-backend session, with the window's cwd as an extra arg."""

    session = resolve_project_session(session_root)
    record_session(session, backend=CommandBackendRecord(name="host", interactive_prefix="", noninteractive_prefix=""))
    cwd = window_cwd or WindowCwd(process=str(session_root))
    return list(main.mark(text, None, _mark_factory, [session.session_name, cwd.as_kitten_arg()], None))


def test_mark_finds_supported_visible_output_targets(tmp_path: Path) -> None:
    (tmp_path / "app" / "models").mkdir(parents=True)
    (tmp_path / "app" / "models" / "user.rb").write_text("")
    (tmp_path / "app" / "controllers").mkdir(parents=True)
    (tmp_path / "app" / "controllers" / "users_controller.rb").write_text(
        "class UsersController < ApplicationController\n  def index\n  end\nend\n"
    )

    text = "See app/models/user.rb:12 and https://example.com and Processing UsersController#index"
    matches = _mark(text, tmp_path)

    assert [match["text"] for match in matches] == [
        "app/models/user.rb:12",
        "https://example.com",
        "Processing UsersController#index",
    ]


def test_mark_skips_file_shaped_tokens_that_do_not_exist(tmp_path: Path) -> None:
    (tmp_path / "bun.lock").write_text("")
    (tmp_path / "package.json").write_text("{}")

    text = "via w1.3.13 v1.3.13 bun.lock package.json https://example.com"
    matches = _mark(text, tmp_path)

    assert [match["text"] for match in matches] == [
        "bun.lock",
        "package.json",
        "https://example.com",
    ]
    assert [match["index"] for match in matches] == [0, 1, 2]


def test_mark_finds_bare_directories_and_extensionless_files(tmp_path: Path) -> None:
    (tmp_path / "app").mkdir()
    (tmp_path / "Gemfile").write_text("")
    (tmp_path / ".gitignore").write_text("")

    # Mimic an `ls` output line.
    text = "app Gemfile .gitignore Rakefile-missing"
    matches = _mark(text, tmp_path)

    assert [match["text"] for match in matches] == ["app", "Gemfile", ".gitignore"]


def test_mark_unwraps_function_call_around_file_path(tmp_path: Path) -> None:
    (tmp_path / "foo.js").write_text("")

    text = "require(foo.js)"
    matches = _mark(text, tmp_path)

    assert len(matches) == 1
    assert matches[0]["text"] == "foo.js"
    assert text[matches[0]["start"] : matches[0]["end"]] == "foo.js"


class StubBoss:
    def __init__(self, *, listening_on: str) -> None:
        self.listening_on = listening_on


def test_mark_resolves_against_the_reported_cwd(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "app.rb").write_text("")
    (tmp_path / "root.rb").write_text("")

    matches = _mark("app.rb root.rb", tmp_path, WindowCwd(process=str(tmp_path), reported=str(tmp_path / "sub")))

    assert [match["text"] for match in matches] == ["app.rb"]


def test_handle_result_dispatches_each_match_with_the_marked_cwd_and_listen_on_from_boss() -> None:
    dispatched: list[tuple[str, WindowCwd, str | None]] = []

    def stub_dispatch(selection: str, *, window_cwd: WindowCwd, listen_on: str | None, boss: object) -> None:
        dispatched.append((selection, window_cwd, listen_on))

    cwd = WindowCwd(process="/work/demo", reported="/workspace/src")
    original_dispatch = main.dispatch_selected_match
    main.dispatch_selected_match = stub_dispatch
    try:
        main.handle_result(
            None,
            {"match": ["app/models/user.rb:12", "", "https://example.com"]},
            41,
            StubBoss(listening_on="unix:@hop-demo"),
            ["demo", cwd.as_kitten_arg()],
            None,
        )
    finally:
        main.dispatch_selected_match = original_dispatch

    assert dispatched == [
        ("app/models/user.rb:12", cwd, "unix:@hop-demo"),
        ("https://example.com", cwd, "unix:@hop-demo"),
    ]


def test_handle_result_passes_none_listen_on_when_boss_lacks_socket() -> None:
    dispatched: list[tuple[str, WindowCwd, str | None]] = []

    def stub_dispatch(selection: str, *, window_cwd: WindowCwd, listen_on: str | None, boss: object) -> None:
        dispatched.append((selection, window_cwd, listen_on))

    original_dispatch = main.dispatch_selected_match
    main.dispatch_selected_match = stub_dispatch
    try:
        main.handle_result(
            None,
            {"match": ["app/models/user.rb:12"]},
            41,
            StubBoss(listening_on=""),
            ["demo", WindowCwd(process="/work").as_kitten_arg()],
            None,
        )
    finally:
        main.dispatch_selected_match = original_dispatch

    assert dispatched == [("app/models/user.rb:12", WindowCwd(process="/work"), None)]


class ErrorRecordingBoss:
    def __init__(self) -> None:
        self.errors: list[tuple[str, str]] = []

    def show_error(self, title: str, msg: str) -> None:
        self.errors.append((title, msg))


@pytest.mark.parametrize(
    ("host_translate", "expected_error"),
    [
        ("echo 'no such container' >&2; exit 1", "host_translate failed for 'demo': no such container"),
        ("true", "host_translate returned empty output for 'demo'"),
    ],
)
def test_dispatch_shows_translate_failure_in_kitty(tmp_path: Path, host_translate: str, expected_error: str) -> None:
    session_root = tmp_path / "demo"
    session_root.mkdir()
    record_session(
        resolve_project_session(session_root),
        backend=CommandBackendRecord(
            name="devcontainer",
            interactive_prefix="",
            noninteractive_prefix="",
            host_translate_command=(host_translate,),
        ),
    )
    boss = ErrorRecordingBoss()

    dispatch_selected_match(
        "http://localhost:3000/",
        window_cwd=WindowCwd(process=str(session_root)),
        listen_on=session_socket_address("demo"),
        boss=boss,
    )

    assert boss.errors == [("hop", f"backend 'devcontainer' {expected_error}")]


def _mark_factory(index: int, start: int, end: int, text: str, groupdict: dict[str, object]) -> dict[str, object]:
    return {
        "index": index,
        "start": start,
        "end": end,
        "text": text,
        "groupdict": groupdict,
    }
