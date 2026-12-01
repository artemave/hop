from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, TypeVar, cast

from hop.errors import HopError

PROJECT_CONFIG_FILE = ".hop.toml"


class HopConfigError(HopError):
    """Raised when a hop config file (global or project) has an invalid shape."""


_T = TypeVar("_T")


# Substitution placeholders supported in command strings.
PLACEHOLDER_SESSION_ROOT = "{session_root}"
PLACEHOLDER_PORT = "{port}"
# Resolves to the session's externally-reachable host — the ssh target for a
# remote session, ``localhost`` for a local one. Lets one repo `.hop.toml`
# write host-dependent values (e.g. ``LOCAL_HOSTNAME={host}``) once.
PLACEHOLDER_HOST = "{host}"

# Reserved backend name — refers to the implicit host backend, never a
# configured one. Auto-detect always falls back to host when no configured
# backend's `activate` command succeeds.
HOST_BACKEND_NAME = "host"

# Built-in roles. shell + editor activate by default; browser does not.
SHELL_ROLE = "shell"
EDITOR_ROLE = "editor"
BROWSER_ROLE = "browser"


# Sway workspace layout modes accepted by the top-level `workspace_layout`
# setting. These are the only values sway's IPC `layout <mode>` command
# accepts; we reject anything else at parse time.
_WORKSPACE_LAYOUTS = frozenset({"splith", "splitv", "stacking", "tabbed"})

DEFAULT_PREVIEW_BACKGROUND_SHIFT = 10.0

# Modifiers ``[keys].preview`` accepts: the ones kitty reports with each mouse move.
PREVIEW_MODIFIERS = ("ctrl", "shift", "alt", "super")

_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


@dataclass(frozen=True, slots=True)
class WindowConfig:
    """A `[layouts.<name>.windows.<role>]` or top-level `[windows.<role>]` entry.

    ``command`` and ``activate`` are both optional at the config layer so
    project entries can override only the field they care about. Defaults
    are filled in by the resolver.

    ``open_keys`` and ``open_keys_with_line`` are templates for the byte
    sequence the editor adapter writes to the editor's kitty window when
    dispatching a file. Only meaningful on the ``editor`` role; the parser
    rejects them elsewhere. Both default to nvim-shaped sequences when
    omitted (see ``hop/editor.py``).

    ``position`` sticks the window at a slot in the row of windows on the
    session's workspace: positive counts from the left (1 = leftmost),
    negative counts from the right (-1 = rightmost). ``None`` leaves the
    window unpositioned — it fills the middle, in creation order, rather
    than a fixed slot.

    ``env`` holds extra environment variables exported in the window's
    shell before it starts. Values are raw shell words.
    """

    role: str
    command: str | None = None
    activate: str | None = None
    open_keys: str | None = None
    open_keys_with_line: str | None = None
    position: int | None = None
    env: Mapping[str, str] | None = None


@dataclass(frozen=True, slots=True)
class LayoutConfig:
    """A named `[layouts.<name>]` entry.

    ``activate`` is required — the layout's gate probe, run via ``sh -c``
    in the project root at session entry. Each declared window inherits
    the layout's gate; per-window ``activate = "false"`` opts a single
    window out of the matched layout (declared but not auto-launched).
    """

    name: str
    activate: str | None = None
    windows: tuple[WindowConfig, ...] = ()


@dataclass(frozen=True, slots=True)
class BackendConfig:
    """A named backend declared in a hop config file.

    Backends carry lifecycle commands (``prepare`` / ``teardown`` / translate
    helpers), a ``interactive_prefix`` that wraps every window's command launched
    in this backend's environment, and a ``noninteractive_prefix``
    used for non-interactive backend operations like file-existence checks.

    Per-role launch commands live in top-level ``[layouts.<name>]`` and
    ``[windows.<role>]`` declarations, not on the backend.

    ``activate`` is the auto-detect probe. Hop runs it in the project root
    and selects this backend when it exits 0. Backends without ``activate``
    are not eligible for auto-detect — they can only be picked by name
    (``hop --backend``).

    ``noninteractive_prefix`` is the prefix hop uses when it pipes
    stdin to the backend or otherwise runs non-interactively (e.g. the
    file-existence check that drives the open-selection kitten's highlight
    filter). For backends that allocate a TTY by default (podman-compose
    exec), set this to the no-TTY variant (``... exec -T <service>``); for
    backends that don't (ssh) pass the same string as ``interactive_prefix``.
    Both prefixes must be present on every backend that ends up active —
    hop's built-in ``host`` config supplies empty strings for the implicit
    fallback.
    """

    name: str
    activate: str | None = None
    prepare: tuple[str, ...] | None = None
    teardown: tuple[str, ...] | None = None
    port_translate: tuple[str, ...] | None = None
    host_translate: tuple[str, ...] | None = None
    interactive_prefix: str | None = None
    noninteractive_prefix: str | None = None


