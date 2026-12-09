# The suites that judge the lab. Neither is a gate: the lab is an
# experiment, and `checks.all` leaves it out.
{
  testEnv,
  callPackage,
  testSources,
  ruff,
  openssh,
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
    env = { inherit selection; };
    setup = prepare;
  } "python -m pytest $selection -q -p no:cacheprovider";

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
