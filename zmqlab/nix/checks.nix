# The suites that judge the lab. Neither is a gate: the lab is an
# experiment, and `checks.all` leaves it out.
{
  testEnv,
  callPackage,
  testSources,
  ruff,
  openssh,
  nss_wrapper,
  runtimeShell,
}:
let
  # The lab has no repository of its own, so it takes the root's suite.
  inherit (callPackage ../../nix/shared/suite.nix { }) suite;

  # Narrow a run while hunting:
  #
  #     ZMQLAB_TESTS=tests/test_lanes.py nix build --file . checks.zmqlab-unit
  selection = builtins.getEnv "ZMQLAB_TESTS";

  prepare = ''
    cp -r ${testSources}/tests .
    cp ${testSources}/pyproject.toml .
    chmod -R +w .
    export HOME="$TMPDIR"
    export LANG=C.UTF-8
  '';
in
{
  unit = suite {
    name = "zmqlab-unit";
    inputs = [
      testEnv
      openssh
    ];
    env = {
      inherit selection;
      # A real sshd for the backhaul, by absolute path, which sshd insists
      # on; the user database it reads, since the sandbox gives every uid
      # the shell `/noshell`, which sshd refuses. pymux's openssh check
      # found both.
      ZMQLAB_SSHD = "${openssh}/bin/sshd";
      ZMQLAB_NSS_WRAPPER = "${nss_wrapper}/lib/libnss_wrapper.so";
      ZMQLAB_LOGIN_SHELL = runtimeShell;
    };
    setup = prepare;
    # The whole suite takes about fifteen seconds. A hang dumps its stacks
    # at `faulthandler_timeout` and ends here, so the run keeps the dump.
  } "timeout 120 python -m pytest $selection -q -p no:cacheprovider";

  ruff = suite {
    name = "zmqlab-ruff";
    inputs = [ ruff ];
    setup = prepare + ''
      cp -r ${testSources}/zmqlab .
    '';
  } ''
    export RUFF_CACHE_DIR="$TMPDIR/ruff"
    ruff check zmqlab tests
    ruff format --check zmqlab tests
  '';
}
