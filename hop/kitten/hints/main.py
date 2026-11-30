from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

# kitty's bundled build ships a hermetic Python: `site` is stripped and sys.path
# starts empty, so it never reads the site-packages `hop` was installed into.
# (The Fedora system kitty uses the system Python and does, which is why this
# only broke after switching kitty builds.) This file always lives at
# hop/kitten/hints/main.py, so the directory holding the `hop` package is three
# parents up — put it on sys.path so the import resolves under any kitty build.
_HOP_PARENT = str(Path(__file__).resolve().parents[3])
if _HOP_PARENT not in sys.path:
    sys.path.insert(0, _HOP_PARENT)

# handle_result runs in the long-lived kitty boss process, which caches
# `hop.*` imports in sys.modules. When we detect we're inside a kitty boss
# (kitty's C extension is loaded), drop the cached hop modules so source edits
# are picked up without requiring a kitty restart. Outside that context (e.g.
# pytest) leave sys.modules alone — clearing it would break other tests that
# already imported hop modules.
if "kitty.fast_data_types" in sys.modules:
    for _hop_module in [n for n in list(sys.modules) if n == "hop" or n.startswith("hop.")]:
        sys.modules.pop(_hop_module, None)

from hop.focused import session_paths_exist  # noqa: E402
from hop.kitten.dispatch import configure_logger, dispatch_selected_match  # noqa: E402
from hop.targets import existing_visible_output_targets  # noqa: E402
from hop.window_cwd import WindowCwd  # noqa: E402


def mark(text: Any, args: Any, Mark: Any, extra_cli_args: Any, *unused_args: Any) -> Any:
    session_name, window_cwd_arg = extra_cli_args
    window_cwd = WindowCwd.from_kitten_arg(window_cwd_arg)
    targets = existing_visible_output_targets(
        text, lambda candidates: session_paths_exist(candidates, session_name=session_name, window_cwd=window_cwd)
    )
    for index, match in enumerate(targets):
        yield Mark(index, match.start, match.end, match.selection, {})


def handle_result(  # noqa: PLR0913
    args: Any,
    data: Any,
    target_window_id: Any,
    boss: Any,
    extra_cli_args: Any,
    *unused_args: Any,
) -> None:
    log = configure_logger()
    listen_on = boss.listening_on or None
    _session_name, window_cwd_arg = extra_cli_args
    window_cwd = WindowCwd.from_kitten_arg(window_cwd_arg)
    log.info("handle_result: cwd=%r listen_on=%r", window_cwd, listen_on)
    for matched_text in data.get("match", ()):
        if not matched_text:
            continue
        dispatch_selected_match(
            matched_text,
            window_cwd=window_cwd,
            listen_on=listen_on,
            boss=boss,
        )
