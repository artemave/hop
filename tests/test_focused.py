"""Tests for ``hop.focused`` — the kittens' session lookups.

These tests inject fake sway/sessions/backend loaders so the functions run
deterministically without a live sway socket or running session.
"""

from __future__ import annotations

from pathlib import Path
from typing import Sequence

from hop.focused import FilePreview, ImagePreview, session_file_preview, session_paths_exist
from hop.pdf import first_page_png
from hop.session import ProjectSession
from hop.state import CommandBackendRecord, SessionState
from hop.window_cwd import WindowCwd

_HOST_RECORD = CommandBackendRecord(name="host", interactive_prefix="", noninteractive_prefix="")


class _FakeBackend:
    """Minimal ``SessionBackend`` for tests — only ``paths_exist`` and
    ``read_files`` are meaningful; the rest are stubs satisfying the Protocol
    so pyright is happy. ``files`` maps a path to its content for
    ``read_files``; paths in ``existing`` are reported by ``paths_exist``."""

    def __init__(self, existing: set[Path] | None = None, files: dict[Path, str] | None = None) -> None:
        self.existing = existing or set()
        self.files: dict[Path, str] = files or {}
        self.calls: list[Sequence[Path]] = []
        self.read_calls: list[tuple[Path, ...]] = []

    @property
    def interactive_prefix(self) -> str:
        return ""

    @property
    def integration_shell(self) -> str:
        return ""

    @property
    def prepare_command(self) -> tuple[str, ...] | None:
        return None

    @property
    def teardown_command(self) -> tuple[str, ...] | None:
        return None

    def prepare(self, session: ProjectSession) -> None:
        del session

    def wrap(self, command: str, session: ProjectSession) -> Sequence[str]:
        del command, session
        return ()

    def compose(self, command: str) -> Sequence[str]:
        return ("sh", "-c", command)

    def lifecycle_argv(self, step: str, session: ProjectSession) -> tuple[str, ...]:
        del session
        return ("sh", "-c", step)

    def inline(self, command: str, session: ProjectSession) -> str:
        del session
        return command

    def translate_localhost_url(self, session: ProjectSession, url: str) -> str:
        del session
        return url

    def paths_exist(self, session: ProjectSession, paths: Sequence[Path]) -> set[Path]:
        del session
        self.calls.append(tuple(paths))
        return {p for p in paths if p in self.existing}

    def read_file(self, session: ProjectSession, path: Path) -> str:
        raise AssertionError(f"unexpected read_file of {path}")

    def read_files(self, session: ProjectSession, paths: Sequence[Path]) -> dict[Path, str]:
        del session
        self.read_calls.append(tuple(paths))
        return {p: self.files[p] for p in paths if p in self.files}

    def write_file(self, session: ProjectSession, path: Path, data: bytes) -> None:
        del session, path, data

    def is_binary_file(self, session: ProjectSession, path: Path) -> bool:
        del session, path
        return False

    def read_preview_file(self, session: ProjectSession, path: Path, *, max_image_bytes: int) -> str | bytes | None:
        raise AssertionError(f"unexpected read_preview_file of {path}")

    def materialize_on_host(self, session: ProjectSession, path: Path) -> Path:
        del session
        return path

    def teardown(self, session: ProjectSession) -> None:
        del session


def _state(name: str, session_root: Path) -> SessionState:
    return SessionState(name=name, session_root=session_root, backend=_HOST_RECORD)


# --- focused_session_and_backend --------------------------------------------


def test_focused_session_and_backend_returns_session_and_backend(tmp_path: Path) -> None:
    from hop.focused import focused_session_and_backend

    fake_backend = _FakeBackend()
    session_root = (tmp_path / "demo").resolve()

    result = focused_session_and_backend(
        focused_workspace=lambda: "s:demo",
        sessions_loader=lambda: {"demo": _state("demo", session_root)},
        backend_loader=lambda _state: fake_backend,
    )

    assert result is not None
    session, backend = result
    assert session.session_name == "demo"
    assert session.session_root == session_root
    assert backend is fake_backend


def test_focused_session_and_backend_none_outside_hop_session() -> None:
    from hop.focused import focused_session_and_backend

    assert (
        focused_session_and_backend(
            focused_workspace=lambda: "scratch",
            sessions_loader=lambda: {},
            backend_loader=lambda _state: None,
        )
        is None
    )