@dataclass(frozen=True, slots=True)
class HopConfig:
    """Parsed contents of one config file.

    Backends, layouts, and top-level windows all share a flat declaration
    list (one tuple per kind) so merge can preserve declaration order and
    project-wins-per-field semantics across same-named entries.

    ``workspace_layout`` is the sway workspace layout mode hop sets on a
    session's workspace at first entry — one of ``splith`` / ``splitv`` /
    ``stacking`` / ``tabbed``. ``None`` leaves sway's default behavior alone.

    ``debug_log`` opts the process into appending a diagnostic log of
    backend command runs and kitty bootstrap output. ``True`` uses the
    default path (``$XDG_RUNTIME_DIR/hop/debug.log``); a string is taken
    as a custom path. ``None`` leaves debug logging disabled.

    ``sticky_positions`` toggles the whole sticky-``position`` feature
    (built-in default positions on shell/editor/browser, and every
    explicitly configured ``position`` field) on or off. ``None`` ⇒ unset,
    which the resolver treats as enabled — the feature is on by default.
    ``False`` makes every window unpositioned regardless of config, leaving
    Sway's own tiling placement untouched.
    """

    backends: tuple[BackendConfig, ...] = ()
    layouts: tuple[LayoutConfig, ...] = ()
    windows: tuple[WindowConfig, ...] = ()
    workspace_layout: str | None = None
    debug_log: bool | str | None = None
    # ``[keys].paste`` / ``[keys].open_selection`` — kitty key specs hop binds
    # at session bootstrap (to the clipboard-paste kitten and the
    # open-selection hints kitten respectively). ``None`` ⇒ unset (consumer
    # applies its default); an empty tuple ⇒ explicitly no binding.
    paste_keys: tuple[str, ...] | None = None
    open_selection_keys: tuple[str, ...] | None = None
    # ``[keys].preview`` — the modifier that, held while the mouse moves over a
    # hover link to a text file, previews the file. ``None`` ⇒ unset, ``""`` ⇒
    # explicitly off; both leave the preview off.
    preview_modifier: str | None = None
    # ``[preview].background_shift`` — how far, in percent, the preview
    # panel's background moves from the terminal's toward white (dark
    # backgrounds) or black (light ones). ``None`` ⇒ unset.
    preview_background_shift: float | None = None
    # ``[clipboard].allow_read`` — whether hop injects a ``clipboard_control``
    # override that permits OSC 52 clipboard reads without a per-paste prompt.
    # ``None`` ⇒ unset (consumer defaults to enabled).
    clipboard_allow_read: bool | None = None
    sticky_positions: bool | None = None


@dataclass(frozen=True, slots=True)
class PreviewSettings:
    """The hover preview's settings for a session whose preview is on."""

    modifier: str
    background_shift: float


# Hop's built-in ``host`` backend — the implicit auto-detect fallback. Lives
# at the bottom of the merged backend list with ``activate = "true"`` so the
# walk always ends with a guaranteed match. Users can override any field by
# declaring ``[backends.host]`` in their global or project config; the merge
# layers project > global > builtin per field.
_BUILTIN_HOST_BACKEND = BackendConfig(
    name=HOST_BACKEND_NAME,
    activate="true",
    interactive_prefix="",
    noninteractive_prefix="",
)


def builtin_config() -> "HopConfig":
    """Hop-shipped defaults layered under user config at merge time."""

    return HopConfig(backends=(_BUILTIN_HOST_BACKEND,))


def default_global_config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME")
    root = Path(base).expanduser() if base else Path.home() / ".config"
    return root / "hop" / "config.toml"


def load_global_config(path: Path | None = None) -> HopConfig:
    target = path if path is not None else default_global_config_path()
    return _load_config_file(target)


def load_project_config(session_root: Path | str) -> HopConfig:
    target = Path(session_root).expanduser() / PROJECT_CONFIG_FILE
    return _load_config_file(target)


