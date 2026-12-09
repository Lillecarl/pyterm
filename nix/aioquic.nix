/**
  aioquic from our fork, Lillecarl/aioquic, with the pylsqpack it needs.

  pywire's WebTransport carrier takes it. Only the collection's own
  package set does, for the reason `nix/anyio.nix` gives.

  nixpkgs has aioquic 1.3.0 and pylsqpack 0.3.24. aioquic 1.9.x wants
  pylsqpack 1.1, so both move together.

  The pin is the fork's `pyterm` branch: release 1.9.3 and what upstream
  lacks:

  - `QuicConfiguration.manual_stream_flow_control` and
    `QuicConnection.consume_stream_data()`: a stream's credit returns when
    its reader takes the data, not when the data arrives. Without it a lane
    nobody reads buffers without limit (upstream issue 875; fork bookmark
    `manual-stream-flow-control`).

  # Type

  ```
  aioquic :: Python -> { aioquic :: Derivation; pylsqpack :: Derivation; }
  ```
*/
{ fetchFromGitHub, fetchPypi }:
python:
rec {
  pylsqpack = python.pkgs.pylsqpack.overridePythonAttrs rec {
    version = "1.1.3";
    src = fetchPypi {
      pname = "pylsqpack";
      inherit version;
      hash = "sha256-zU3hyRS+I56ZtiUfDAPO7KX+TRncZ7cn6SHc89NYfU0=";
    };
  };
  aioquic =
    (python.pkgs.aioquic.override { inherit pylsqpack; }).overridePythonAttrs
      {
        version = "1.9.3-unstable-2026-12-09";
        src = fetchFromGitHub {
          owner = "Lillecarl";
          repo = "aioquic";
          rev = "1aafcbe9d52d4d96ad5bbe12327d74cf0464bb57";
          hash = "sha256-N+TqiAkpLYCb0NgkGK1Y4MaAuqG+r8ToPp8OGZRBnkw=";
        };
      };
}
