# The `kittens.tui.handler` import only resolves inside kitty's bundled Python,
# where this file actually runs; pyright has no stubs for it.
# pyright: reportMissingImports=false, reportUnknownVariableType=false, reportUntypedFunctionDecorator=false

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from kittens.tui.handler import result_handler


def _ensure_hop_importable(kitten_path: str) -> None:
    """See ``hop/kitten/paste/main.py``: same loader, same fix."""

    root = str(Path(kitten_path).resolve().parents[3])
    if root not in sys.path:
        sys.path.insert(0, root)
    if "kitty.fast_data_types" in sys.modules:
        for name in [n for n in list(sys.modules) if n == "hop" or n.startswith("hop.")]:
            sys.modules.pop(name, None)


def main(args: list[str]) -> str:
    return ""


@result_handler(no_ui=True)
def handle_result(args: list[str], answer: str, target_window_id: int, boss: Any) -> None:
    _ensure_hop_importable(args[0])
    from hop.kitty import HINTS_KITTEN_PATH, session_name_from_listen_on
    from hop.window_cwd import WindowCwd

    window = boss.window_id_map[target_window_id]
    session_name = session_name_from_listen_on(boss.listening_on)
    assert session_name is not None, f"open-selection kitten loaded outside a hop session kitty: {boss.listening_on!r}"
    boss.run_kitten_with_metadata(
        "hints",
        ["--customize-processing", str(HINTS_KITTEN_PATH), session_name, WindowCwd.of(window).as_kitten_arg()],
        window=window,
    )
