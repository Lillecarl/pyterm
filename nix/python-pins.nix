{
  fetchFromGitHub,
  fetchPypi,
  fetchurl,
  unzip,
}:

/**
  The packages the collection needs newer than nixpkgs has, on every
  interpreter. A `packageOverrides` function: `default.nix` composes it
  into each python the collection supports, ahead of that python's own
  bends.

  # Type

  ```
  pins :: PythonPackages -> PythonPackages -> AttrSet
  ```
*/
_pyFinal: pyPrev: {
  # A selector callback of anyio's raw sockets sets the result of a
  # waiter that a cancel earlier in the same loop pass already ended,
  # and the loop reports `InvalidStateError`. A peer link that is
  # cancelled as the owner's packet arrives hits it on every
  # shutdown under load (`test_a_target_here_names_the_pane_there`).
  # Unfixed in anyio's release as of 4.16.0. Lillecarl/pyterm#761.
  #
  # 4.16.0, because 4.15.1 never wakes an `accept()` pending on a UNIX
  # listener that another task closes (upstream #1289). pywire's
  # `SessionServer.serve_all` ends when its listener closes.
  anyio = pyPrev.anyio.overridePythonAttrs rec {
    version = "4.16.0";
    src = fetchPypi {
      pname = "anyio";
      inherit version;
      hash = "sha256-WbsDJRkHmD0WA9J8MIfdsekymeohY63NujeJmk+xL/s=";
    };
    # Not nixpkgs' patches: its one, a TLS test fix (818e4ac), is in 4.16.0.
    patches = [ ./patches/anyio-ready-after-cancel.patch ];
  };

  # Async connections, and async callbacks that run on the event loop,
  # arrived in 3.52; 3.54 fixes leaks and crashes in error handling.
  # Lillecarl/pyterm#724.
  #
  # **SQLite comes from apsw's own release, compiled into the
  # extension.** An apsw release is made for the SQLite of the same
  # number, and nixpkgs' `sqlite` is older. The amalgamation build
  # declares every SQLite symbol `static` (`src/apsw.c`, `SQLITE_API`),
  # so no other `libsqlite3.so.0` in the process -- the one Python's own
  # `sqlite3` loads -- can answer for it. The check below holds the
  # two version numbers equal to the patch.
  #
  # The source is the `async-gil-release-v2` branch of Lillecarl/apsw:
  # 3.54.1.0 plus every SQLite call that can fsync or wait on a lock
  # released from the GIL. Lillecarl/apsw#1, #2, #3; Lillecarl/pyterm#938.
  # And a cancelled `as_async` that ends its worker thread: Lillecarl/apsw#6.
  apsw = pyPrev.apsw.overridePythonAttrs (old: rec {
    version = "3.54.1.0";
    src = fetchFromGitHub {
      owner = "Lillecarl";
      repo = "apsw";
      rev = "e3508ab18431a0df8e6f11faf16c5bb559ab5ccd";
      # `.gitattributes` says `* export-ignore`: GitHub's archive is empty.
      forceFetchGit = true;
      hash = "sha256-Ucg3DYCyIVhPPkvHrZqDD+r+Pi1RpBKASQUMWQbGq5I=";
    };
    amalgamation = fetchurl {
      url = "https://sqlite.org/2026/sqlite-amalgamation-3540100.zip";
      hash = "sha256-CpyONDUtrUYAaqgoNtU4O/+dxryc5aYFU8Baow5q0fk=";
    };
    nativeBuildInputs = (old.nativeBuildInputs or [ ]) ++ [ unzip ];
    buildInputs = [ ];
    # `setup.py` builds against `sqlite3/sqlite3.c` when it is there.
    postPatch = (old.postPatch or "") + ''
      unzip -q ${amalgamation}
      mv sqlite-amalgamation-3540100 sqlite3
    '';
    checkPhase = ''
      runHook preCheck
      python -c '
      import apsw
      assert apsw.using_amalgamation, "apsw links a shared SQLite"
      assert apsw.apsw_version().startswith(apsw.sqlite_lib_version() + "."), (apsw.apsw_version(), apsw.sqlite_lib_version())
      '
      python -m apsw.tests
      runHook postCheck
    '';
  });
}
