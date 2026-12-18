# The messaging library: streams over any reliable transport, and patterns
# on top. The suites that judge it live in `nix/checks.nix`.
{
  lib,
  stdenv,
  pyprojectHook,
  resolveBuildSystem,
  mkVirtualEnv,
  mkProject,
  python,
  callPackage,
  # The linter and formatter that the `ruff` check runs.
  ruff,
  # The server the SSH carrier tests dial, and what lets it take the
  # sandbox's user, whose shell does not exist.
  openssh,
  nss_wrapper,
  runtimeShell,
  # The gRPC proxy a tunnel crosses in the tests, as a load balancer would be.
  nginx,
}:
let
  package =
    (mkProject {
      root = ./.;
      inherit python;
      extra = rendered: {
        passthru = rendered.passthru // { inherit checks; };
        meta = rendered.meta // {
          description = "Streams over any reliable transport, and messaging patterns on top";
          license = lib.licenses.bsd3;
        };
      };
    })
      {
        inherit stdenv pyprojectHook resolveBuildSystem;
      };

  testSources = lib.fileset.toSource {
    root = ./.;
    fileset = lib.fileset.unions [
      ./tests
      ./pyproject.toml
      ./tether
    ];
  };

  testEnv = mkVirtualEnv "tether-test-env" { tether = [ "test" ]; };

  checks = callPackage ./nix/checks.nix {
    inherit
      testEnv
      testSources
      ruff
      openssh
      nss_wrapper
      runtimeShell
      nginx
      ;
  };
in
package