def merge_configs(project: HopConfig, global_: HopConfig) -> HopConfig:
    """Merge a project and global HopConfig into one, project-wins-per-field.

    Hop's built-in ``host`` backend is layered in below ``global_`` so it
    always shows up at the bottom of auto-detect — and so users can override
    it from either config file by declaring ``[backends.host]``.
    """

    global_with_builtin = _layer_builtin_backends(global_)
    return HopConfig(
        backends=merge_backends(project, global_with_builtin),
        layouts=merge_layouts(project, _overlay_project_windows(project, global_with_builtin)),
        windows=merge_windows(project, global_with_builtin),
        workspace_layout=(
            project.workspace_layout if project.workspace_layout is not None else global_with_builtin.workspace_layout
        ),
        debug_log=(project.debug_log if project.debug_log is not None else global_with_builtin.debug_log),
        paste_keys=(project.paste_keys if project.paste_keys is not None else global_with_builtin.paste_keys),
        open_selection_keys=(
            project.open_selection_keys
            if project.open_selection_keys is not None
            else global_with_builtin.open_selection_keys
        ),
        preview_modifier=(
            project.preview_modifier if project.preview_modifier is not None else global_with_builtin.preview_modifier
        ),
        preview_background_shift=(
            project.preview_background_shift
            if project.preview_background_shift is not None
            else global_with_builtin.preview_background_shift
        ),
        clipboard_allow_read=(
            project.clipboard_allow_read
            if project.clipboard_allow_read is not None
            else global_with_builtin.clipboard_allow_read
        ),
        sticky_positions=(
            project.sticky_positions if project.sticky_positions is not None else global_with_builtin.sticky_positions
        ),
    )


def _overlay_project_windows(project: HopConfig, global_: HopConfig) -> HopConfig:
    """Fold project ``[windows.<role>]`` fields into same-role global layout windows.

    The resolver lets a layout window beat a top-level one, but a project
    top-level window must still beat a global layout window.
    """

    project_windows = {window.role: window for window in project.windows}
    layouts = tuple(
        replace(
            layout,
            windows=tuple(
                _merge_window_pair(project_windows[window.role], window) if window.role in project_windows else window
                for window in layout.windows
            ),
        )
        for layout in global_.layouts
    )
    return replace(global_, layouts=layouts)


def _layer_builtin_backends(global_: HopConfig) -> HopConfig:
    """Append hop's built-in backends to ``global_``, per-field overridden.

    A user-declared ``[backends.host]`` in the global config still wins:
    its fields override the built-in's (and remain in the global slot in
    declaration order). The built-in only contributes whatever the user
    didn't set, plus its slot at the *bottom* of the list when the user
    didn't declare ``host`` at all.
    """

    builtin = builtin_config()
    seen: set[str] = set()
    merged: list[BackendConfig] = []
    for entry in global_.backends:
        seen.add(entry.name)
        builtin_match = next((b for b in builtin.backends if b.name == entry.name), None)
        merged.append(_merge_backend_pair(entry, builtin_match) if builtin_match is not None else entry)
    for entry in builtin.backends:
        if entry.name in seen:
            continue
        merged.append(entry)
    return HopConfig(
        backends=tuple(merged),
        layouts=global_.layouts,
        windows=global_.windows,
        workspace_layout=global_.workspace_layout,
        debug_log=global_.debug_log,
        paste_keys=global_.paste_keys,
        open_selection_keys=global_.open_selection_keys,
        preview_modifier=global_.preview_modifier,
        preview_background_shift=global_.preview_background_shift,
        clipboard_allow_read=global_.clipboard_allow_read,
        sticky_positions=global_.sticky_positions,
    )


def _merge_by_key(
    project_items: tuple[_T, ...],
    global_items: tuple[_T, ...],
    *,
    key: Callable[[_T], str],
    merge_pair: Callable[[_T, _T], _T],
) -> tuple[_T, ...]:
    """Merge two ordered item tuples by key, project-wins-per-field.

    Project entries keep their order and slot; a same-keyed global entry is
    field-merged into the project one via ``merge_pair``. Global entries whose
    keys weren't covered are appended after, preserving their order.
    """

    by_key = {key(g): g for g in global_items}
    seen: set[str] = set()
    merged: list[_T] = []
    for p in project_items:
        seen.add(key(p))
        g = by_key.get(key(p))
        merged.append(merge_pair(p, g) if g is not None else p)
    for g in global_items:
        if key(g) in seen:
            continue
        merged.append(g)
    return tuple(merged)


def merge_backends(project: HopConfig, global_: HopConfig) -> tuple[BackendConfig, ...]:
    return _merge_by_key(
        project.backends,
        global_.backends,
        key=lambda b: b.name,
        merge_pair=_merge_backend_pair,
    )


