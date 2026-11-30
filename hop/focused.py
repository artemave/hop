"""Session-scoped helpers for the kittens: which visible-output candidates
exist in a session's backend, a file preview, and the focused session the
paste kitten writes into."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

from hop.backends import SessionBackend
from hop.pdf import first_page_png, is_pdf
from hop.session import ProjectSession
from hop.state import SessionState, load_sessions, session_from_state
from hop.sway import SwayIpcAdapter
from hop.targets import (
    ResolvedFileTarget,
    SyntacticFileTarget,
    SyntacticRailsRefTarget,
    parse_visible_output_target,
    rails_action_line,
    rails_controller_path,
    resolve_file_candidate,
    resolve_target,
)
from hop.window_cwd import WindowCwd

WORKSPACE_PREFIX = "s:"


def session_paths_exist(
    candidates: Iterable[str],
    *,
    session_name: str,
    window_cwd: WindowCwd,
    sessions_loader: Callable[[], dict[str, SessionState]] | None = None,
    backend_loader: Callable[[SessionState], SessionBackend | None] | None = None,
) -> set[str]:
    """Return the subset of ``candidates`` that exist for a named session.

    The hover-links watcher and the hints kitten's ``mark`` both name their
    session and window cwd, read off the kitty window they serve. Relatives
    resolve the way a click on them dispatches — see ``selection_base_cwd``.
    Returns the input strings, not resolved paths, so callers can match them
    by identity. Empty when the session's state or backend is gone.
    """

    state = (sessions_loader or load_sessions)().get(session_name)
    if state is None:
        return set()
    backend = (backend_loader or _default_backend_loader)(state)
    if backend is None:
        return set()
    return _verified_candidates(
        list(candidates),
        session=session_from_state(state),
        backend=backend,
        base_cwd=selection_base_cwd(state, window_cwd),
    )


PREVIEW_MAX_IMAGE_BYTES = 20 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class FilePreview:
    path: Path
    line_number: int | None
    text: str


@dataclass(frozen=True, slots=True)
class ImagePreview:
    path: Path
    data: bytes


def session_file_preview(
    selection: str,
    *,
    session_name: str,
    window_cwd: WindowCwd,
    sessions_loader: Callable[[], dict[str, SessionState]] | None = None,
    backend_loader: Callable[[SessionState], SessionBackend | None] | None = None,
) -> FilePreview | ImagePreview | None:
    """The text file or image ``selection`` points to in a named session, or
    ``None`` when it isn't a file reference, the file is gone, other binary
    content or an image over ``PREVIEW_MAX_IMAGE_BYTES``, or the session's
    state or backend is gone."""

    syntactic = parse_visible_output_target(selection)
    if not isinstance(syntactic, SyntacticFileTarget | SyntacticRailsRefTarget):
        return None
    state = (sessions_loader or load_sessions)().get(session_name)
    if state is None:
        return None
    backend = (backend_loader or _default_backend_loader)(state)
    if backend is None:
        return None
    session = session_from_state(state)
    target = resolve_target(
        syntactic, session=session, backend=backend, terminal_cwd=selection_base_cwd(state, window_cwd)
    )
    if not isinstance(target, ResolvedFileTarget):
        return None
    content = backend.read_preview_file(session, target.path, max_image_bytes=PREVIEW_MAX_IMAGE_BYTES)
    if content is None:
        return None
    if isinstance(content, bytes):
        if is_pdf(content):
            page = first_page_png(content)
            return None if page is None else ImagePreview(path=target.path, data=page)
        return ImagePreview(path=target.path, data=content)
    return FilePreview(path=target.path, line_number=target.line_number, text=content)


def selection_base_cwd(state: SessionState, window_cwd: WindowCwd) -> Path:
    """The cwd a selection picked from a session window resolves against.

    The window's reported cwd wins: it's an in-backend path that follows
    ``cd``. Without one (no shell integration, or a window not running a
    shell), the backend's ``workspace_path`` (probed via
    ``<noninteractive_prefix> pwd`` at bootstrap) beats the process cwd,
    which for container/ssh backends is a host path.
    """

    if window_cwd.reported is not None:
        return Path(window_cwd.reported)
    if state.backend.workspace_path is not None:
        return Path(state.backend.workspace_path)
    if window_cwd.process is not None:
        return Path(window_cwd.process)
    return state.session_root


def _verified_candidates(
    candidates: list[str],
    *,
    session: ProjectSession,
    backend: SessionBackend,
    base_cwd: Path,
) -> set[str]:
    # Plain file refs need only exist. A Rails ref needs its controller to
    # define the action, not just to exist, so the controllers are read —
    # all of them in one ``backend.read_files`` round trip.
    plain_files_to_check: dict[str, Path] = {}
    rails_refs_to_check: dict[str, tuple[Path, str]] = {}
    for candidate in candidates:
        syntactic = parse_visible_output_target(candidate)
        if isinstance(syntactic, SyntacticFileTarget):
            path = resolve_file_candidate(syntactic.path_text, terminal_cwd=base_cwd)
            plain_files_to_check.setdefault(candidate, path)
        elif isinstance(syntactic, SyntacticRailsRefTarget):
            controller = rails_controller_path(syntactic, terminal_cwd=base_cwd)
            rails_refs_to_check.setdefault(candidate, (controller, syntactic.action))

    verified: set[str] = set()
    if plain_files_to_check:
        existing_paths = backend.paths_exist(session, tuple(set(plain_files_to_check.values())))
        for candidate, path in plain_files_to_check.items():
            if path in existing_paths:
                verified.add(candidate)
    if rails_refs_to_check:
        controllers = backend.read_files(session, tuple({path for path, _ in rails_refs_to_check.values()}))
        for candidate, (path, action) in rails_refs_to_check.items():
            if path in controllers and rails_action_line(controllers[path], action) is not None:
                verified.add(candidate)
    return verified


def _resolve_focused_session(
    *,
    workspace_fn: Callable[[], str],
    sessions_fn: Callable[[], dict[str, SessionState]],
    backend_fn: Callable[[SessionState], SessionBackend | None],
) -> tuple[SessionState, ProjectSession, SessionBackend] | None:
    """Resolve the focused hop session's state, session, and backend.

    ``None`` when no hop session is focused, its state file is missing, or its
    backend can't be reconstructed — the cases callers treat as "not in a
    usable hop session".
    """

    try:
        workspace_name = workspace_fn()
    except Exception:
        return None
    session_name = _session_name_from_workspace(workspace_name)
    if session_name is None:
        return None
    state = sessions_fn().get(session_name)
    if state is None:
        return None
    backend = backend_fn(state)
    if backend is None:
        return None
    return state, session_from_state(state), backend


def focused_session_and_backend(
    *,
    focused_workspace: Callable[[], str] | None = None,
    sessions_loader: Callable[[], dict[str, SessionState]] | None = None,
    backend_loader: Callable[[SessionState], SessionBackend | None] | None = None,
) -> tuple[ProjectSession, SessionBackend] | None:
    """The focused hop session and its backend, or ``None`` outside one.

    The paste kitten calls this to learn which backend's filesystem to write
    a clipboard image into. The ``*_loader`` kwargs are test injection points.
    """

    resolved = _resolve_focused_session(
        workspace_fn=focused_workspace or _default_focused_workspace,
        sessions_fn=sessions_loader or load_sessions,
        backend_fn=backend_loader or _default_backend_loader,
    )
    if resolved is None:
        return None
    _state, session, backend = resolved
    return session, backend


def _default_focused_workspace() -> str:
    return SwayIpcAdapter().get_focused_workspace()


def _default_backend_loader(state: SessionState) -> SessionBackend | None:
    # Imported lazily to break a potential import cycle: hop.app pulls in
    # adapters that don't need to know about hop.focused.
    from hop.app import backend_from_record

    return backend_from_record(state.backend, session_root=state.session_root)


def _session_name_from_workspace(workspace_name: str) -> str | None:
    if not workspace_name.startswith(WORKSPACE_PREFIX):
        return None
    suffix = workspace_name[len(WORKSPACE_PREFIX) :]
    return suffix or None


__all__ = [
    "FilePreview",
    "ImagePreview",
    "PREVIEW_MAX_IMAGE_BYTES",
    "focused_session_and_backend",
    "selection_base_cwd",
    "session_file_preview",
    "session_paths_exist",
]
