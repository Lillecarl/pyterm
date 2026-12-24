# pyterm

The terminal programs and libraries below, in one repository. Each directory
is a source, and each source also has a repository of its own, which josh
fills from this one: "The repository of each source", at the end, says how.

| source | its repository | upstream | job |
| --- | --- | --- | --- |
| `pymux` | Lillecarl/pymux | prompt-toolkit/pymux | arrange several terminals |
| `ptterm` | Lillecarl/ptterm | prompt-toolkit/ptterm | draw one with prompt-toolkit |
| `txterm` | Lillecarl/txterm | | draw one with Textual |
| `ptyhost` | Lillecarl/ptyhost | | run a program and carry its bytes |
| `pyte` | Lillecarl/pyte | selectel/pyte | parse, and hold a screen |
| `pysmithay` | Lillecarl/pysmithay | | a headless Wayland compositor, for GUI programs in a pane |
| `pyterm-pytest` | Lillecarl/pyterm-pytest | | the test equipment the suites share |
| `deferimport` | Lillecarl/deferimport | | make imports lazy, without a keyword |
| `ptkhx` | Lillecarl/ptkhx | | Helix's modal editing, for a prompt_toolkit buffer |
| `fairclock` | Lillecarl/fairclock | | deadlines that leave the machine's load out |

Each one's `main` is the export, and `archive/pre-josh/<branch>` holds every
branch it had before.