def merge_layouts(project: HopConfig, global_: HopConfig) -> tuple[LayoutConfig, ...]:
    return _merge_by_key(
        project.layouts,
        global_.layouts,
        key=lambda layout: layout.name,
        merge_pair=_merge_layout_pair,
    )


def merge_windows(project: HopConfig, global_: HopConfig) -> tuple[WindowConfig, ...]:
    return _merge_by_key(
        project.windows,
        global_.windows,
        key=lambda window: window.role,
        merge_pair=_merge_window_pair,
    )


def _merge_backend_pair(project: BackendConfig, global_: BackendConfig) -> BackendConfig:
    return BackendConfig(
        name=project.name,
        activate=project.activate if project.activate is not None else global_.activate,
        prepare=project.prepare if project.prepare is not None else global_.prepare,
        teardown=project.teardown if project.teardown is not None else global_.teardown,
        port_translate=(project.port_translate if project.port_translate is not None else global_.port_translate),
        host_translate=(project.host_translate if project.host_translate is not None else global_.host_translate),
        interactive_prefix=(
            project.interactive_prefix if project.interactive_prefix is not None else global_.interactive_prefix
        ),
        noninteractive_prefix=(
            project.noninteractive_prefix
            if project.noninteractive_prefix is not None
            else global_.noninteractive_prefix
        ),
    )


def _merge_layout_pair(project: LayoutConfig, global_: LayoutConfig) -> LayoutConfig:
    return LayoutConfig(
        name=project.name,
        activate=project.activate if project.activate is not None else global_.activate,
        windows=_merge_layout_windows(project.windows, global_.windows),
    )


def _merge_layout_windows(
    project_windows: tuple[WindowConfig, ...],
    global_windows: tuple[WindowConfig, ...],
) -> tuple[WindowConfig, ...]:
    by_role = {w.role: w for w in global_windows}
    seen: set[str] = set()
    merged: list[WindowConfig] = []
    for p in project_windows:
        seen.add(p.role)
        g = by_role.get(p.role)
        merged.append(_merge_window_pair(p, g) if g is not None else p)
    for g in global_windows:
        if g.role in seen:
            continue
        merged.append(g)
    return tuple(merged)


def _merge_window_pair(project: WindowConfig, global_: WindowConfig) -> WindowConfig:
    return WindowConfig(
        role=project.role,
        command=project.command if project.command is not None else global_.command,
        activate=project.activate if project.activate is not None else global_.activate,
        open_keys=project.open_keys if project.open_keys is not None else global_.open_keys,
        open_keys_with_line=(
            project.open_keys_with_line if project.open_keys_with_line is not None else global_.open_keys_with_line
        ),
        position=project.position if project.position is not None else global_.position,
        env=merge_env(global_.env, project.env),
    )


def merge_env(base: Mapping[str, str] | None, override: Mapping[str, str] | None) -> Mapping[str, str] | None:
    if base is None:
        return override
    if override is None:
        return base
    return {**base, **override}


_BACKEND_FIELDS = (
    "activate",
    "prepare",
    "teardown",
    "port_translate",
    "host_translate",
    "interactive_prefix",
    "noninteractive_prefix",
)
_LAYOUT_FIELDS = ("activate", "windows")
_WINDOW_FIELDS = ("command", "activate", "open_keys", "open_keys_with_line", "position", "env")
_EDITOR_ONLY_WINDOW_FIELDS = ("open_keys", "open_keys_with_line")
_LEGACY_FLAT_BACKEND_FIELDS = ("shell", "editor")
_LEGACY_BACKEND_WINDOWS_FIELD = "windows"
_LEGACY_WORKSPACE_FIELD = "workspace"
_TOP_LEVEL_KEYS = (
    "backends",
    "layouts",
    "windows",
    "workspace_layout",
    "debug_log",
    "keys",
    "preview",
    "clipboard",
    "sticky_positions",
)
_KEYS_FIELDS = ("paste", "open_selection", "preview")
_CLIPBOARD_FIELDS = ("allow_read",)
_PREVIEW_FIELDS = ("background_shift",)


def _load_config_file(path: Path) -> HopConfig:
    if not path.is_file():
        return HopConfig()
    with path.open("rb") as handle:
        data = tomllib.load(handle)
    return _parse_top_level(data, source=path)


