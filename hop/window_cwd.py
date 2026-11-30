from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urlparse


@dataclass(frozen=True, slots=True)
class WindowCwd:
    """Where a kitty window is, as two cwds that disagree for container/ssh backends.

    ``process`` is the cwd of the process kitty launched in the window: for a
    container or ssh backend that's the host-side ``podman exec``/``ssh``,
    stuck in its launch directory. ``reported`` is the cwd the window's shell
    last reported with OSC 7 (kitty's shell integration does, at each prompt);
    the shell runs inside the backend, so it's an in-backend path that follows
    ``cd``.
    """

    process: str | None = None
    reported: str | None = None

    @classmethod
    def of(cls, window: Any) -> WindowCwd:
        reported = window.screen.last_reported_cwd
        return cls(process=window.cwd_of_child, reported=path_from_osc7_url(reported) if reported else None)

    def as_kitten_arg(self) -> str:
        return json.dumps([self.process, self.reported])

    @classmethod
    def from_kitten_arg(cls, arg: str) -> WindowCwd:
        process, reported = json.loads(arg)
        return cls(process=process, reported=reported)


def path_from_osc7_url(url: bytes) -> str:
    # kitty's shell integration sends ``kitty-shell-cwd://`` with the path
    # unescaped; other shells send a percent-encoded ``file://`` URL.
    text = url.decode()
    if text.startswith("kitty-shell-cwd://"):
        return "/" + text.split("/", 3)[3]
    return unquote(urlparse(text).path)
