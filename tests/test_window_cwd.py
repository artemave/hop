from hop.window_cwd import WindowCwd, path_from_osc7_url


class StubScreen:
    def __init__(self, last_reported_cwd: bytes | None) -> None:
        self.last_reported_cwd = last_reported_cwd


class StubWindow:
    def __init__(self, cwd_of_child: str | None, last_reported_cwd: bytes | None) -> None:
        self.cwd_of_child = cwd_of_child
        self.screen = StubScreen(last_reported_cwd)


def test_window_cwd_of_a_window_takes_the_process_and_reported_cwds() -> None:
    window = StubWindow("/host/launch", b"kitty-shell-cwd://box/workspace/sub")

    assert WindowCwd.of(window) == WindowCwd(process="/host/launch", reported="/workspace/sub")


def test_window_cwd_of_a_window_that_never_reported_has_no_reported_cwd() -> None:
    assert WindowCwd.of(StubWindow("/host/launch", None)) == WindowCwd(process="/host/launch")


def test_kitty_shell_cwd_url_path_is_taken_verbatim() -> None:
    assert path_from_osc7_url(b"kitty-shell-cwd://box/work/my dir%20x") == "/work/my dir%20x"


def test_file_url_path_is_percent_decoded() -> None:
    assert path_from_osc7_url(b"file://box/work/my%20dir") == "/work/my dir"


def test_window_cwd_round_trips_through_a_kitten_arg() -> None:
    for cwd in (WindowCwd(process="/host", reported="/workspace/my dir"), WindowCwd()):
        assert WindowCwd.from_kitten_arg(cwd.as_kitten_arg()) == cwd