def parse_project_config_text(text: str, *, source: Path) -> HopConfig:
    """Parse a project config from in-memory TOML text.

    Used when the ``.hop.toml`` isn't a local file — a remote session fetches
    it over the transport (``ssh host cat <cwd>/.hop.toml``) and parses the
    bytes here. ``source`` is only a label for error messages (e.g.
    ``devbox:/home/user/proj/.hop.toml``); it is never opened.
    """

    data = tomllib.loads(text)
    return _parse_top_level(data, source=source)


def _parse_top_level(data: dict[str, Any], *, source: Path) -> HopConfig:
    unknown_top = sorted(set(data) - set(_TOP_LEVEL_KEYS))
    if unknown_top:
        msg = f"{source}: unknown top-level key {unknown_top[0]!r}"
        raise HopConfigError(msg)

    backends = _parse_backends(data.get("backends"), source=source)
    layouts = _parse_layouts(data.get("layouts"), source=source)
    windows = _parse_top_level_windows(data.get("windows"), source=source)
    workspace_layout = _parse_workspace_layout(data.get("workspace_layout"), source=source)
    debug_log = _parse_debug_log(data.get("debug_log"), source=source)
    keys = _parse_keys_table(data.get("keys"), source=source)
    preview_background_shift = _parse_preview_background_shift(data.get("preview"), source=source)
    clipboard_allow_read = _parse_clipboard_allow_read(data.get("clipboard"), source=source)
    sticky_positions = _parse_sticky_positions(data.get("sticky_positions"), source=source)
    return HopConfig(
        backends=backends,
        layouts=layouts,
        windows=windows,
        workspace_layout=workspace_layout,
        debug_log=debug_log,
        paste_keys=keys.paste,
        open_selection_keys=keys.open_selection,
        preview_modifier=keys.preview,
        preview_background_shift=preview_background_shift,
        clipboard_allow_read=clipboard_allow_read,
        sticky_positions=sticky_positions,
    )


def _parse_sticky_positions(raw: object, *, source: Path) -> bool | None:
    """Parse the top-level ``sticky_positions`` toggle — a boolean, or
    ``None`` when absent (the resolver treats that as enabled)."""

    if raw is None:
        return None
    if not isinstance(raw, bool):
        msg = f"{source}: top-level 'sticky_positions' must be a boolean, got {type(raw).__name__}"
        raise HopConfigError(msg)
    return raw


@dataclass(frozen=True, slots=True)
class _Keys:
    paste: tuple[str, ...] | None = None
    open_selection: tuple[str, ...] | None = None
    preview: str | None = None


def _parse_keys_table(raw: object, *, source: Path) -> _Keys:
    """Parse the ``[keys]`` table.

    ``paste`` and ``open_selection`` are each a kitty key spec or a list of
    them; ``preview`` is one of ``PREVIEW_MODIFIERS``. A field absent from the
    table (or the whole table absent) ⇒ ``None`` for that slot (consumer
    applies its default). An empty string or empty list ⇒ empty, meaning
    "bind nothing".
    """

    if raw is None:
        return _Keys()
    if not isinstance(raw, dict):
        msg = f"{source}: top-level 'keys' must be a table, got {type(raw).__name__}"
        raise HopConfigError(msg)
    table = cast(dict[str, Any], raw)
    unknown = sorted(set(table) - set(_KEYS_FIELDS))
    if unknown:
        msg = f"{source}: 'keys' table has unknown field {unknown[0]!r}"
        raise HopConfigError(msg)
    return _Keys(
        paste=_parse_key_specs(table["paste"], field="keys.paste", source=source) if "paste" in table else None,
        open_selection=(
            _parse_key_specs(table["open_selection"], field="keys.open_selection", source=source)
            if "open_selection" in table
            else None
        ),
        preview=_parse_preview_modifier(table["preview"], source=source) if "preview" in table else None,
    )


def _parse_preview_modifier(value: object, *, source: Path) -> str:
    if value != "" and value not in PREVIEW_MODIFIERS:
        msg = f"{source}: 'keys.preview' must be one of {', '.join(PREVIEW_MODIFIERS)} or empty, got {value!r}"
        raise HopConfigError(msg)
    return cast(str, value)


