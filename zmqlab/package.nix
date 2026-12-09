# The lab's package: a fake pymux that holds only its messaging, on ZeroMQ.
# The suites that judge it live in `nix/checks.nix`.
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
  # The server the SSH backhaul tests dial.
  openssh,
}:
let
  package =
    (mkProject {
      root = ./.;
      inherit python;
      extra = rendered: {
        passthru = rendered.passthru // { inherit checks; };
        meta = rendered.meta // {
          description = "A fake pymux that holds only its messaging, on ZeroMQ";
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
      ./zmqlab
    ];
  };

  testEnv = mkVirtualEnv "zmqlab-test-env" { zmqlab = [ "test" ]; };

  checks = callPackage ./nix/checks.nix {
    inherit testEnv testSources ruff openssh;
  };
in
package