def test_focused_session_and_backend_none_when_backend_unresolvable(tmp_path: Path) -> None:
    from hop.focused import focused_session_and_backend

    assert (
        focused_session_and_backend(
            focused_workspace=lambda: "s:demo",
            sessions_loader=lambda: {"demo": _state("demo", tmp_path)},
            backend_loader=lambda _state: None,
        )
        is None
    )


def test_focused_session_and_backend_none_when_session_state_missing() -> None:
    from hop.focused import focused_session_and_backend

    assert focused_session_and_backend(focused_workspace=lambda: "s:unknown", sessions_loader=lambda: {}) is None


def test_focused_session_and_backend_none_when_sway_raises() -> None:
    from hop.focused import focused_session_and_backend

    def raise_sway() -> str:
        raise OSError("sway socket gone")

    assert focused_session_and_backend(focused_workspace=raise_sway, sessions_loader=lambda: {}) is None


def test_focused_session_and_backend_asks_the_real_sway_by_default() -> None:
    """Without an injected ``focused_workspace`` it probes sway: with no
    recorded sessions the answer is ``None`` whatever is focused, or whether
    sway is reachable at all."""
    from hop.focused import focused_session_and_backend

    assert focused_session_and_backend(sessions_loader=lambda: {}) is None


# --- session_paths_exist -----------------------------------------------------


def test_session_paths_exist_resolves_relatives_against_process_cwd_on_host(tmp_path: Path) -> None:
    session_root = (tmp_path / "demo").resolve()
    fake_backend = _FakeBackend(existing={session_root / "src" / "app.rb"})

    result = session_paths_exist(
        ["app.rb", "missing.rb"],
        session_name="demo",
        window_cwd=WindowCwd(process=str(session_root / "src")),
        sessions_loader=lambda: {"demo": _state("demo", session_root)},
        backend_loader=lambda _state: fake_backend,
    )

    assert result == {"app.rb"}


def test_session_paths_exist_prefers_backend_workspace_path_over_process_cwd(tmp_path: Path) -> None:
    fake_backend = _FakeBackend(existing={Path("/workspace/app.rb")})
    state = SessionState(
        name="demo",
        session_root=tmp_path,
        backend=CommandBackendRecord(
            name="devcontainer",
            interactive_prefix="podman exec -it dev",
            noninteractive_prefix="podman exec dev",
            workspace_path="/workspace",
        ),
    )

    result = session_paths_exist(
        ["app.rb"],
        session_name="demo",
        window_cwd=WindowCwd(process=str(tmp_path)),
        sessions_loader=lambda: {"demo": state},
        backend_loader=lambda _state: fake_backend,
    )

    assert result == {"app.rb"}


def test_session_paths_exist_prefers_reported_cwd_over_backend_workspace_path(tmp_path: Path) -> None:
    fake_backend = _FakeBackend(existing={Path("/workspace/sub/app.rb")})
    state = SessionState(
        name="demo",
        session_root=tmp_path,
        backend=CommandBackendRecord(
            name="devcontainer",
            interactive_prefix="podman exec -it dev",
            noninteractive_prefix="podman exec dev",
            workspace_path="/workspace",
        ),
    )

    result = session_paths_exist(
        ["app.rb"],
        session_name="demo",
        window_cwd=WindowCwd(process=str(tmp_path), reported="/workspace/sub"),
        sessions_loader=lambda: {"demo": state},
        backend_loader=lambda _state: fake_backend,
    )

    assert result == {"app.rb"}


def test_session_paths_exist_falls_back_to_session_root_without_window_cwd(tmp_path: Path) -> None:
    session_root = tmp_path.resolve()
    fake_backend = _FakeBackend(existing={session_root / "app.rb"})

    result = session_paths_exist(
        ["app.rb"],
        session_name="demo",
        window_cwd=WindowCwd(),
        sessions_loader=lambda: {"demo": _state("demo", session_root)},
        backend_loader=lambda _state: fake_backend,
    )

    assert result == {"app.rb"}