def _parse_preview_background_shift(raw: object, *, source: Path) -> float | None:
    """Parse ``[preview].background_shift`` — a percentage from 0 to 100, or
    ``None`` when absent."""

    if raw is None:
        return None
    if not isinstance(raw, dict):
        msg = f"{source}: top-level 'preview' must be a table, got {type(raw).__name__}"
        raise HopConfigError(msg)
    table = cast(dict[str, Any], raw)
    unknown = sorted(set(table) - set(_PREVIEW_FIELDS))
    if unknown:
        msg = f"{source}: 'preview' table has unknown field {unknown[0]!r}"
        raise HopConfigError(msg)
    if "background_shift" not in table:
        return None
    value = table["background_shift"]
    if isinstance(value, bool) or not isinstance(value, int | float) or not 0 <= value <= 100:
        msg = f"{source}: 'preview.background_shift' must be a number from 0 to 100, got {value!r}"
        raise HopConfigError(msg)
    return float(value)


def _parse_key_specs(value: object, *, field: str, source: Path) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,) if value else ()
    if isinstance(value, list):
        specs: list[str] = []
        for index, element in enumerate(cast(list[object], value)):
            if not isinstance(element, str) or not element:
                msg = f"{source}: {field!r} element at index {index} must be a non-empty string"
                raise HopConfigError(msg)
            specs.append(element)
        return tuple(specs)
    msg = f"{source}: {field!r} must be a string or list of strings, got {type(value).__name__}"
    raise HopConfigError(msg)


def _parse_clipboard_allow_read(raw: object, *, source: Path) -> bool | None:
    """Parse ``[clipboard].allow_read`` — a boolean, or ``None`` when absent."""

    if raw is None:
        return None
    if not isinstance(raw, dict):
        msg = f"{source}: top-level 'clipboard' must be a table, got {type(raw).__name__}"
        raise HopConfigError(msg)
    table = cast(dict[str, Any], raw)
    unknown = sorted(set(table) - set(_CLIPBOARD_FIELDS))
    if unknown:
        msg = f"{source}: 'clipboard' table has unknown field {unknown[0]!r}"
        raise HopConfigError(msg)
    if "allow_read" not in table:
        return None
    value = table["allow_read"]
    if not isinstance(value, bool):
        msg = f"{source}: 'clipboard.allow_read' must be a boolean, got {type(value).__name__}"
        raise HopConfigError(msg)
    return value


def _parse_debug_log(raw: object, *, source: Path) -> bool | str | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        if not raw.strip():
            msg = f"{source}: top-level 'debug_log' string must not be empty"
            raise HopConfigError(msg)
        return raw
    msg = f"{source}: top-level 'debug_log' must be a boolean or a string path, got {type(raw).__name__}"
    raise HopConfigError(msg)


def _parse_workspace_layout(raw: object, *, source: Path) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        msg = f"{source}: top-level 'workspace_layout' must be a string, got {type(raw).__name__}"
        raise HopConfigError(msg)
    if raw not in _WORKSPACE_LAYOUTS:
        accepted = ", ".join(sorted(_WORKSPACE_LAYOUTS))
        msg = f"{source}: top-level 'workspace_layout' must be one of {accepted}, got {raw!r}"
        raise HopConfigError(msg)
    return raw


def _parse_named_tables(
    raw: object,
    *,
    source: Path,
    container: str,
    item_label: Callable[[str], str],
    parse_item: Callable[[str, dict[str, Any]], _T],
) -> tuple[_T, ...]:
    """Validate a TOML table whose values are themselves tables, parsing each.

    ``container`` and ``item_label(key)`` shape the error messages for a missing
    outer table and a non-table entry respectively.
    """

    if raw is None:
        return ()
    if not isinstance(raw, dict):
        msg = f"{source}: {container} must be a table, got {type(raw).__name__}"
        raise HopConfigError(msg)

    parsed: list[_T] = []
    for key, value in cast(dict[str, Any], raw).items():
        if not isinstance(value, dict):
            msg = f"{source}: {item_label(key)} must be a table, got {type(value).__name__}"
            raise HopConfigError(msg)
        parsed.append(parse_item(key, cast(dict[str, Any], value)))
    return tuple(parsed)


def _parse_backends(raw: object, *, source: Path) -> tuple[BackendConfig, ...]:
    return _parse_named_tables(
        raw,
        source=source,
        container="'backends'",
        item_label=lambda name: f"backend {name!r}",
        parse_item=lambda name, table: _parse_backend(name, table, source=source),
    )


