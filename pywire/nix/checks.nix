# The suites that judge the library. Neither is a gate yet: `checks.all`
# leaves both out.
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
  selection = builtins.getEnv "PYWIRE_TESTS";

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
    name = "pywire-unit";
    inputs = [
      testEnv
      openssh
    ];
    env = {
      inherit selection;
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