def test_session_paths_exist_returns_input_strings_not_resolved_paths(tmp_path: Path) -> None:
    session_root = (tmp_path / "demo").resolve()
    fake_backend = _FakeBackend(existing={session_root / "app/foo.rb"})

    result = session_paths_exist(
        ["../app/foo.rb"],
        session_name="demo",
        window_cwd=WindowCwd(process=str(session_root / "src")),
        sessions_loader=lambda: {"demo": _state("demo", session_root)},
        backend_loader=lambda _state: fake_backend,
    )

    assert result == {"../app/foo.rb"}


def test_session_paths_exist_keeps_rails_references_whose_controller_defines_the_action(tmp_path: Path) -> None:
    session_root = tmp_path.resolve()
    controller = session_root / "app/controllers/users_controller.rb"
    fake_backend = _FakeBackend(
        files={controller: "class UsersController < ApplicationController\n  def index\n  end\nend\n"}
    )

    result = session_paths_exist(
        ["Processing UsersController#index", "Processing UsersController#show"],
        session_name="demo",
        window_cwd=WindowCwd(process=str(session_root)),
        sessions_loader=lambda: {"demo": _state("demo", session_root)},
        backend_loader=lambda _state: fake_backend,
    )

    assert result == {"Processing UsersController#index"}


def test_session_paths_exist_reads_every_rails_controller_in_one_call(tmp_path: Path) -> None:
    session_root = tmp_path.resolve()
    users = session_root / "app/controllers/users_controller.rb"
    admin_posts = session_root / "app/controllers/admin/posts_controller.rb"
    fake_backend = _FakeBackend(files={users: "  def index\n  def show\n", admin_posts: "  def edit\n"})

    result = session_paths_exist(
        [
            "UsersController#index",
            "UsersController#show",
            "Admin::PostsController#edit",
            "Admin::PostsController#destroy",
            "MissingController#index",
        ],
        session_name="demo",
        window_cwd=WindowCwd(process=str(session_root)),
        sessions_loader=lambda: {"demo": _state("demo", session_root)},
        backend_loader=lambda _state: fake_backend,
    )

    assert result == {"UsersController#index", "UsersController#show", "Admin::PostsController#edit"}
    assert len(fake_backend.read_calls) == 1
    assert set(fake_backend.read_calls[0]) == {
        users,
        admin_posts,
        session_root / "app/controllers/missing_controller.rb",
    }


def test_session_paths_exist_does_not_ask_the_backend_about_urls(tmp_path: Path) -> None:
    fake_backend = _FakeBackend()

    result = session_paths_exist(
        ["https://example.com"],
        session_name="demo",
        window_cwd=WindowCwd(),
        sessions_loader=lambda: {"demo": _state("demo", tmp_path)},
        backend_loader=lambda _state: fake_backend,
    )

    assert result == set()
    assert fake_backend.calls == []


def test_session_paths_exist_empty_when_session_state_is_gone() -> None:
    assert (
        session_paths_exist(["app.rb"], session_name="demo", window_cwd=WindowCwd(), sessions_loader=lambda: {})
        == set()
    )


def test_session_paths_exist_empty_when_backend_unresolvable(tmp_path: Path) -> None:
    result = session_paths_exist(
        ["app.rb"],
        session_name="demo",
        window_cwd=WindowCwd(),
        sessions_loader=lambda: {"demo": _state("demo", tmp_path)},
        backend_loader=lambda _state: None,
    )

    assert result == set()


def test_session_paths_exist_uses_the_recorded_backend_by_default(tmp_path: Path) -> None:
    session_root = tmp_path.resolve()
    (session_root / "app.rb").write_text("")

    result = session_paths_exist(
        ["app.rb", "missing.rb"],
        session_name="demo",
        window_cwd=WindowCwd(),
        sessions_loader=lambda: {"demo": _state("demo", session_root)},
    )

    assert result == {"app.rb"}


# --- session_file_preview ----------------------------------------------------


def test_session_file_preview_reads_the_file_relative_to_process_cwd(tmp_path: Path) -> None:
    session_root = tmp_path.resolve()
    (session_root / "src").mkdir()
    (session_root / "src" / "app.rb").write_text("one\ntwo\n")

    preview = session_file_preview(
        "app.rb:2",
        session_name="demo",
        window_cwd=WindowCwd(process=str(session_root / "src")),
        sessions_loader=lambda: {"demo": _state("demo", session_root)},
    )

    assert preview == FilePreview(path=session_root / "src" / "app.rb", line_number=2, text="one\ntwo\n")