def _parse_backend(name: str, table: dict[str, Any], *, source: Path) -> BackendConfig:
    legacy = [field for field in _LEGACY_FLAT_BACKEND_FIELDS if field in table]
    if legacy:
        flat = legacy[0]
        msg = (
            f"{source}: backend {name!r} has top-level field {flat!r}; that field was removed. "
            f"Built-in {flat!r} runs through the active backend's interactive_prefix; "
            f'override it with [windows.{flat}] command = "..." if you need a custom one.'
        )
        raise HopConfigError(msg)
    if _LEGACY_BACKEND_WINDOWS_FIELD in table:
        msg = (
            f"{source}: backend {name!r} has a 'windows' sub-table; that shape was removed. "
            "Per-role launch commands now live in top-level [layouts.<name>] or [windows.<role>] "
            "tables; backends carry only a interactive_prefix."
        )
        raise HopConfigError(msg)
    if _LEGACY_WORKSPACE_FIELD in table:
        msg = (
            f"{source}: backend {name!r} has a 'workspace' field; that field was removed. "
            "File-existence checks now run inside the backend via the open-selection kitten, "
            "using 'noninteractive_prefix' (defaults to interactive_prefix). "
            "Drop the workspace line."
        )
        raise HopConfigError(msg)

    unknown = sorted(set(table) - set(_BACKEND_FIELDS))
    if unknown:
        msg = f"{source}: backend {name!r} has unknown field {unknown[0]!r}"
        raise HopConfigError(msg)
    return BackendConfig(
        name=name,
        activate=_parse_command(table, key="activate", context=f"backend {name!r}", source=source),
        prepare=_parse_command_steps(table, key="prepare", context=f"backend {name!r}", source=source),
        teardown=_parse_command_steps(table, key="teardown", context=f"backend {name!r}", source=source),
        port_translate=_parse_command_steps(table, key="port_translate", context=f"backend {name!r}", source=source),
        host_translate=_parse_command_steps(table, key="host_translate", context=f"backend {name!r}", source=source),
        interactive_prefix=_parse_prefix(table, key="interactive_prefix", context=f"backend {name!r}", source=source),
        noninteractive_prefix=_parse_prefix(
            table,
            key="noninteractive_prefix",
            context=f"backend {name!r}",
            source=source,
        ),
    )


def _parse_layouts(raw: object, *, source: Path) -> tuple[LayoutConfig, ...]:
    return _parse_named_tables(
        raw,
        source=source,
        container="'layouts'",
        item_label=lambda name: f"layout {name!r}",
        parse_item=lambda name, table: _parse_layout(name, table, source=source),
    )


def _parse_layout(name: str, table: dict[str, Any], *, source: Path) -> LayoutConfig:
    unknown = sorted(set(table) - set(_LAYOUT_FIELDS))
    if unknown:
        msg = f"{source}: layout {name!r} has unknown field {unknown[0]!r}"
        raise HopConfigError(msg)
    activate = _parse_command(table, key="activate", context=f"layout {name!r}", source=source)
    windows = _parse_layout_windows(table.get("windows"), layout=name, source=source)
    return LayoutConfig(name=name, activate=activate, windows=windows)


def _parse_layout_windows(
    raw: object,
    *,
    layout: str,
    source: Path,
) -> tuple[WindowConfig, ...]:
    return _parse_named_tables(
        raw,
        source=source,
        container=f"layout {layout!r} field 'windows'",
        item_label=lambda role: f"layout {layout!r} window {role!r}",
        parse_item=lambda role, table: _parse_window(
            role,
            table,
            context=f"layout {layout!r} window {role!r}",
            source=source,
        ),
    )


def _parse_top_level_windows(raw: object, *, source: Path) -> tuple[WindowConfig, ...]:
    return _parse_named_tables(
        raw,
        source=source,
        container="'windows'",
        item_label=lambda role: f"window {role!r}",
        parse_item=lambda role, table: _parse_window(
            role,
            table,
            context=f"window {role!r}",
            source=source,
        ),
    )


def _parse_window(role: str, table: dict[str, Any], *, context: str, source: Path) -> WindowConfig:
    unknown = sorted(set(table) - set(_WINDOW_FIELDS))
    if unknown:
        msg = f"{source}: {context} has unknown field {unknown[0]!r}"
        raise HopConfigError(msg)
    if role != EDITOR_ROLE:
        misplaced = sorted(set(table) & set(_EDITOR_ONLY_WINDOW_FIELDS))
        if misplaced:
            msg = f"{source}: {context} field {misplaced[0]!r} is only valid on the {EDITOR_ROLE!r} role"
            raise HopConfigError(msg)
    if role == BROWSER_ROLE and "env" in table:
        msg = f"{source}: {context} field 'env' is not supported on the {BROWSER_ROLE!r} role"
        raise HopConfigError(msg)
    command = _parse_command(table, key="command", context=context, source=source, allow_empty=True)
    activate_raw = _parse_command(table, key="activate", context=context, source=source)
    open_keys = _parse_command(table, key="open_keys", context=context, source=source)
    open_keys_with_line = _parse_command(table, key="open_keys_with_line", context=context, source=source)
    position = _parse_position(table, context=context, source=source)
    return WindowConfig(
        role=role,
        command=command,
        activate=activate_raw,
        open_keys=open_keys,
        open_keys_with_line=open_keys_with_line,
        position=position,
        env=_parse_env(table, context=context, source=source),
    )


