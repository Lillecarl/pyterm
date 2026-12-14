# The suites that judge the library. None is a gate yet: `checks.all`
# leaves them out.
{
  testEnv,
  callPackage,
  testSources,
  ruff,
  openssh,
  nss_wrapper,
  runtimeShell,
  nginx,
}:
let
  # The library has no repository of its own, so it takes the root's suite.
  inherit (callPackage ../../nix/shared/suite.nix { }) suite;

  # Narrow a run while hunting. The shell splits the value, so quotes keep
  # an argument whole:
  #
  #     PYWIRE_TESTS='tests/test_carrier.py -k "calls or http3"' \
  #       nix build --file . checks.pywire-unit
  #
  # The value replaces the files the check runs, so a session test runs
  # through `checks.pywire-unit` as well as through `checks.pywire-session`.
  selection = builtins.getEnv "PYWIRE_TESTS";

  prepare = ''
    cp -r ${testSources}/tests .
    cp ${testSources}/pyproject.toml .
    chmod -R +w .
    export HOME="$TMPDIR"
    export LANG=C.UTF-8
  '';

  # Each part fits its 120 s timeout. The session tests take two thirds of
  # the time, so they run apart from the rest. PYWIRE_TESTS replaces the
  # files of whichever part runs.
  sessionTests = "tests/test_session.py";

  pytest =
    name: files:
    suite {
      inherit name;
      inputs = [
        testEnv
        openssh
      ];
      env = {
        selection = if selection == "" then files else selection;
        # A real sshd, by absolute path, which sshd insists on; and the user
        # database it reads, since the sandbox gives every uid the shell
        # `/noshell`, which sshd refuses.
        PYWIRE_SSHD = "${openssh}/bin/sshd";
        PYWIRE_NSS_WRAPPER = "${nss_wrapper}/lib/libnss_wrapper.so";
        PYWIRE_LOGIN_SHELL = runtimeShell;
        PYWIRE_NGINX = "${nginx}/bin/nginx";
      };
      setup = prepare;
      # A hang dumps its stacks at `faulthandler_timeout` and ends here, so
      # the run keeps the dump.
    } ''
      eval "set -- $selection"
      timeout 120 python -m pytest "$@" -q -p no:cacheprovider
    '';
in
{
  unit = pytest "pywire-unit" "tests --ignore ${sessionTests}";

  session = pytest "pywire-session" sessionTests;

  ruff = suite {
    name = "pywire-ruff";
    inputs = [ ruff ];
    setup = prepare + ''
      cp -r ${testSources}/pywire .
    '';
  } ''
    export RUFF_CACHE_DIR="$TMPDIR/ruff"
    ruff check pywire tests
    ruff format --check pywire tests
  '';
}