Two more directories are labs, with no repository of their own and no gate:
`tether`, a messaging library of lanes over any reliable transport, under a
placeholder name (Lillecarl/pyterm#1108), and `zmqlab`, the ZeroMQ experiment
it grew from (Lillecarl/pyterm#1107).

**prompt-toolkit is not in this repository.** Every patch to it has to be one
upstream could take, so it stays a branch of a fork of upstream's own
repository,
`render-performance` of Lillecarl/python-prompt-toolkit. `flake.lock` pins
it, beside nixpkgs and pyproject.nix. A checkout of it at `./prompt-toolkit`,
which git ignores, takes the place of the pin, so an edit there reaches the
next build. `nix/compat.nix` says how.

Each source carries its own `package.nix`. That file holds the package and
the tests that judge it, and nothing else. Sibling packages arrive as
arguments rather than paths, and built here it takes the directories next
to it.

The root owns the assembly. It names the tests, and it holds the dev shell.

**`docs/the-model.md` says what the six are, in one place**: the words we use
for each thing, what each layer holds, and how one keystroke and one frame
travel through all of them. Read it before a conversation about architecture,
because several words here mean two things -- "window", "screen", "layout" and
"terminal" each name something in pymux and something else in prompt_toolkit.

## Getting a checkout

    jj git clone --colocate git@github.com:Lillecarl/pyterm.git
    cd pyterm

To work on prompt-toolkit as well, clone it into the ignored directory:

    jj git clone --colocate --branch render-performance \
      git@github.com:Lillecarl/python-prompt-toolkit.git prompt-toolkit

## Building

    nix build --file . pymux    # or pyte, ptterm, prompt-toolkit
    nix-shell                   # pymux and the test dependencies

`default.nix` is the whole definition. `shell.nix` and `flake.nix` only call
into it. `flake.lock` is the one lock, and `nix/compat.nix` reads it for a
build from the file through flake-compatish. `default.nix` takes `pkgs`, so
a caller with a nixpkgs of their own passes it and gets one nixpkgs, not two.

Each source's `package.nix` holds its package alone. The suites that judge
it live in that repository's `nix/checks.nix`, which declares its own inputs,
so a package definition does not name the six terminal emulators and two
display servers that only a test needs.

A build reads the tree as it is on disk, so an edit builds without a commit.
Each source picks its own files with `lib.fileset`, so a `result` link or a
cache beside them changes no store path, and a build here gives what CI gives.

**A flake is not first class here.** `flake.nix` exposes the packages, the
dev shell and the home-manager module, so that somebody can install pymux
with one command and configure it, and nothing else. The checks are not
there on purpose: a flake evaluates purely, so the knobs below that
narrow a run would be invisible to it. Build and test from the file.

The checks are no attribute of the flake. They are an attribute of
`default.nix` that the file build reaches, so a person with no flake
reaches the same things.

**A flake build always takes prompt-toolkit at its pin.** A flake copies only
what git tracks, so it never sees the ignored `./prompt-toolkit`, and its pure
evaluation means `builtins.getEnv` sees nothing.

### What `default.nix` holds

Each source is an attribute of its own, and so are these:

    nix build --file . prompt-toolkit     # the fork, from ./prompt-toolkit or the pin
    nix build --file . pyte-rs            # pyte's Rust kernels
    nix build --file . prompt-toolkit-rs  # prompt-toolkit's Rust kernels
    nix build --file . pymux-rs           # pymux's image kernels
    nix build --file . devEnv             # the virtualenv of the dev shell and the suites
    nix build --file . shell              # the dev shell itself
    nix build --file . docs.pymux         # one source's docs site
    nix build --file . aimock             # the mock model API the agent CLIs talk to
    nix build --file . qutebrowser        # our qutebrowser fork, which pymux-browsers drives
    nix run --file . prompt-toolkit-ci    # prompt-toolkit's own CI, on the checkout

`prompt-toolkit-pyrefly` is a stricter typing pass over the changed code of the
prompt-toolkit checkout, and `prompt-toolkit-review` judges one upstream pull
request, base against head. Like `prompt-toolkit-ci` they are programs that
judge the checkout as it is, not sandbox verdicts. `homeManagerModules` holds
the module the next section describes. `scopes` holds the whole collection once
per interpreter: `scopes.python315.pymux` is pymux on Python 3.15.

A python set outside this repository takes the collection with the builders:
`mkPythonSet` and `mkProject` build the set, `overlay` adds this collection's
packages to it, and `nixpkgsRootsOn` names what they need from nixpkgs on one
interpreter. That one is `nixpkgsRootsFor` with `projectRoots`, the directories
of every `pyproject.toml` here, and `suppliedNames`, the packages this
collection supplies and nixpkgs must not.

## Configuring pymux with home-manager

pymux reads `$XDG_CONFIG_HOME/pymux/pymux.conf` at startup, and `~/.pymux.conf`
after it: one command per line, the shape of
`pymux/examples/example-config.conf`. `nix/home-manager.nix` writes the first
of those, so it is generated and not placed by hand.

It is a plain module file, so a path is the whole import:

    imports = [ /path/to/pyterm/nix/home-manager.nix ];

`flake.nix` names the same file as `homeManagerModules.default`, for a person
who takes this repository as a flake input:

    pyterm.url = "github:Lillecarl/pyterm";

Nothing has to be asked for by name. The default of the module's `package`
option builds pymux out of the source the module came from.

Three options carry the configuration:

    programs.pymux = {
      enable = true;
      settings = {
        prefix = "C-a";
        base-index = 1;
        mode-keys = "vi";
        status-left = "[#h:#S] ";
      };
      clientSettings = {
        theme = "base16:gruvbox-dark-hard";
      };
      extraConfig = ''
        bind-key "|" split-window -h
        bind-key "-" -- split-window -v
      '';
    };

`settings` writes one `set-option` line for each entry, under pymux's own
names, which are the ones in `pymux/pymux/options.py`. There is no typed
option per setting, because that list already exists and a second one here
would go stale. `true` and `false` become `on` and `off`, a number becomes
itself, a string is quoted, and `null` writes no line at all.

`clientSettings` writes `set-client-option` lines, spelled the same way.
**Those belong to the terminal a person is sitting at, not to the server**:
the theme, and whether it is drawn the other way round. Only a client can
know what its terminal is, so the client reads this file itself and tells
the server what it says. Over SSH that means the theme is the one on the
machine in front of you while the panes still run on the other one.
Lillecarl/pyterm#225.

`extraConfig` is added after the settings. Key bindings go there: `bind-key`
takes a command and its own arguments, and a Nix option cannot spell that
better than the line itself does.

### How a key is written

Either way. `C-a` is the spelling tmux uses, and `ctrl+a` is the chord
spelling, where `+` joins the keys pressed together. `bind-key`, `send-keys`
and the `prefix` option all read both.

The chord spelling reaches keys the other one cannot name. `ctrl+home`,
`shift+f5` and `ctrl+shift+end` are three, and there are twenty-two more:
tmux's table here writes out ctrl on the four arrows and on no other key
that a terminal spells out. `send-keys C-Home` used to type the six letters
into the pane, because a name that reads as nothing is sent as the text it is.

    bind-key ctrl+home  send-keys C-Home
    send-keys ctrl+shift+end
    send-keys escape a            # two presses, in order

`pymux/pymux/key_spelling.py` holds the grammar, and
`pymux/tests/test_key_spelling.py` walks every name the older spelling reaches
and re-spells it, so the two say the same thing.

`compose-key` opens a box that completes those names and sends the key to the
pane. It is for a keyboard that cannot type the key at all: a laptop with no
Home key, no Insert and no function row. It has no key of its own, so bind one:

    bind-key k compose-key

`checks.pyterm-home-manager` judges the module. Nix writes the file it
generates, and pymux reads it through the same `source-file` a real startup
runs, then says what each value became.

## Attaching to a server on another machine

    pymux -S ssh://dynhetz attach
    pymux -S ssh://carl@dynhetz:2222/tmp/pymux.sock.carl.0 attach
    pymux -S ssh://dynhetz list-sessions

The panes run there and are drawn here. **The server gains nothing and knows
nothing about this**: it keeps its unix socket, and openssh carries that socket
over a channel of its own, `direct-streamlocal@openssh.com`, which `asyncssh`
opens with `conn.open_unix_connection(path)`. So the far side is a stock sshd
and the packets are the same packets. Lillecarl/pyterm#92.

**Why not `ssh host -t pymux attach`.** That starts a shell to start a client to
reach a socket on the far side, and the terminal in the middle is openssh's.
With the client opening the socket itself the pane is drawn here, so everything
this machine has stays reachable: its clipboard, its files, and the keyboard
that is really attached.

**Nothing to configure.** asyncssh reads the agent, the keys in `~/.ssh`, and
`known_hosts`, the way `ssh` does. There is no server mode, no keys of pymux's
own, and no authentication to design. The one thing pymux sets itself is the
keepalive, every fifteen seconds with three misses, because a client that waits
for its link has to learn that the link went.

**A link that drops is a pause.** The panes run on the other machine and they
survive, so the client shows what happened and opens the link again: half a
second, then a second, up to thirty, with jitter. Any key tries at once and `q`
leaves. A refused key, an unknown host key and a socket that is not there never
retry, because each of those is an answer the far machine gave and will give
again. A server that closes the connection never retries either: that is what a
detach is. Lillecarl/pyterm#258.

**Nothing runs on the other machine.** Not a shell, not a pymux, not even to
find out which socket to open. `ssh://host` with no path lists the sockets over
SFTP, which is a subsystem sshd provides itself, filters the listing to the ones
that really are sockets, and takes the newest — which is what `pymux attach`
with no `-S` means on this machine, and for the same reason: nothing writes to a
socket file after the bind, so its time is the time the server started. The user
is the one that was really authenticated, so `~/.ssh/config` naming a different
one is already applied.

A machine whose sshd offers no SFTP falls back to `/tmp/pymux.sock.<user>.0`,
where the first server of a user listens. Name the path when that is wrong.

**It attaches; it does not start anything.** `ssh://` names a machine that is
already running a server. Spawning one is the other half of
Lillecarl/pyterm#92.

## Watching a pane in a browser

    pymux -S /tmp/pymux.sock.carl.0 web
    pymux -S /tmp/pymux.sock.carl.0 web --port 9000 --allow-input

It prints a URL with a token in it. **Showing only**, until
`--allow-input`: the guard is the server's, not the page's, so a viewer that
sends keys without it is refused rather than ignored. `--bind` takes an
address, and anything but `127.0.0.1` lets another machine reach the terminal
with the token as the only guard and no TLS unless something else adds it.

**The server never imports a web library.** `pymux web` runs beside a server and
reaches it over the ordinary socket, one stream per viewer, so the web half is
an extra (requires Python >=3.14; pymux is not on PyPI, install via Nix):

    nix build --file . pymux-web

which is a second attribute rather than a flag on `pymux`, because somebody
installing a terminal multiplexer should not get a web server they did not ask
for. A missing extra says which extra rather than raising `ImportError` at
somebody.

**A caller with a front end of its own needs none of it.** `stream-pane` is the
socket packet the adapter itself sends, and `libpymux` has it: frames in, keys
out, no HTTP anywhere.

    nix build --file . pymux-element

That is `<pymux-pane>` as an npm package — the custom element the page uses,
written in TypeScript and compiled at build time, with the declarations
generated beside it. It needs no `unsafe-inline`, because every rule it draws
goes through the CSSOM. Lillecarl/pyterm#463, Lillecarl/pyterm#468.

## Driving pymux from an agent

    nix run --file . pymux-mcp                  # an MCP server on stdio
    nix run --file . pymux-mcp -- --openapi     # its operations as OpenAPI 3.1

`pymux-mcp` gives an agent two MCP tools, whatever the number of
operations: a harness sends every tool's definition on every turn. `pymux`
runs one operation, and `pymux_describe` lists them or answers one's JSON
Schema. It lives in `pymux/pymux-mcp/`, over libpymux alone.

`.mcp.json` here starts it for Claude Code in this checkout, and
`.claude/settings.json` allows it. Lillecarl/pyterm#762.

## AI plugins

    pymux.withPlugins (ps: [ ps.pymux-ai ])

`pymux-ai` holds pymux's plugins that ask a model about what a pane
shows. A plain pymux has none of them. The first, the Claude Code
encourager, asks Claude Haiku whether a Claude Code agent that stopped
could have gone on alone, and if so types the next step for it. It
lives in `pymux/pymux-ai/`, over aid's model transports: aid's
`nix/python-overlay.nix` supplies `aid-agent`. Lillecarl/aid#75.

## Tests

A package exposes its own tests through `passthru.checks`. This repository gives
them names, because a test of ptterm against kitty is a test of ptterm, and the
run needs the ptterm that this collection assembled:

    nix build --file . checks.pyte-unit     # the screen, and nothing but python
    nix build --file . checks.pyte-ruff     # the lint rules, the layout, the future import
    nix build --file . checks.pyte-xcms     # colour specs, against the real Xlib
    nix build --file . checks.pyte-xterm-tables # character sets, against xterm's charsets.h
    nix build --file . checks.pyte-key-panel # the key encoder, against kitty, Ghostty and WezTerm
    nix build --file . checks.pyte-rs-unit  # pyte's suite, on the Rust row
    nix build --file . checks.pyte-rs-parity # the Rust kernels, against the Python they replace
    nix build --file . checks.pyte-rs-lint  # their Rust, by rustfmt and clippy
    nix build --file . checks.prompt-toolkit-unit # the suite prompt-toolkit ships
    nix build --file . checks.prompt-toolkit-rs-unit # the same, on the Rust row
    nix build --file . checks.prompt-toolkit-rs-parity # its kernels, against the Python
    nix build --file . checks.prompt-toolkit-rs-lint # their Rust, by rustfmt and clippy
    nix build --file . checks.ptyhost-unit  # real programs on real ptys
    nix build --file . checks.ptyhost-ruff  # the lint rules, the layout, the future import
    nix build --file . checks.ptterm-unit   # nothing but python
    nix build --file . checks.ptterm-rs-unit # the same, on pyte's Rust row and kernels
    nix build --file . checks.ptterm-ruff   # the lint rules, the layout, the future import
    nix build --file . checks.ptterm-panel  # against seven other terminals
    nix build --file . checks.ptterm-esctest # the conformance suite, on a pty
    nix build --file . checks.ptterm-vterm  # the test suite of libvterm
    nix build --file . checks.ptterm-vttest # every screen vttest draws
    nix build --file . checks.ptterm-instructions # what parsing costs, in instructions
    nix build --file . checks.ptterm-footprint # what a scrollback costs to hold
    nix build --file . checks.txterm-unit   # the Textual widget, drawn and driven
    nix build --file . checks.txterm-ruff   # the lint rules, the layout, the future import
    nix build --file . checks.txterm-esctest # the same suite, in a Textual pane
    nix build --file . checks.pymux-unit
    nix build --file . checks.pymux-ruff   # the lint rules, the layout, the future import
    nix build --file . checks.pymux-types  # the types, by a static checker
    nix build --file . checks.pymux-wayland # the compositor for panes with no display
    nix build --file . checks.pymux-firefox # a real Firefox in a window pane, switched away and back (not a gate)
    nix build --file . checks.pymux-browsers # pymux-mcp drives a real Chromium, headless and in a window pane
    nix build --file . checks.pymux-audio  # sound, through a real PipeWire
    nix build --file . checks.pymux-openssh # the ssh:// client, against a real sshd
    nix build --file . checks.pymux-rs-parity # the image kernels, against the Python
    nix build --file . checks.pymux-rs-lint # their Rust, by rustfmt and clippy
    nix build --file . checks.pymux-frame   # what a frame costs, in instructions
    nix build --file . checks.pymux-images  # what images cost, in instructions
    nix build --file . checks.pymux-leaks   # what is still alive after a teardown
    nix build --file . checks.pymux-busy    # what a pane nobody looks at costs
    nix build --file . checks.pymux-keystroke # a keystroke, in instructions
    nix build --file . checks.pymux-latency # the same keystroke, in milliseconds
    nix build --file . checks.pymux-turns   # the same keystroke, in loop turns
    nix build --file . checks.pymux-scrolling.run # a wheel step beside a streaming pane, in milliseconds (not a gate)
    nix build --file . checks.pymux-profile # where the time of a frame goes
    nix build --file . checks.pymux-loop-stalls.run # how late the loop runs while a window pane plays video (not a gate)
    nix build --file . checks.pymux-profile-starts # that the profiler still runs
    nix build --file . checks.pymux-pty     # a real pty, a server and a client
    nix build --file . checks.pymux-integrated # the same, in one process
    nix build --file . checks.pymux-esctest # the conformance suite, in a pane
    nix build --file . checks.pymux-vterm   # the same libvterm suite, through pymux
    nix build --file . checks.pymux-tmux-corpus # real tmux configuration files, read by pymux
    nix build --file . checks.pymux-pictures # a picture of a real terminal
    nix build --file . checks.pymux-vttest-pictures # the same, of vttest
    nix build --file . checks.pymux-image-exercise # an image moved and resized, step by step
    nix build --file . checks.pymux-chrome-pictures # what pymux draws around a pane
    nix build --file . checks.pymux-theme-pictures # every theme, in six terminals
    nix build --file . checks.pymux-window-pane-pictures # a Wayland window in a pane
    nix build --file . checks.pymux-upgrade-pictures # every view, before and after upgrade-server
    nix build --file . checks.pymux-terminal-state # each terminal's modes, attached and after a detach
    nix build --file . checks.pymux-scenarios # yazi and claude-code, bare and in a pane
    nix build --file . checks.pymux-element  # what <pymux-pane> decides, in node
    nix build --file . checks.pysmithay-unit # the compositor, against real Wayland clients
    nix build --file . checks.pysmithay-rust # its Rust's tests: the compositor's core and its socket protocol
    nix build --file . checks.pysmithay-lint # its Rust, by rustfmt and clippy
    nix build --file . checks.pysmithay-ruff # its Python's style
    nix build --file . checks.pyterm-pytest-unit # the equipment the suites share
    nix build --file . checks.pyterm-pytest-ruff # its style
    nix build --file . checks.deferimport-unit # lazy imports, against 3.15's own answers
    nix build --file . checks.deferimport-unit-315 # the same, on 3.15
    nix build --file . checks.deferimport-ruff # its style
    nix build --file . checks.deferimport-nixpkgs # what deferimport/overlay.nix gives a project
    nix build --file . checks.deferimport-nixpkgs-315 # the same, on 3.15
    nix build --file . checks.deferimport-nixpkgs-311 # the same, on 3.11, its floor
    nix build --file . checks.deferimport-nixpkgs-312 # the same, on 3.12
    nix build --file . checks.deferimport-nixpkgs-313 # the same, on 3.13
    nix build --file . checks.ptkhx-unit # Helix's keymap, on ptkhx (PTKHX_TESTS narrows it)
    nix build --file . checks.ptkhx-oracle # the same cases through real Helix on a pty
    nix build --file . checks.ptkhx-ruff # its style
    nix build --file . checks.fairclock-unit # fair deadlines (FAIRCLOCK_TESTS narrows it)
    nix build --file . checks.fairclock-ruff # its style
    nix build --file . checks.tether-unit # lanes, kinds, calls, topics, dispatch and push over every carrier, and the handover (TETHER_TESTS narrows it)
    nix build --file . checks.tether-session # sessions over every carrier (TETHER_TESTS narrows it)
    nix build --file . checks.tether-fuzz # channels, calls and handovers at random moments while carriers are cut
    nix build --file . checks.tether-ruff # its style
    nix build --file . checks.zmqlab-unit # the ZeroMQ lab's findings
    nix build --file . checks.zmqlab-ruff # its style
    nix build --file . checks.pymux-ai-unit # the encourager, with a model that answers from a list (PYMUX_AI_TESTS narrows it)
    nix build --file . checks.pymux-ai-ruff # its style
    nix build --file . checks.aimock-fixtures # the mock model API answers every wire format
    nix build --file . checks.pyterm-home-manager # the module, judged by pymux
    nix build --file . checks.pymux-renice # `pymux renice` in a vivarium guest, with sudo
    nix build --file . checks.pymux-polkit # the polkit agent against the real polkitd, in a vivarium guest
    nix build --file . checks.pyterm-sources-in-step # each source's copies of nix/shared
    nix build --file . checks.pyterm-one-suite-nix # prompt-toolkit's copy of suite.nix
    nix build --file . checks.pyterm-readme-names # this file names every check and attribute
    nix build --file . checks.all            # every one that is a gate

Every run happens in the build sandbox. The ptys, the sockets and the processes
live and die inside it, so nothing of a run reaches the machine.

### A check is two derivations

Nix takes the output of a build that failed away. So a suite that fails the
build leaves nothing to look at, and every artifact it made has to be fetched
by running it again. That is backwards: the run that failed is the one whose
output somebody wants.

So `checks.<name>` is the **verdict**, and `checks.<name>.run` is the **run**
it judges. The run does not fail because the suite failed; its output holds the
log, whatever the suite wrote, and `status`, the exit code. The verdict reads
`status`, fails when it is not zero, prints the tail of the log and names the
run.

    nix build --file . checks.pymux-esctest.run
    less result/esctest.log

The run can still fail, and must. Only the exit code of the suite is caught:
setup runs before the guard, so a missing input is still loud.

One cost, and it is real: a red run is a build that succeeded, so nix caches
it. Running it again gives the same stored failure until an input changes.
`--rebuild` is the way to make it run again.

`checks.all` is every gate at once, and `checks.all.run` is the report: each
suite's output linked by name, and a summary of how each one ended. Twelve
are left out of it, and none of the twelve is a gate: the fuzz hunt, the
vttest walk, the picture sets of chrome, window panes, themes and vttest,
the image exercise, the latency and profile instruments, the scenarios, the
wire measurement, and the roaming property tests.

### Narrowing a run

Several checks read the environment. That needs impure evaluation, which a
build from a file does and a flake does not:

    PYMUX_TESTS=tests/test_sixel_encoder.py nix build --file . checks.pymux-unit
    PYTE_TESTS=tests/test_scroll.py nix build --file . checks.pyte-unit
    PROMPT_TOOLKIT_TESTS=tests/test_layout.py nix build --file . checks.prompt-toolkit-unit
    PTTERM_TESTS=tests/test_the_widget.py nix build --file . checks.ptterm-unit
    TXTERM_TESTS=tests/test_drawing.py nix build --file . checks.txterm-unit
    PTTERM_FUZZ=20000 nix build --file . checks.ptterm-fuzz
    PYMUX_PTY_CHECKS=a_pane_that_changes_nothing nix build --file . checks.pymux-pty
    PYMUX_ESCTEST_INCLUDE=BSTests nix build --file . checks.pymux-esctest
    PTTERM_ESCTEST_INCLUDE=BSTests nix build --file . checks.ptterm-esctest
    TXTERM_ESCTEST_INCLUDE=BSTests nix build --file . checks.txterm-esctest
    PTTERM_VTERM_INCLUDE=movecursor nix build --file . checks.ptterm-vterm
    PTTERM_VTTEST_INCLUDE='^4 ' nix build --file . checks.ptterm-vttest.run
    PYMUX_VTERM_INCLUDE=unicode nix build --file . checks.pymux-vterm
    PYMUX_PICTURES=underlines nix build --file . checks.pymux-pictures
    PYMUX_VTTEST_INCLUDE='^9 ' nix build --file . checks.pymux-vttest-pictures
    PYMUX_VTTEST_TERMINALS=xterm,foot nix build --file . checks.pymux-vttest-pictures
    PYTE_HYPOTHESIS_SEED=1743 nix build --file . checks.pyte-roaming

**A property test draws the same examples every run here.** `checks.pyte-unit`
and `checks.pymux-unit` both load hypothesis's pinned profile, so a green gate
means the same thing twice. `checks.pyte-roaming` runs pyte's property tests
off a fresh seed and is not a gate. It takes the clock for its seed, so each
build is a new hunt, and `PYTE_HYPOTHESIS_SEED` names one that a person wants
back. pymux has no hunt of its own yet; `--hypothesis-profile=roaming` is the
same thing by hand.

**A test lives with the code it judges.** The tests that drive a screen and
read its cells back are `pyte`'s, and there are about ninety files of them:
`checks.pyte-unit` is the one to run while working on the screen, and
`checks.pyte-xcms` starts an Xvfb and reads a colour spec with the real Xlib,
because `pyte/xcms.py` is a port of the colour management of Xlib and only the
original says whether the port is right.

What is left in ptterm judges the widget. The suite is two checks, split by
what each test needs. Seventeen of its thirty-six files need nothing but
python, and `checks.ptterm-unit` is those; it pays for none of the emulators.

`checks.ptterm-panel` reads a screen back from kitty, libvterm, WezTerm,
Alacritty, Ghostty and xterm.js, and judges the screen of ptterm against them.
It also runs xterm itself, on an Xvfb of its own, and reads that screen back
with DECRQCRA. xterm answers a character and no attribute, so it takes no part
in the vote: `ptterm/tests/DEVIATIONS.md` says where it answers instead.

The three suites that drive a program on a pty stay with ptterm as well:
esctest, vttest and the test files of libvterm all read the screen back through
a real fork, so they judge a screen on a pty, and the lowest layer that has
both is the widget.

No file is listed anywhere. A test belongs to the group whose oracle it
imports, and `ptterm/tests/conftest.py` reads that from the source before
pytest imports anything. So a new test lands in the right group by writing the
import it needs. Nothing in the unit group may skip, because a test that needs
an oracle and lands there would find nothing, skip, and pass in silence.

`checks.pymux-pty` and `checks.pymux-integrated` run the same end to end test
over the two routes that carry the packets between a client and a server. The
first one starts a server daemon on a unix socket and attaches a client to it.
The second one runs `pymux integrated`, where the server and the client are one
process and the packets go through queues. A client that connects to a socket
reaches whatever server holds it, which can be an older build; the integrated
client reaches the server that the command started and nothing else. The two
runs together say which side a fault is on.

The routes differ in one thing besides the transport. An integrated server
draws on the terminal it runs in, so a client cannot attach over the socket it
binds for commands, and a check that puts two terminals on one session is a
socket-route check. `check_second_terminal` says what each route answers a
second terminal.

`checks.pymux-pictures` is the only check that gets past the cell. It runs a
real terminal emulator on a display server of its own, plays a program in it
twice — once bare and once in a pymux pane that covers every cell — and
subtracts one screenshot from the other. Two bugs got past every other check we
have that way: a cursor stopped blinking, and an underline appeared where none
belonged. Its result is a directory, so a run always leaves its pictures behind
at `result/<terminal>/<fixture>/{bare,pymux,difference}.png`. Each terminal
takes its pictures in a derivation of its own,
`checks.pymux-pictures.shots.<terminal>`, so the three run at once, and the
check judges them together.

It runs two seats. xterm speaks X and nothing else, so there is an Xvfb. foot
speaks Wayland and nothing else, so there is a [cage](https://www.hjdskes.nl/projects/cage/),
a kiosk compositor that gives its one window the whole output. Wayland is the
better shape for this work: one window, no decoration, nothing to find, and
`grim` takes the output. The X seat has to find its window among the ones that
ran before it.

Two terminals are never compared against each other. Each draws its own glyphs
from its own font stack, so a difference between two of them says nothing.
What a second terminal adds is a second opinion on whether pymux changes what
that terminal draws.

### Reproducing a fault that only happens on your machine

A fixture written by hand can only hold what somebody thought to write, and
some programs cannot run in a build sandbox at all. Claude Code needs a login,
a project and your own configuration, and what it draws depends on all three.

So record it once, where it goes wrong, and replay the bytes:

    ptyhost-record --into pymux/tests/recordings --lines 24 --columns 80 \
        claude -- claude

`ptyhost-record` comes with ptyhost, so it runs wherever that package is
installed. The program behaves
normally: use it, reproduce the fault, and quit. A `claude.bin` in
`pymux/tests/recordings` then becomes a fixture called `recorded-claude`, and
`checks.pymux-pictures` plays it back bare and in a pane and subtracts the two
pictures.

    PYMUX_PICTURES=recorded-claude nix build --file . checks.pymux-pictures.run

**Read a recording before you commit it.** It holds whatever was on the
screen. `pymux/tests/recordings/README.md` says the rest.

pymux records from the inside too, and writes the same three files to
`~/.local/state/pymux/recordings`. Each command starts a recording, and the
same command stops it:

    record-pane [-t pane] [-i seconds] [name]       # one pane's program
    record-client [-t client] [-i seconds] [name]   # all pymux drew on a client

`record-export` turns either recording into something to show:

    record-export name                              # name.web.json
    record-export -F asciicast name                 # name.cast, asciicast v3

`pymux web` serves `/replay.html`, which plays a `.web.json` at the times it was
recorded. asciinema plays a `.cast`, and `--cast-version 2` writes one for
older players. An asciicast player draws no images. `-i` is the longest pause a
player shows.

Not every difference is a fault. A pane reads what a program asked for and
writes the request again in the form the terminal understands, so a pane can
draw more than that terminal draws on its own. xterm ignores `CSI 4:1 m` and
draws no underline; a pane turns the same request into `CSI 4 m`, which it does
draw, so 206 pixels differ there. foot reads the colon form itself, and its two
pictures are the same. Two seats, one answer: the difference belongs to xterm.
`pymux/tests/picture-differences.txt` records each difference that stands and
says why, and a run is judged against that list, so a regression and a fix are
both visible. Every run writes the list it saw beside its pictures, so writing
the list again is one command:

    nix build --file . checks.pymux-pictures.run
    cp result/picture-differences.txt pymux/tests/picture-differences.txt

`checks.ptterm-fuzz` hunts for deviations between ptterm and kitty. It is not a
gate: it finds them faster than they get fixed, and each one needs a decision
about whether to follow kitty or xterm. `checks.all` leaves it out.

`checks.ptkhx-hunt` hunts for differences between ptkhx and real Helix: random
key sequences, played in `hx` on a pty and in ptkhx. It is not a gate either,
for the same reason. Each example starts Helix and takes a second or two, so
`PTKHX_HUNT` sets how many, and `PTKHX_HUNT_SEED` draws another set, so several
hunts can run at once:

    PTKHX_HUNT=60 PTKHX_HUNT_SEED=7 nix build --impure --file . checks.ptkhx-hunt.run

[esctest2][esctest2] judges a terminal from the inside: it runs as a program in
that terminal, writes control sequences and reads the reports that come back.
Two checks run it, and the difference between them is the point.

`checks.ptterm-esctest` runs it on a pty of its own, with ptterm as the
terminal and nothing else around it. Five tests fail, and each names a real
difference between ptterm and xterm. `ptterm/tests/esctest-failures.txt`
records them.

`checks.pymux-esctest` runs it in a pane. Nine fail, because a pane is not a
window: it has no printer, no locator and no window to move, and its size comes
from the layout and not from the program inside it.
`pymux/tests/esctest-failures.txt` records those.

So what fails in a pane and not on a pty is what pymux puts around the
emulator, and what fails in both belongs to ptterm.
`ptterm/tests/DEVIATIONS.md` says what each name is.

Three tests run in neither. `NOT_OURS` in each driver names them: they ask
where the window is and whether it is iconified, and neither a widget nor a
pane has one. A pattern there that matches no test fails the check, so an
exclusion cannot go stale in silence.

Each check compares a run with its own list and complains at a difference in
either direction, so a regression and a fix are both visible. Every run writes
the list it saw and the log that says why, so reading the reasons and writing
the list again are the same command:

    nix build --file . checks.pymux-esctest.run
    less result/esctest.log
    cp result/failures.txt pymux/tests/esctest-failures.txt

A narrowed run is judged too. A name in the list that the regular expression
does not choose was never going to run, so it does not count as missing:

    PYMUX_ESCTEST_INCLUDE=ChangeColorTests \
        nix build --file . checks.pymux-esctest.run

[esctest2]: https://github.com/ThomasDickey/esctest2

### The screens of vttest

[vttest][vttest] is the other conformance program of Thomas Dickey, after Per
Lindberg wrote it in 1985. It is nothing like esctest2. esctest2 reads the
screen back with DECRQCRA and judges it, so it can be a gate. vttest draws a
screen and asks a person whether what they see is right.

So `checks.ptterm-vttest` judges no screen, and `checks.all` leaves it out. It
is a walker: it enters every menu item, answers every "Push <RETURN>", and
writes down what the screen held each time.

    nix build --file . checks.ptterm-vttest.run
    less result/screens.txt

What comes out is every screen vttest can draw, with the menu path that reached
it, the size of the screen, where the cursor stood, and which rows were drawn
twice as big. That last one matters: item 4 of the main menu is entirely about
rows of double size, and every cell in one looks ordinary in a text dump.

The verdict does judge the walk itself. A run that drew nothing fails, and so
does an exclusion in `NOT_OURS` that names no menu item.

Two items need a person and `NOT_OURS` names them: the keyboard test reads keys
one at a time, and the setup menu changes what the run after it does.

**Never send a key before the prompt is on the screen.** `holdit()` in vttest's
`unix_io.c` throws away everything waiting on the input before it prints "Push
<RETURN>", so a key sent early is a key that vanishes.

### A picture of vttest

The walk above stops at the cell. It says what ptterm holds, which is not what
a terminal paints, and item 4 of vttest is exactly the case where the two come
apart: a row of double size holds ordinary cells.

`checks.pymux-vttest-pictures` gets past that. The walker also passes every
byte vttest wrote to the terminal it runs in, so vttest draws on a real
terminal while the same bytes go into the ptterm model that says when a screen
is finished. The walk then stops at each screen and a harness outside takes its
picture. It runs twice, once with a pymux pane in the chain and once without
one, and subtracts the pairs.

    nix build --file . checks.pymux-vttest-pictures.run
    ls result/xterm/bare result/xterm/pymux result/xterm/differ

The two runs have to draw the same screens or no picture of one lines up with a
picture of the other, so the check compares the two lists of menu paths first
and fails on that rather than on a pixel count. The walk is what makes that
possible: two runs of it write the same list.

xterm is the seat, which is the other way round from the pictures above. It is
the only one of the three terminals here that draws a double sized line at all:
foot draws every "ESC # 6" row ordinary and says nothing, and kitty logs
"Unhandled Esc # code" for each of them.

`tests/vttest-picture-differences.txt` records each difference that stands and
says why, and a run is judged against it in both directions.

**It is not a gate yet, and it should not be made one yet.** The chain is
proven: three runs of the default item give the same verdicts, and the first
outing found three faults that no other check here can see. The judging is not
proven. Item 2 of the main menu still flaps, because one of those faults is a
single change at a fixed moment after a screen is drawn, so whether a
measurement holds it depends on when the measurement starts. A check that
flaps is worse than no check.

[vttest]: https://invisible-island.net/vttest/

### The test suite of libvterm

`checks.ptterm-vterm` is the other way round from a judge. libvterm already
answers for ptterm in `checks.ptterm-panel`: the same bytes go into both and
the two screens are compared. libvterm also ships 43 test files and a runner
that drives them against any program, so its suite can judge ptterm.

Nothing in libvterm changes. `t/run-test.pl` takes the program to drive, and
`ptterm/tests/vterm_harness.py` is that program: it speaks the protocol of
`t/harness.c` with ptterm behind it.

A file is the unit that can be left out. The runner compares the lines a
harness emits against the lines a file expects, in order, so a harness that
stays quiet cannot skip. 27 files are left out by name, and each reason says
why the question does not apply: libvterm reports every glyph it lays down and
which rectangle it redrew, and ptterm has neither. `NOT_OURS` in
`ptterm/tests/drive_with_vterm.py` holds the names, and a pattern there that
matches no file fails the check.

The 16 that are left hold 270 assertions about the state: where the cursor is,
what the screen holds, and what style the next character takes. 15 answers
differ, and `ptterm/tests/vterm-failures.txt` records them the same way the
conformance lists do.

    PTTERM_VTERM_INCLUDE=movecursor nix build --file . checks.ptterm-vterm.run
    less result/vterm.log
    cp result/failures.txt ptterm/tests/vterm-failures.txt

### The same suite, with pymux in the middle

`checks.ptterm-vterm` judges our **model**. `checks.pymux-vterm` judges our
**wire**, and it goes one level further:

    the test file ── PUSH ──▶ a program in a full screen pane
                                       │
                                  ptterm parses
                                       │
                            pymux renders and emits
                                       │
      the test file ◀── an answer ── libvterm reads what pymux emitted

Nothing of ours answers anything. `t/harness.c` is built as it stands, a real
libvterm sits behind it, and every assertion is answered in libvterm's own
words about what came off our wire. That is what makes it worth having: a
judge holds things our model does not, so a borrowed suite can stay green on
them as long as we emit them faithfully.

It also decides which files can run, and the cut is different from the one
`ptterm` makes. **A wire carries a screen and nothing else.** `?pen` asks what
style the *next* character will take, and nothing has been drawn with it, so
it is not on the wire to be read. `?lineinfo`, the modes, the margins and the
tab stops are the same. Those are real questions, and the direct plug-in is
where they are asked.

The bytes reach the pane through a fifo, and a fence goes down it behind each
payload: an OSC 99 that names no notification, which ptterm hands to pymux and
pymux passes to its client untouched. Seeing the fence on the wire proves the
pane consumed the payload.
`pymux/tests/vterm_middleman.py` says the rest.

    PYMUX_VTERM_TRACE=1 nix build --file . checks.pymux-vterm.run
    less result/vterm.log

### The same middle, with Alacritty's recordings

`pymux/tests/middleman.py` holds the pane, the fifo and the fence, and nothing
in it is libvterm's. `checks.pymux-alacritty` is the second suite to use it.

Alacritty ships 45 reference tests. Each one is a recording of a real program
— vim, tmux, fish, zsh — and the grid that recording should make. Their own
`ref.rs` replays the bytes into a `Term` and compares. This puts the bytes on
the screen of a full screen pane instead, and gives what pymux emitted to a
real `Term`:

    the recording ──▶ a full screen pane ──▶ pymux emits ──▶ a real Term
                                                                  │
                              grid.json ◀── compared with ────────┘

So Alacritty's own assertion holds if we emit what the program drew, and
`alacritty_terminal` builds the grid and compares it. The judge is a second
binary in the crate the panel already builds, and the data is pinned to
`v0.17.0`, the tag carrying the `alacritty_terminal` that judge links.

**Five are left out**: they keep a scrollback, and a wire carries a screen.
Of the 40 that run, **13 differ**, recorded in
`pymux/tests/alacritty-failures.txt`. `tmux_htop`, `tmux_git_log`,
`vim_simple_edit`, `vim_24bitcolors_bce`, `fish_cc` and `zsh_tab_completion`
are among the ones that agree, cell for cell, over tens of thousands of bytes.

It is the slowest gate here: each test gets a pane of its own, because each
one names its own screen size.

    PYMUX_ALACRITTY_INCLUDE=underline nix build --file . checks.pymux-alacritty.run
    less result/alacritty.log

### What it costs, in instructions and not in seconds

`checks.ptterm-instructions` feeds 23 of the same recordings to the parser alone
and counts the **bytecode instructions** each one takes. A change that makes
ptterm much slower passes every other check here, so this is the one that
notices.

The unit is deliberate. A second belongs to the machine that measured it, and
a build sandbox runs beside other jobs, so a wall clock reading proves nothing
twice. `sys.monitoring` reports one event per bytecode instruction, and the
number is exact: the same code over the same bytes gives the same count on
every machine, under any load. `nix build --rebuild` confirms it, byte for
byte.

`ptterm/tests/instruction-budgets.txt` holds one count per recording, and a
run that moves more than 5% either way fails. A count that climbed is the
fault this gate is for; a count that fell is a budget nobody updated.

Two things move a count that is not a change in the code: the version of
Python, and the seed of the hash. The check pins `PYTHONHASHSEED`, and an
interpreter upgrade means recording the budgets again.

    PTTERM_INSTRUCTIONS_INCLUDE=vim nix build --file . checks.ptterm-instructions
    PTTERM_INSTRUCTIONS_TOLERANCE=2 nix build --file . checks.ptterm-instructions
    cp result/instruction-budgets.txt ptterm/tests/instruction-budgets.txt

### What arranging several of them costs

`checks.pymux-frame` is the same idea one layer up. That one measures what a
pane costs; this one measures what a *window* costs: laying it out, filling the
gaps with borders, and drawing the frame around the panes. One pane, four and
sixteen, in each layout, and the panes themselves are empty so that nothing of
ptterm is in the number.

One line of it is not a cost. **"(plans)" counts how many times a frame
measures where the panes are, and a frame needs one.** Everything drawn inside
a frame asks the layout the same question -- a title bar names the pane on each
side of its own, so a window of sixteen panes asks sixty-four times -- and each
of those used to measure the whole window again. That was 950k instructions
against a frame of 55k. Now the frame's plan is worked out once and read.

    PYMUX_FRAME_INCLUDE=strip nix build --file . checks.pymux-frame
    PYMUX_FRAME_TOLERANCE=2 nix build --file . checks.pymux-frame
    cp result/frame-budgets.txt pymux/tests/frame-budgets.txt

### What images cost

`checks.pymux-images` counts the image paths the same way. pyte reads a kitty
and a sixel transmission and draws a screen of text over a placement. pymux
draws a client's first frame of the pane, the next one, and one after the pane
scrolled a row, for a kitty and a sixel client. Three of the yazi photographs
give the sizes: an icon, a square and a panorama.

**Every count is taken twice.** "(pure)" is the Python that `PYTERM_PURE=1`
keeps. "(rust)" installs the kernels first, and a kernel runs no bytecode, so
that count is the Python around them. A "(rust)" count near its "(pure)" one is
a path that never reaches its kernel.

    PYMUX_IMAGES_INCLUDE=panorama nix build --file . checks.pymux-images
    PYMUX_IMAGES_TOLERANCE=2 nix build --file . checks.pymux-images
    cp result/image-budgets.txt pymux/tests/image-budgets.txt

### What a scrollback costs to hold

`checks.ptterm-footprint` is the other half of the same question. The two
checks above measure what a history costs to **touch**: a linefeed, a reflow, a
frame. This measures what it costs to **keep**. A person raises `history-limit`
to read a long build log, opens sixteen panes and leaves them for a week, and
the machine either has the room or it swaps.

Bytes are a fair unit for the same reason an instruction count is. `tracemalloc`
reports what Python allocated, and the same objects on the same interpreter take
the same room on every machine. Resident memory does not: it holds the
interpreter, the arenas it has not given back, and every other job in the
sandbox.

The figure to read is **a row**, and it is marginal on purpose. A filled pane
holds the history *and* the pane, so dividing the whole by the depth charges a
row for a share of the screen, the parser and the widget's caches. The
difference between two depths is the history alone.

    plain    50000 rows   25.3 MB     540 B a row
    wrapped  50000 rows   77.6 MB     1.6 KB a row

The log also names the twelve allocation sites that hold the most, so a number
a person does not like points at a line of code. That is how
Lillecarl/pyterm#229 was found: `Row` held a closure over the blank cell, which
cost more per row than the cells did.

    PTTERM_FOOTPRINT_INCLUDE=2000 nix build --file . checks.ptterm-footprint
    PTTERM_FOOTPRINT_TOLERANCE=10 nix build --file . checks.ptterm-footprint
    cp result/footprint-budgets.txt ptterm/tests/footprint-budgets.txt

### What is still alive afterwards

`checks.pymux-leaks` asks the question none of the others do: what does pymux
still hold once a pane, a window or a client has gone? A multiplexer runs for
weeks, so a pane's worth of objects kept on every `kill-pane` is a leak nobody
sees until the machine swaps.

Two questions, and the first is exact. **Is it dead?** A weak reference to every
object a round makes -- the pane, the widget, the screen, the process, the
window, the client, its application -- and after the teardown every one of them
has to be gone. That has no tolerance. `tests/what_holds_it.py` walks
`gc.get_referrers` outward and names what holds a survivor, so a red run points
at a line rather than at a program.

**Does it plateau?** Some leaks keep nothing dead: a list that grows a row per
write holds only live objects and still eats the machine. So the same work runs
twice and the count of tracked objects has to come out the same. There is no
budget file for it, because there is no legitimate growth -- a healthy type is
zero on both sides.

**A leak shows at any volume**, because the question is whether an object died
and not how many bytes it saw. So the gate feeds a little and the knobs feed a
lot. The workload is Alacritty's recordings again, through the same
`Stream.feed` a pty would call.

**Both routes run**, because a client can arrive two ways and they hold
different things. `in-process` is `Pymux.add_client`, with no socket and no
connection: it covers the panes, the screens, the windows and the layout.
`connection` puts a real `ServerConnection` over the queues of `pipes.memory`,
which is the transport of `pymux integrated`, so the background tasks, the pipe
input and the client state the server makes are all real. A round cannot tell
them apart, so a leak on one route is the same round passing on the other. The
second route found three the first could not see: a shared `AppSession`, a
restored SIGWINCH handler, and a connection the session never let go of.

    PYMUX_LEAKS_BYTES=1000000 PYMUX_LEAKS_PANES=16 PYMUX_LEAKS_ROUNDS=8 \
      nix build --file . checks.pymux-leaks     # about 350 MB
    PYMUX_LEAKS_ROUTE=connection nix build --file . checks.pymux-leaks

**One trap is worth knowing before you read a red run.** Killing a pane frees
nothing by itself: the child is reaped on the loop, the reap closes the slave
side of the pty, the master then reads the end of the file, and only then is the
reader taken off the loop. Until that last step the loop's selector holds the
callback that holds the pane. The first version of this check killed and looked
straight away, and called every pane a leak.

A detach on the `connection` route has the same shape one layer up: closing the
client end asks the connection to close, and the application it drew with stops
on a later turn of the loop. And a callback that asyncio has already queued holds
everything it closes over until it runs, so the check waits for the loop's queue
to empty as well. All three waits are in `tests/what_leaks.py`, and they are the
reason a red run is worth believing.

### What a pane nobody looks at costs

`checks.pymux-busy` runs a real animating program in a window the client does not
look at, and measures how much of one core the server takes. cmatrix in a
background window used to peg a core and draw five frames in five seconds, while
`ptyhost` polled for an idle loop that never comes (Lillecarl/pyterm#255):

| program | before | after | frames drawn in 5s |
| --- | --- | --- | --- |
| cmatrix | 100% of a core | 19% | 5 -> 26 |
| nyancat | 100% | 10% | 4 -> 26 |
| pipes | 100% | 8% | 4 -> 26 |
| tty-clock | 100% | 7% | 4 -> 26 |

**The programs are real ones out of nixpkgs, and that is the point.** A writer in
a `python -c` loop does not reproduce the fault: unthrottled it saturates the
parser on its own, and throttled it reads the same either way. What reproduces it
is a program writing a screenful at a steady rate.

**And something has to be animating in the window that is watched.** That is what
keeps the loop's queue full. With an idle watched pane the fault hides
completely, and the first shape of this check measured 7% either way and would
have called the bug fixed.

The unit is a fraction of one core, which is a second, which belongs to the
machine that counted it. So the ceiling is loose on purpose: it separates 100%
from 12%, and it is not a budget to tune.

    PYMUX_BUSY_PROGRAMS=cmatrix nix build --file . checks.pymux-busy.run
    PYMUX_BUSY_SECONDS=20 nix build --file . checks.pymux-busy.run
    PYMUX_BUSY_CEILING=0.3 nix build --file . checks.pymux-busy
    PYMUX_BUSY_CAPS="0 10 30 60" nix build --file . checks.pymux-busy.run

**The question is asked while the session is still standing**, which is what
makes a leak into the server visible at all. It used to be asked after the
round's `Pymux` had gone as well, so a pane left in `Arrangement.windows` or a
client left in `Pymux._client_states` died with the session and passed.

### How many frames a second a window is worth

The section above is a window nobody looks at. This is the other half: a pane
that animates in the window somebody *is* looking at, which is drawn, and where
a frame costs about 19 ms of CPU at 187x59.

`set-window-option frame-rate <n>` caps it. It defaults to **30**, and `0` means
as many as the server can draw, which is what pymux did before the option
existed. cmatrix, watched, measured by the second half of `checks.pymux-busy`:

| cap | of one core | frames a second |
| --- | --- | --- |
| none | 93% | 45.6 |
| 60 | 94% | 45.6 |
| 30 | 66% | 28.2 |
| 10 | 32% | 9.8 |

Three things that table says. **The cost is linear in the frame rate** — about
1.6% of a core per frame, over a floor of about 19%. **That floor is the
parsing**, and it is the same 19% the unwatched cmatrix costs above, which is
what says the two measurements agree. And **a cap above the natural rate does
nothing**: cmatrix asks for 45.6 frames a second, so capping at 60 is capping at
nothing.

**It is a window option because a window is what a client looks at.** The one
with cmatrix in it can be told to draw ten times a second while the one being
read stays sharp. `set-window-option -g frame-rate <n>` says what every new
window starts with, and changes none that is open.

**It costs no typing latency.** `min_redraw_interval` is prompt_toolkit's own
knob and it *holds* a redraw that arrives too soon rather than dropping it, so
no frame is lost. `checks.pymux-latency` reads 3.07 ms added at the median with
the cap, against 3.22 ms without it. A cap bites only when frames are asked for
faster than the cap, and a person types nowhere near thirty times a second.

### The same keystroke, counted rather than timed

`checks.pymux-keystroke` is the gateable half of the section below. A wall clock
cannot fail a build, and bytecode can: the same code over the same bytes gives
the same count on every machine. Carl put it as "number go up = bad".

Three stages, and neither of the counters above covered two of them. **key** is
a key press through the client's key processor, into the binding, and out to the
pane's pty. **parse** is the answer arriving through `Stream.feed`. **render**
is `Renderer.render`, which lays the window out, draws it, **diffs it against
the last frame** and writes the escape sequences — the diff and the writing are
what a keystroke pays and a recording does not.

    key                 68117 instructions      468 us
    parse                 263 instructions        6 us
    render             230568 instructions     1716 us
    all of it          298948 instructions     2190 us

**A whole keystroke runs before anything is counted**, because every stage has
once-only work behind it that a keystroke does not pay: the renderer's first
frame paints the whole screen rather than one cell, and the first key press
builds the merged key bindings for the layout. Counted cold, the press came to
266,429 instructions in 468 microseconds — half a billion instructions a
second, where the render in the same run says 132 million. **A rate that is not
possible is how both of those were found**: two different pieces of work were
being compared.

**Nothing runs the event loop**, which is what makes it a gate. A loop exists,
because arming the key processor's flush timer needs one, but it never turns —
so the pane's program cannot write to the screen and no frame can change for a
reason the file did not choose. `status-right` is emptied for the same reason:
the default draws a clock, and a frame either side of a second is two diffs.

Read it against the section below. The work takes 2.1 ms here, in one process
with no socket and no loop; the same keystroke measured across three processes
takes 3.85 ms. **The difference is what an instruction count cannot see** — the
transport, and every moment nothing was running. Counting turns of the event
loop is the measurement for that half, and it is Lillecarl/pyterm#234.

    nix build --file . checks.pymux-keystroke.run
    PYMUX_KEYSTROKE_INCLUDE=render nix build --file . checks.pymux-keystroke
    cp result/keystroke-budgets.txt pymux/tests/keystroke-budgets.txt

### What pymux costs a keystroke

Every check above says whether pymux draws the right cells. None of them says
whether it draws them soon enough, and for a multiplexer that is the quality the
whole argument is about. `checks.pymux-latency` is that number.

One keystroke gives three, and they add up. **input** is the key going into the
client's pty until the program in the pane reads it: the client, the socket and
the server's pipe input. **output** is the program writing until the frame
reaches the client's terminal: the parser, the screen, the renderer and the
diff. **round trip** is both, which is what a person sees when they hold a key
down. The program in the pane timestamps its own two moments into a file, so the
cut between the halves is exact rather than inferred.

The same program then runs on a **bare pty**, with nothing between it and the
master. Without that the number says nothing, because a millisecond belongs to
the machine that read it.

    bare  round trip     0.05 ms at the median
    pymux round trip     3.85 ms at the median, 7.6 at p99

    input                1.1 ms of it
    output               2.7 ms of it

**The gap is not what the fork costs.** A bare pty has no renderer, no diff and
no layout, so it is the fork *and* everything pymux draws — which is the honest
reading, and still the useful one: it is what a person gives up by running a
multiplexer at all.

Two things the first run said. **The output half is more than twice the input
half**, so the render path is where the time is and the keyboard path is not
worth tuning. And **the two transports are the same**: `PYMUX_ROUTE=integrated`
carries packets in queues instead of over a unix socket, and its median round
trip is inside the run-to-run noise of the socket's. The socket is not what
costs.

Not a gate, and nothing judges it: a wall clock belongs to the machine that read
it, and this runs in a sandbox beside other jobs. Read the distribution rather
than a mean — the tail is what a person notices.

    nix build --file . checks.pymux-latency.run
    PYMUX_LATENCY_SAMPLES=500 nix build --file . checks.pymux-latency.run
    PYMUX_ROUTE=integrated nix build --file . checks.pymux-latency.run

### How many turns of the event loop a keystroke costs

The gap between the two numbers above was 45% of a keystroke, and neither of
them could say what it was: an instruction count counts work, and waiting is
the absence of work. `checks.pymux-turns` is the number that can. It goes up
when pymux hands control back and waits, and the code decides it rather than
the machine.

It drives the program `checks.pymux-latency` drives, over a real
`ServerConnection`, on an event loop that counts `_run_once`. Each turn also
names the callbacks it ran, so a total that moved points at a hop.

**A keystroke is seven turns**, three hundred times out of three hundred on an
idle machine:

    the server reads the "in" packet            1
    the application takes the key, and writes
      it to the pane's pty                      1
    the pane answers, and the screen changes    1
    prompt_toolkit postpones the redraw         2
    the frame goes out as an "out" packet       1
    the client's reader takes it                1

It was eight until the postponement stopped asking whether the loop was idle
and scheduling the thing that answered "no" (prompt-toolkit `69a25452`). This
budget is what proved that patch: a bare event loop reaches the same number
either way, because the arithmetic only differs when other work is ready.

Under load it grows by the cost of one more redraw. A keystroke asks for a
frame twice — the key press invalidates, and the pane's answer invalidates.
When the answer lands before the loop polls again, one redraw carries both;
when it misses that poll, the redraw of the key press runs by itself and draws
nothing, and the answer pays for a second one.

So the check holds the **shortest** keystroke of a run and judges nothing else:
load can only add the second redraw, never take a turn away.

    nix build --file . checks.pymux-turns.run
    PYMUX_TURNS_SAMPLES=1000 nix build --file . checks.pymux-turns.run
    PYMUX_TURNS_TRACE=3 nix build --file . checks.pymux-turns.run

### Where the time of a frame goes

`checks.pymux-profile` is the other half, and it is **not a gate and judges
nothing**: it samples the stack with pyinstrument while a real server draws for
a real client, so a person reading it sees which function the seconds are in. A
count says whether something got dearer; a profile says where.

Server and client are in one process, which is what `pymux integrated` is, so a
frame is followed the whole way instead of up to a socket. Eight phases, one
per cost: idle frames, sparse cells, rain, program output, keys, scrolls,
emits, and redraws. `PYMUX_PROFILE_PHASES` names the ones to run, and an
extra `animated` phase runs a real program in the pane and times render and
parse inside the live loop.

    PYMUX_PROFILE_PANES=16 nix build --file . checks.pymux-profile.run
    less result/log
    $BROWSER result/idle.html

    PYMUX_PROFILE_ROWS=59 PYMUX_PROFILE_COLUMNS=187 PYMUX_PROFILE_PHASES=sparse \
      nix build --file . checks.pymux-profile.run
    PYMUX_PROFILE_ANIMATED="cmatrix -u 2" PYMUX_PROFILE_ANIMATED_SECONDS=6 \
      nix build --file . checks.pymux-profile.run

## Asking a running server what it is doing

Everything above measures a server that a check started. **A server a person
left running for a week is the one that goes wrong**, and until recently
nothing could ask it anything: the log said what it had done, and nothing said
what it was doing now.

py-spy is the usual answer and it often cannot be used. It needs `ptrace`, and
a machine with `kernel.yama.ptrace_scope` at 1 gives that only to an ancestor
of the target. So a pymux server answers for itself.

    pymux counters      # what it has done, and what asked for each frame
    pymux dump-stacks   # every thread, every task, and what each waits for
    pymux profile 5     # where its time goes, as text and as HTML
    pymux set-option log-level debug   # and back with `info`

**The log level moves while the server runs.** `--log-level` is read once,
before the server starts, which is the wrong moment: a person turns debug
logging on because a server is already misbehaving, and a restart takes the
thing they wanted to look at with it. `set-option log-level debug` reaches a
server that is already running, and writes a line saying when it changed, so the
log itself records the moment. `show-options log-level` reads it back, and so
does the first paragraph of `counters` and `profile`:

    log /home/you/.local/state/pymux/server.log, at debug

**`counters` is usually enough.** "Eleven frames a second" says a server is
busy; "eleven frames a second, and every one because an application asked" says
what is doing it, which is the whole diagnosis. The `Woke` reasons are what
carry it.

    --- what it has done, over 2d 4h 11m ---

                                       total per second
    frames out                        832104      11.03
    characters in them             418022913       5541

    what asked for a frame             total per second
    an application asked for a frame  831992      11.02
    a client reported its size            83       0.00

**`dump-stacks` adds the half a thread dump cannot show.** One thread runs the
event loop, so a thread dump of a server says "the loop is polling" and no
more. The work of a server is in its asyncio tasks, and this names each one and
the line it is waiting on.

**`profile` watches without stopping.** It returns at once and the server keeps
serving; the loop stops the profiler a few seconds later and writes the file.
It is pyinstrument with `async_mode="disabled"`, which is the mode that
interleaves every coroutine rather than following one context, and the tasks
are written beside it — so the profile says which code burned the processor and
the tasks say what everything else was waiting for.

### When the loop is too wedged to answer

A command needs a loop that still turns, and a wedged loop is exactly when a
stack is worth having. So a server also takes **`SIGUSR1`**, through
`faulthandler`, whose handler is C and runs when the interpreter is stuck
inside a call no Python code will return from.

    kill -USR1 $(pgrep -f 'pymux.*server')
    less ~/.local/state/pymux/stacks-<pid>.log

It gives less than `dump-stacks` and it gives it always. Everything lands
beside the log, because a dump is read with the log around it.

### Attaching a real debugger

Python 3.14 can attach one to a running process — `python -m pdb -p <pid>`,
and `sys.remote_exec` under it (PEP 768). That needs `ptrace` of the server,
which the machines above deny, and a server can say otherwise:

    pymux set-option allow-remote-debugging on

**Off by default, and it is not a small permission.** It lets any process
running as you read this server's memory and write to it, and a server holds
every pane's scrollback. The three commands above need none of it.

## The repository of each source

Each source keeps a repository of its own, and josh fills it from this one.
`josh-export` (`pkgs/josh-export`) filters this history through
`:/<source>` for each source and pushes the result. The filter gives back
the commits each source always had, with their own hashes, so the history
of every repository goes on where it stopped. Lillecarl/pyterm#669.

The workflow `josh-export.yml` runs it after every push to main. It never forces a
push. It refuses a source whose repository holds a commit this repository
does not, so a commit made straight in one of them stops the export of that
source rather than disappearing. Commit here.

josh comes from the nixpkgs that `flake.lock` pins. Another version of josh may
filter the same history to other hashes, and then every export is refused:
**after a nixpkgs update, run `josh-export HEAD` before the push** and read
that every source still says ok.

Each exported repository stands on its own: `nix run github:Lillecarl/pymux`
works, and so does `nix build --file .` in a clone. Its `flake.nix` has one
input, pyterm, and its `default.nix` builds its own directory against its
siblings there, through flake-compatish. Lillecarl/pyterm#672. So its
`flake.lock` names a pyterm commit, and `lock-subtrees` writes it: pyterm's
own lock with a pyterm node on top. A commit cannot name itself, so the locks
name the commit under them and land as a commit of their own. The export
refuses a lock that names a commit with anything but locks changed since,
and `--verify` requires that each exported tree builds the derivation pyterm
builds for it here.

### What every source holds alike

Each source has the same shape: `package.nix`, a standalone `default.nix`,
`flake.nix` and `shell.nix`, its suites in `nix/checks.nix`, a
`README.md` and a `-ruff` gate. Some files have to be the same in all of
them, and a source cannot read the root's, so it holds a copy:

- the `[tool.ruff]` of its `pyproject.toml`, from `ruff.toml`;
- its `default.nix`, `shell.nix`, `nix/compat.nix`, `.gitignore` and
  `.github/workflows/pages.yml`, from `nix/shared`, with its name in them;
- the start and the end of its `README.md`, from `nix/shared/readme-*.md`.

`nix run --file . sync-sources` writes the copies, and
`checks.pyterm-sources-in-step` fails while one differs. Change the root's
file, never a copy.

### The docs sites

Each repository publishes a docs site on GitHub Pages:
`lillecarl.github.io/<source>/`. `nix build --file . pages.<source>` builds
it here. It is the source's README, its `docs/`, and an API reference, made
with Sphinx by `nix/docs`. Lillecarl/pyterm#673.

The galleries of every picture check, `pictures`, take half an hour, so only
pymux's site holds them, under `pictures/`. A source's
`<source>/.github/workflows/pages.yml` goes out with the export, so each
source's own repository builds and deploys its site. That is the one
workflow a source's repository runs. The tests run here.

pyterm's site, `pages.pyterm`, is this README with each source's docs under
`<source>/`. It links to pymux's galleries and never builds them.

### Running the export by hand

Both run by hand, from a checkout with the whole history:

    nix run --file . lock-subtrees                    # lock to HEAD, and commit
    nix run --file . lock-subtrees -- --check         # are the locks current
    nix run --file . josh-export -- HEAD --verify     # what an export would do
    nix run --file . josh-export -- HEAD --push       # and do it
