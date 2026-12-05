# bubblewrap session backend

This guide sets up a backend that runs every session window in a [bubblewrap](https://github.com/containers/bubblewrap) (`bwrap`) sandbox. It starts in a fraction of a second, uses the host's own tools and dotfiles, and needs no image.

The sandbox is built the other way round from a container. A container sees nothing of the host except what you mount into it. This sandbox sees the whole host filesystem read-only, minus what you hide. That makes it good at stopping accidents: a stray `rm -rf ~`, a tool writing outside the project, a process killing your desktop. It is a weak boundary for code you don't trust, such as an autonomous agent. Read [What the sandbox can still reach](#what-the-sandbox-can-still-reach) before relying on it for that.

Inside the sandbox:

- the host filesystem is read-only, so the host's tools, dotfiles and `kitten` are all there
- the session root is writable
- writes elsewhere under `$HOME` land in a throwaway layer, except for the paths you bind back in
- the directories the script hides with `--tmpfs` are empty
- `$XDG_RUNTIME_DIR` is empty apart from the session's own bridge socket, so the Wayland, session D-Bus, ssh-agent and gpg-agent sockets are out of reach
- processes see only the sandbox's own processes, and can't signal yours
- the network is the host's, so `http://localhost:3000` links open in the host browser without `port_translate` / `host_translate`

## The wrapper script

Put the `bwrap` invocation in a script, so both prefixes are a one-liner:

```sh
#!/bin/sh
# ~/.local/bin/hop-bwrap <session_root> <command...>
root=$1
shift
exec bwrap --die-with-parent --unshare-pid --unshare-ipc \
  --ro-bind / / --dev /dev --proc /proc \
  --bind /tmp /tmp \
  --tmpfs "$XDG_RUNTIME_DIR" --unsetenv WAYLAND_DISPLAY --unsetenv DISPLAY \
  --overlay-src "$HOME" --tmp-overlay "$HOME" \
  --tmpfs "$HOME/.ssh" --tmpfs "$HOME/.gnupg" --tmpfs "$HOME/.aws" \
  --tmpfs "$HOME/.config/gh" --tmpfs "$HOME/.local/share/keyrings" \
  --tmpfs "$HOME/.mozilla" \
  --bind-try "$HOME/.zsh_history" "$HOME/.zsh_history" \
  --bind "$root" "$root" \
  --bind "$XDG_RUNTIME_DIR/hop/bridge$root" "$XDG_RUNTIME_DIR/hop-bridge" \
  --ro-bind "$HOME/.cache/hop/bridge-shim" "$(command -v hop)" \
  --chdir "$root" \
  "$@"
```

```sh
chmod +x ~/.local/bin/hop-bwrap
```

`--tmp-overlay` needs bubblewrap 0.10 or newer.

Bind mounts are stacked in order, so every `--tmpfs` and bind into `$HOME` has to come after the `--tmp-overlay` line.

The `--tmpfs` lines are a deny list: anything not on it is readable. Audit your own home for credentials and add a line for each, using `--tmpfs` for a directory and `--ro-bind /dev/null <file>` for a file. Common ones besides those in the script:

- `~/.netrc`
- `~/.claude/.credentials.json`
- `~/.config/<tool>/` for CLIs that keep a token (cloud CLIs, package registries, `gh`, `glab`)
- browser profiles other than Firefox
- password-manager stores

Bind back only the paths that should outlive the window and that the host never runs code from. Your shell history file is fine. `~/.cache` is not: the host runs what's in the `uv`, `pip` and `pre-commit` caches and in editor plugin directories, so a writable bind turns them into a way to run code on the host.

zsh creates its history lock file next to the history file. That only works if the directory is writable, which the overlay provides. Binding just the history file into a read-only home leaves zsh unable to lock it.

## Backend config

```toml
# ~/.config/hop/config.toml
[backends.bwrap]
prepare = [
  'mkdir -p "$XDG_RUNTIME_DIR/hop/bridge"{session_root} ~/.cache/hop',
  'hop bridge shim --socket "$XDG_RUNTIME_DIR/hop-bridge/api.sock" > ~/.cache/hop/bridge-shim',
  'chmod +x ~/.cache/hop/bridge-shim',
]
interactive_prefix    = "hop-bwrap {session_root}"
noninteractive_prefix = "hop-bwrap {session_root}"
```

There's no `activate`, so auto-detect skips this backend. To sandbox a project, turn it on in that project's `.hop.toml`:

```toml
[backends.bwrap]
activate = "true"
```

Or pin it for one session with `hop --backend bwrap`.

bwrap doesn't allocate a TTY, so both prefixes are the same command.

## The bridge

`prepare` writes the [bridge shim](devcontainer.md#4-optional-enable-the-bridge-for-editor-plugins) with the in-sandbox socket path baked in. It also creates the session's bridge directory, because the script bind-mounts that directory and hopd may not have created it yet when the first window starts. hopd then opens the socket inside it. The script mounts the shim over the host's `hop`, so `hop` inside the sandbox reaches the host through `$XDG_RUNTIME_DIR/hop-bridge/api.sock`. Only this session's socket directory is mounted. `$XDG_RUNTIME_DIR/hop` itself stays hidden, because it holds every session's kitty remote-control socket, and with those a sandboxed process could launch commands on the host.

## What the sandbox can still reach

- **Everything readable in your home that the script doesn't hide.** This is the main difference from a container, where a secret is out of reach unless you mount it.
- **kitty's environment.** bwrap passes it through unchanged, including any tokens exported in it. Drop variables with `--unsetenv NAME`, or start from nothing with `--clearenv` plus `--setenv` for what the shell needs (`HOME`, `PATH`, `SHELL`, `TERM`, `USER`).
- **Every service on the host's network,** including those listening only on `localhost`.
- **The X11 socket.** It's both a file under `/tmp/.X11-unix` and an abstract socket tied to the network namespace. An X client can read and inject keystrokes in other X apps.
- **The system D-Bus,** at `/run/dbus/system_bus_socket`, limited by polkit.
- **The project directory, read-write.** The host later runs code from it: git hooks and `.git/config`, `.envrc`, `Makefile`, `node_modules/.bin`. A container backend has the same exposure for whatever it mounts read-write.

`--unshare-net` closes the network and the X11 abstract socket. It also leaves the sandbox with nothing but its own loopback interface, and servers inside the sandbox become unreachable from the host browser, which no translate command can fix.

## Each window is its own sandbox

A container backend runs one long-lived container that every window `exec`s into. Here, every window and every file check hop runs starts its own `bwrap`. The sandboxes share whatever is bind-mounted, and nothing else:

- **`/tmp` is the host's.** Pasting an image writes it to `/tmp/hop-paste-*.png` in one `bwrap` call and pastes the path into a window running in another. With a `--tmpfs /tmp` each call would get its own empty `/tmp` and the pasted path wouldn't exist. To keep `/tmp` private to the session, bind a per-session host directory there instead.
- **Overlay writes are per window.** A file one window writes to `$HOME` outside the bound paths is invisible to the other windows, and it's gone when the window closes.
- **Processes are per window.** `--unshare-pid` gives each window its own process namespace, so windows can't see or signal each other's processes.

## Clipboard

With the Wayland socket hidden, `wl-copy` and `wl-paste` can't reach the compositor. The script unsets `WAYLAND_DISPLAY` so tools stop trying it. It unsets `DISPLAY` too, so they don't fall back to `xclip` over the X11 socket, which is reachable but shouldn't be relied on (see [What the sandbox can still reach](#what-the-sandbox-can-still-reach)).

That leaves OSC 52: an editor writes the clipboard as an escape code, and kitty applies it to the host clipboard. Point Neovim (0.11 or newer) at it when there's no display:

```vim
if empty($WAYLAND_DISPLAY) && empty($DISPLAY)
  let g:clipboard = 'osc52'
endif
```

Paste reads the clipboard over OSC 52 too, which needs `[clipboard].allow_read` (see [The terminal](#the-terminal)).

## The terminal

Hop's kitty accepts remote control only over the session's socket, never as escape codes written to the terminal, and the script keeps that socket hidden. A sandboxed process can still use what kitty does allow from the terminal:

- **Clipboard reads.** With `[clipboard].allow_read` on (the default), it can read your clipboard over OSC 52 without a prompt.
- **Links.** It can print links that open in the host browser or editor when you click them.
