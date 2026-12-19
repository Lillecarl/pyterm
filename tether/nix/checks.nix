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
  #     TETHER_TESTS='tests/test_carrier.py -k "calls or http3"' \
  #       nix build --file . checks.tether-unit
  #
  # The value replaces the files the check runs, so a session test runs
  # through `checks.tether-unit` as well as through `checks.tether-session`.
  selection = builtins.getEnv "TETHER_TESTS";

  prepare = ''
    cp -r ${testSources}/tests .
    cp ${testSources}/pyproject.toml .
    chmod -R +w .
    export HOME="$TMPDIR"
    export LANG=C.UTF-8
  '';

  # Each part fits its 120 s timeout. The session tests take two thirds of
  # the time, so they run apart from the rest. TETHER_TESTS replaces the
  # files of whichever part runs.
  sessionTests = "tests/test_session.py";
  fuzzTests = "tests/test_fuzz.py";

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
        TETHER_SSHD = "${openssh}/bin/sshd";
        TETHER_NSS_WRAPPER = "${nss_wrapper}/lib/libnss_wrapper.so";
        TETHER_LOGIN_SHELL = runtimeShell;
        TETHER_NGINX = "${nginx}/bin/nginx";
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
  unit = pytest "tether-unit" "tests --ignore ${sessionTests} --ignore ${fuzzTests}";

  session = pytest "tether-session" sessionTests;

  # Every kind of channel, calls and handovers at random moments while carriers are cut.
  fuzz = pytest "tether-fuzz" fuzzTests;

  ruff = suite {
    name = "tether-ruff";
    inputs = [ ruff ];
    setup = prepare + ''
      cp -r ${testSources}/tether .
    '';
  } ''
    export RUFF_CACHE_DIR="$TMPDIR/ruff"
    ruff check tether tests
    ruff format --check tether tests
  '';
}
