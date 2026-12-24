# Does pymux's polkit agent answer the real polkitd, through the real
# helper and PAM, with a wrong password first and then the right one?
#
# A guest and not the build sandbox: the sandbox has no polkitd, no
# logind and no helper socket. `tests/test_polkit_bus.py` judges the agent
# against fakes; this judges polkit itself. `polkit-check.py` is the
# phase. Lillecarl/pyterm#1096.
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
    name = "pymux-polkit";
    nodes.machine = {
      environment.systemPackages = [ pymux ];
      security.polkit.enable = true;
      users.users.tester = {
        isNormalUser = true;
        # polkit asks an admin for org.freedesktop.policykit.exec, and
        # NixOS's admins are the wheel group.
        extraGroups = [ "wheel" ];
        password = "the-password";
      };
      vivarium.memory = "1024M";
      # Not UML, for the reason `renice-check.nix` gives.
      vivarium.backend = "qemu";
      vivarium.cpus = 2;
    };
    phases.polkit = {
      script = ./polkit-check.py;
      after = [ "boot" ];
    };
  };
in
suite { name = "pymux-polkit"; } ''
  ln -s ${test.attempt} "$out/vivarium"
  cat ${test.attempt}/log
  exit "$(cat ${test.attempt}/status)"
''
// {
  inherit test;
}
