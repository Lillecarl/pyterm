# Every source the collection builds, each one a directory.
#
# Ten are in this tree. Each `package.nix` picks its own files with
# `lib.fileset`, so a `result` or a cache beside them changes no store path.
#
# Four come from outside, pinned in `flake.lock`: prompt-toolkit, because
# every patch there has to be one upstream could take; pyproject.nix;
# qutebrowser, our fork, which `nix/qutebrowser.nix` builds; and aid, whose
# model libraries pymux-ai takes.
# `nix/compat.nix` says how a checkout at ./prompt-toolkit replaces its pin.
inputs:
{
  pyte = ../pyte;
  ptyhost = ../ptyhost;
  ptterm = ../ptterm;
  txterm = ../txterm;
  pymux = ../pymux;
  pysmithay = ../pysmithay;
  pyterm-pytest = ../pyterm-pytest;
  deferimport = ../deferimport;
  ptkhx = ../ptkhx;
  fairclock = ../fairclock;
  # A lab, with no repository of its own: no flake.nix, so the export leaves it out.
  zmqlab = ../zmqlab;
  # The messaging library, under a placeholder name and with no repository yet.
  tether = ../tether;
  # flake-compatish gives an overridden input's outPath as a path, which
  # copies the checkout into the store, and a pinned one as a store path.
  prompt-toolkit = inputs.prompt-toolkit.outPath;
  pyproject-nix = inputs.pyproject-nix.outPath;
  qutebrowser = inputs.qutebrowser.outPath;
  aid = inputs.aid.outPath;
}
