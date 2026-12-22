# Does `pymux renice` set every thread of a server, with sudo where the
# kernel refuses the user?
#
# A guest and not the build sandbox: the sandbox runs at niceness 19 and
# has no sudo, so it can neither lower a niceness nor ask for it. The guest
# is a vivarium one, and `renice-check.py` is the phase. Lillecarl/pyterm#1112.
#
# It lives here and not in `pymux/nix/checks.nix` because it needs
# nixidae, and pymux's own repository must build alone.
{
  callPackage,
  pymux,
  vivarium,
}:
let
  inherit (callPackage ../pymux/nix/suite.nix { }) suite;

  test = vivarium.mkTest {
    name = "pymux-renice";
    nodes.machine = {
      environment.systemPackages = [ pymux ];
      users.users.tester = {
        isNormalUser = true;
        extraGroups = [ "wheel" ];
      };
      security.sudo.wheelNeedsPassword = false;
      vivarium.memory = "1024M";
      # Not UML: one CPU and a store over hostfs, where pymux's first
      # imports held the server's loop past a client's 10 s hello.
      vivarium.backend = "qemu";
      vivarium.cpus = 2;
    };
    phases.renice = {
      script = ./renice-check.py;
      after = [ "boot" ];
    };
  };
in
suite { name = "pymux-renice"; } ''
  ln -s ${test.attempt} "$out/vivarium"
  cat ${test.attempt}/log
  exit "$(cat ${test.attempt}/status)"
''
// {
  inherit test;
}
