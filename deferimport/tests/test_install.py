from __future__ import annotations

import compileall
import os
import shutil
import subprocess
import sys

import pytest

from probes import FIXTURES, MECHANISMS, PACKAGE, run

LAZY = [mechanism for mechanism in MECHANISMS if mechanism != "eager"]

COUNT = """
load("app.plain")
from deferimport import hook
result = [ran(), dict(hook.STATS)]
"""


@pytest.mark.parametrize("mechanism", LAZY)
def test_a_module_with_a_pyc_beside_it_still_goes_lazy(mechanism, tmp_path):
    # An installed package carries a `__pycache__` beside every source:
    # proxies bypass it, and native reads it.
    fixtures = tmp_path / "fixtures"
    shutil.copytree(FIXTURES, fixtures)
    assert compileall.compile_dir(fixtures, quiet=1)
    ran, stats = run(mechanism, COUNT, fixtures=fixtures, cache=tmp_path / "cache")
    assert not ran
    assert stats["lazy"] >= 1


def test_the_second_start_reads_the_rewrite_from_the_cache(tmp_path):
    first = run("proxies", COUNT, cache=tmp_path)[1]
    second = run("proxies", COUNT, cache=tmp_path)[1]
    assert first["cached"] == 0
    assert second["cached"] == second["modules"] >= 1
    assert second["lazy"] == first["lazy"]


def test_a_prebuilt_cache_is_read_and_the_users_is_not_written(tmp_path):
    prebuilt = tmp_path / "prebuilt"
    written = run(
        "proxies",
        "from deferimport.prebuild import prebuild\nresult = prebuild(%r, paths=[%r], workers=1)"
        % (str(prebuilt), str(FIXTURES)),
        cache=tmp_path / "while-prebuilding",
    )
    assert written >= 1

    ran, stats = run("proxies", COUNT, cache=tmp_path / "user", prebuilt=prebuilt)

    assert not ran
    assert stats["cached"] == stats["modules"] >= 1
    # The probe reads its answer back with `json`, which no fixture holds.
    user = tmp_path / "user"
    assert not [one.name for one in user.iterdir() if one.name.startswith("app.")] if user.exists() else True


def test_a_cache_that_cannot_be_written_costs_nothing_but_the_parse(tmp_path):
    blocked = tmp_path / "file"
    blocked.write_text("")
    ran, stats = run("proxies", COUNT, cache=blocked / "under-a-file")
    assert not ran
    assert stats["cached"] == 0


@pytest.mark.skipif("native" not in MECHANISMS, reason="3.15 only")
def test_native_writes_no_cache(tmp_path):
    ran, stats = run("native", COUNT, cache=tmp_path / "cache")
    assert not ran
    assert stats["lazy"] >= 1
    assert not (tmp_path / "cache").exists()


def test_a_rewrite_says_no_syntax_warning(tmp_path):
    # The installer's compile already said it. Under `error` a warning
    # that escaped the rewrite would fail the import.
    answer = run(
        "proxies",
        "load('app.warns')\nresult = ran()",
        cache=tmp_path,
        env={"PYTHONWARNINGS": "error::SyntaxWarning"},
    )
    assert answer is False


def test_eager_in_the_environment_installs_nothing(tmp_path):
    answer = run(
        "proxies",
        "import deferimport\nresult = [deferimport.installed() is None, ran() or load('app.plain') and ran()]",
        cache=tmp_path,
        env={"DEFERIMPORT": "eager"},
    )
    assert answer == [True, True]


def test_installing_twice_gives_the_first_finder(tmp_path):
    answer = run(
        "proxies",
        "import deferimport, sys\nfirst = deferimport.installed()\n"
        "result = [deferimport.install() is first, sum(f is first for f in sys.meta_path)]",
        cache=tmp_path,
    )
    assert answer == [True, 1]


def test_a_lazy_name_a_destructor_reads_at_exit_is_bound(tmp_path):
    """
    `warnings` is loaded long before exit, so the destructor gets it, as
    without deferimport; not an import after the import system is gone.
    Lillecarl/pyterm#1011.
    """
    code = "import deferimport\ndeferimport.install('targets=warnings', mechanism='proxies')\nimport app.dies_late\n"
    environment = dict(os.environ, PYTHONPATH=os.pathsep.join([str(FIXTURES), str(PACKAGE)]))
    environment["DEFERIMPORT_CACHE"] = str(tmp_path)
    environment.pop("DEFERIMPORT", None)
    done = subprocess.run([sys.executable, "-c", code], env=environment, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert "Exception ignored" not in done.stderr, done.stderr


def test_a_policy_that_takes_nothing_rewrites_nothing(tmp_path):
    stats = run("proxies", COUNT, policy="targets=nothing_by_this_name", cache=tmp_path)[1]
    assert stats["lazy"] == 0