def test_session_file_preview_finds_a_rails_action(tmp_path: Path) -> None:
    session_root = tmp_path.resolve()
    controllers = session_root / "app" / "controllers"
    controllers.mkdir(parents=True)
    source = "class UsersController\n  def show\n  end\nend\n"
    (controllers / "users_controller.rb").write_text(source)

    preview = session_file_preview(
        "UsersController#show",
        session_name="demo",
        window_cwd=WindowCwd(),
        sessions_loader=lambda: {"demo": _state("demo", session_root)},
    )

    assert preview == FilePreview(path=controllers / "users_controller.rb", line_number=2, text=source)


def test_session_file_preview_skips_a_rails_ref_without_the_action(tmp_path: Path) -> None:
    session_root = tmp_path.resolve()
    controllers = session_root / "app" / "controllers"
    controllers.mkdir(parents=True)
    (controllers / "users_controller.rb").write_text("class UsersController\nend\n")

    preview = session_file_preview(
        "UsersController#show",
        session_name="demo",
        window_cwd=WindowCwd(),
        sessions_loader=lambda: {"demo": _state("demo", session_root)},
    )

    assert preview is None


def test_session_file_preview_reads_an_image(tmp_path: Path) -> None:
    session_root = tmp_path.resolve()
    png = (
        b"\x89PNG\r\n\x1a\n"
        b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
        b"\x00\x00\x00\rIDATx\x9cc\xf8\xcf\xc0\xf0\x1f\x00\x05\x00\x01\xff\x89\x99=\x1d"
        b"\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    (session_root / "logo.png").write_bytes(png)

    preview = session_file_preview(
        "logo.png",
        session_name="demo",
        window_cwd=WindowCwd(),
        sessions_loader=lambda: {"demo": _state("demo", session_root)},
    )

    assert preview == ImagePreview(path=session_root / "logo.png", data=png)


def test_session_file_preview_shows_a_pdfs_first_page(tmp_path: Path, pdf_document: bytes) -> None:
    session_root = tmp_path.resolve()
    (session_root / "doc.pdf").write_bytes(pdf_document)
    (session_root / "broken.pdf").write_bytes(b"%PDF-1.4\nnot really\n")

    def preview(name: str) -> FilePreview | ImagePreview | None:
        return session_file_preview(
            name,
            session_name="demo",
            window_cwd=WindowCwd(),
            sessions_loader=lambda: {"demo": _state("demo", session_root)},
        )

    assert preview("doc.pdf") == ImagePreview(path=session_root / "doc.pdf", data=first_page_png(pdf_document) or b"")
    assert preview("broken.pdf") is None


def test_session_file_preview_skips_binary_files(tmp_path: Path) -> None:
    session_root = tmp_path.resolve()
    (session_root / "data.bin").write_bytes(b"\x00\x00\x00\x00\xff\xfe\x01\x02hello\x00\x00")

    preview = session_file_preview(
        "data.bin",
        session_name="demo",
        window_cwd=WindowCwd(),
        sessions_loader=lambda: {"demo": _state("demo", session_root)},
    )

    assert preview is None


def test_session_file_preview_skips_directories(tmp_path: Path) -> None:
    session_root = tmp_path.resolve()
    (session_root / "src").mkdir()

    preview = session_file_preview(
        "src/",
        session_name="demo",
        window_cwd=WindowCwd(),
        sessions_loader=lambda: {"demo": _state("demo", session_root)},
    )

    assert preview is None


def test_session_file_preview_skips_urls(tmp_path: Path) -> None:
    preview = session_file_preview(
        "https://example.com",
        session_name="demo",
        window_cwd=WindowCwd(),
        sessions_loader=lambda: {"demo": _state("demo", tmp_path)},
    )

    assert preview is None


def test_session_file_preview_is_none_when_session_state_is_gone() -> None:
    assert (
        session_file_preview("app.rb", session_name="demo", window_cwd=WindowCwd(), sessions_loader=lambda: {}) is None
    )


def test_session_file_preview_is_none_when_backend_unresolvable(tmp_path: Path) -> None:
    preview = session_file_preview(
        "app.rb",
        session_name="demo",
        window_cwd=WindowCwd(),
        sessions_loader=lambda: {"demo": _state("demo", tmp_path)},
        backend_loader=lambda _state: None,
    )

    assert preview is None
