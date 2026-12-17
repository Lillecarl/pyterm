/**
  anyio from our fork, Lillecarl/anyio: upstream's master and the fixes
  of ours that upstream has not taken yet.

  Only the collection's own package set takes it. A venv built from that
  set holds one anyio, this one, and the nixpkgs packages lifted into the
  set (httpx, asyncssh and the rest) find it by name. So nothing of
  nixpkgs' python set rebuilds, as it would if the fork went through
  `packageOverrides`.

  The pin is the fork's `pyterm` branch: upstream master merged with the
  fork's `develop`. What it holds that a release lacks:

  - A selector callback of a raw socket no longer sets the result of a
    waiter that a cancel in the same loop pass already ended. The loop
    reported `InvalidStateError` on every pymux shutdown under load
    (`test_a_target_here_names_the_pane_there`). Lillecarl/pyterm#761.
  - Closing a UNIX listener wakes a pending `accept()` (upstream #1289,
    in 4.16.0). tether's `SessionServer.serve_all` ends with its
    listener.
  - A stale UNIX socket file is removed outside the event loop thread.

  # Type

  ```
  anyio :: Python -> Derivation
  ```
*/
{ fetchFromGitHub }:
python:
python.pkgs.anyio.overridePythonAttrs rec {
  version = "4.16.0-unstable-2026-12-09";
  src = fetchFromGitHub {
    owner = "Lillecarl";
    repo = "anyio";
    rev = "c756f3c74a65fbb91e6e82b134a0e8446ae3017e";
    hash = "sha256-IMN9Jn9+WaIZQtLJi8Zx9Tw14N/QBHMrn1N2tvvUILY=";
  };
  # nixpkgs' one patch, a TLS test fix, is in the fork.
  patches = [ ];
  # A GitHub archive has no git metadata for setuptools-scm to read.
  env.SETUPTOOLS_SCM_PRETEND_VERSION = "4.16.1.dev0";
}