def _parse_env(table: dict[str, Any], *, context: str, source: Path) -> Mapping[str, str] | None:
    if "env" not in table:
        return None
    value = table["env"]
    if not isinstance(value, dict):
        msg = f"{source}: {context} field 'env' must be a table, got {type(value).__name__}"
        raise HopConfigError(msg)
    env = cast(dict[str, object], value)
    for name, item in env.items():
        if not _ENV_NAME.fullmatch(name):
            msg = f"{source}: {context} field 'env' has invalid variable name {name!r}"
            raise HopConfigError(msg)
        if not isinstance(item, str):
            msg = f"{source}: {context} field 'env' value for {name!r} must be a string, got {type(item).__name__}"
            raise HopConfigError(msg)
    return cast(dict[str, str], env)


def _parse_position(table: dict[str, Any], *, context: str, source: Path) -> int | None:
    if "position" not in table:
        return None
    value = table["position"]
    if isinstance(value, bool) or not isinstance(value, int):
        msg = f"{source}: {context} field 'position' must be an integer, got {type(value).__name__}"
        raise HopConfigError(msg)
    if value == 0:
        msg = (
            f"{source}: {context} field 'position' must not be 0 "
            "(positive counts from the left, negative counts from the right)"
        )
        raise HopConfigError(msg)
    return value


def _parse_command(
    table: dict[str, Any],
    *,
    key: str,
    context: str,
    source: Path,
    allow_empty: bool = False,
) -> str | None:
    if key not in table:
        return None
    value = table[key]
    if isinstance(value, list):
        msg = (
            f"{source}: {context} field {key!r} is a list; this field only accepts "
            "a single shell command string. Use a triple-quoted string for multi-line "
            "pipelines; list form is reserved for lifecycle and translate fields."
        )
        raise HopConfigError(msg)
    if not isinstance(value, str):
        msg = f"{source}: {context} field {key!r} must be a string, got {type(value).__name__}"
        raise HopConfigError(msg)
    if not allow_empty and not value.strip():
        msg = f"{source}: {context} field {key!r} must not be empty"
        raise HopConfigError(msg)
    return value


def _parse_prefix(table: dict[str, Any], *, key: str, context: str, source: Path) -> str | None:
    value = _parse_command(table, key=key, context=context, source=source)
    return None if value is None else value.strip()


def _parse_command_steps(
    table: dict[str, Any],
    *,
    key: str,
    context: str,
    source: Path,
) -> tuple[str, ...] | None:
    """Parse a lifecycle/translate field that accepts ``string | list[str]``.

    Returns ``None`` when the key is absent (the "unset" signal preserved
    across the codebase). A single-string value normalizes to a one-element
    tuple so consumers iterate a single shape. Empty lists are rejected so
    ``None`` remains the only "unset" signal; individual empty/whitespace
    elements are also rejected with their index reported for legibility.
    """

    if key not in table:
        return None
    value = table[key]
    if isinstance(value, str):
        if not value.strip():
            msg = f"{source}: {context} field {key!r} must not be empty"
            raise HopConfigError(msg)
        return (value,)
    if isinstance(value, list):
        elements = cast(list[object], value)
        if not elements:
            msg = f"{source}: {context} field {key!r} must not be an empty list"
            raise HopConfigError(msg)
        steps: list[str] = []
        for index, element in enumerate(elements):
            if not isinstance(element, str):
                msg = (
                    f"{source}: {context} field {key!r} element at index {index} "
                    f"must be a string, got {type(element).__name__}"
                )
                raise HopConfigError(msg)
            if not element.strip():
                msg = f"{source}: {context} field {key!r} element at index {index} must not be empty"
                raise HopConfigError(msg)
            steps.append(element)
        return tuple(steps)
    msg = f"{source}: {context} field {key!r} must be a string or list of strings, got {type(value).__name__}"
    raise HopConfigError(msg)
