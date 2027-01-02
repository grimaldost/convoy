"""Suite-wide guards.

No unit test may reach a real agent spawn or a real credential, or leave files behind. Five
autouse guards hold this. Three keep a test off the developer's real state, one per path to it:

- **The convoy home** is pinned to a per-test directory, and the trusted-roots, gate-spec,
  session-project and gate-slot variables are cleared, so no test reads or writes the real trust
  list or oracles or waits for a gate of the machine, a run started inside a session sees no
  project of that session's, and one started by a gate gives the answers it gives outside one.
  The user's home folder is a per-test one too, for a process that is started without the first.
  So is the folder the accounts of the machine share, which is not there until a test makes it.
- **The Claude config dir** (``CLAUDE_CONFIG_DIR``) is pinned to an empty per-test directory, so
  the seat probe's free credential check never reads the developer's real one.
- **The folder gates record in** (``CONVOY_GATE_LOG_ROOT``) is one of the test session's own, so
  the folder each gate leaves piles up neither in the real temporary folder nor in one the
  machine set the variable to.

Two keep a test off a real spawn, one per spawn-reaching path:

- **The seat probe** is the spawn-reaching path inside ``run_series_headless`` that even a
  fully stubbed run crosses, so it is neutralized for every test by default — a test that
  exercises the probe's wiring overrides this with its own monkeypatch, and the probe's
  own unit tests call ``seat_probe.seat_problem`` directly, which this does not touch.
- **The spawn itself**: a :class:`HeadlessSpawn` left on the default ``claude`` binary —
  or pointed at the real installed one by absolute path — raises instead of launching.
  Every legitimate subprocess-path test points the spawn at a
  stub executable (see ``test_headless_spawn.py``), which the guard passes through
  untouched; reaching :meth:`spawn` on the real binary is only ever a forgotten stub. This
  used to be per-test convention — the exact arrangement under which a live seat silently
  turned five CLI tests into five real spawns per suite pass, and a seatless CI runner
  failed the same five.

Without these, a machine with a live ``claude`` seat spends real money per suite run and a
machine without one fails with a seat problem.
"""

import shutil
from pathlib import Path

import pytest
from hypothesis import settings

from convoy.interface.headless_spawn import HeadlessSpawn
from convoy.interface.spawn import SpawnRequest, SpawnResult

# Derived from the constructor rather than restated, so a renamed default cannot
# quietly turn this guard into a no-op.
_DEFAULT_BINARY = HeadlessSpawn()._claude_bin

# The literal default is not the only spelling of the real binary: a spawn pointed at
# `shutil.which('claude')` names the same executable by absolute path. Resolved once here,
# so that arm of the guard exists exactly on the machines where the real binary does.
_real = shutil.which(_DEFAULT_BINARY)
_REAL_BINARY = Path(_real).resolve() if _real else None

# No property test is red for the time of one example, as on a CI machine. Without a deadline the
# health check of slow draws allows ten of them 30 seconds in all, and not one: in a fresh
# worktree the first draws take three on a quiet machine, since hypothesis then builds its tables
# of characters, which it keeps under ``.hypothesis``, and reads the constants in the code.
settings.register_profile('suite', deadline=None)
settings.load_profile('suite')


@pytest.fixture(autouse=True)
def _no_real_convoy_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Every test has a convoy home of its own, with its trust list, oracles and gate slots.

    Three scaffold tests once wrote pytest temp paths into the developer's real
    ``~/.convoy/hook-trust.toml`` — live trust entries at re-creatable paths. The home is
    pinned suite-wide so no test can reach the real one again. A host that sets no session
    project is the suite's default on every machine: a test that wants one sets it. So is one
    that says nothing about the slots, also when the suite itself runs as a check of a gate.
    """
    # Beside ``tmp_path``, not inside it: many tests gate that folder, and a gate writes here.
    monkeypatch.setenv('CONVOY_HOME', str(tmp_path_factory.mktemp('convoy-home')))
    # A place of its own for the folder of the machine, for a process that is given this
    # environment and for a test that gives convoy another one.
    machine = tmp_path_factory.mktemp('machine') / 'convoy'
    monkeypatch.setenv('CONVOY_MACHINE_DIR', str(machine))
    monkeypatch.setattr('convoy.interface.machine.system_folder', lambda _env: machine)
    # Where convoy looks without that variable. The first is read on POSIX, the other on Windows.
    user_home = str(tmp_path_factory.mktemp('user-home'))
    for name in ('HOME', 'USERPROFILE'):
        monkeypatch.setenv(name, user_home)
    for name in ('CONVOY_GATE_SLOTS', 'CONVOY_GATE_WAIT_SECONDS', 'CONVOY_GATE_RUN'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv('CONVOY_TRUSTED_ROOTS', raising=False)
    monkeypatch.delenv('CONVOY_GATE_SPEC', raising=False)
    monkeypatch.delenv('CONVOY_PROJECT_DIR', raising=False)
    monkeypatch.delenv('CLAUDE_PROJECT_DIR', raising=False)


@pytest.fixture(scope='session')
def _session_gate_records(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp('gate-records')


@pytest.fixture(autouse=True)
def _no_real_gate_records(monkeypatch: pytest.MonkeyPatch, _session_gate_records: Path) -> None:
    """Gates record under the session's directory, here and in a child process.

    A gate leaves its folder on purpose, so a suite that runs hundreds of gates would leave
    hundreds of folders. A child given an environment of its own needs the variable in it, and
    a test of the default itself clears the variable.
    """
    monkeypatch.setenv('CONVOY_GATE_LOG_ROOT', str(_session_gate_records))


@pytest.fixture(params=['CLAUDE_PROJECT_DIR', 'CONVOY_PROJECT_DIR'])
def session_project_env(request: pytest.FixtureRequest) -> str:
    """The variable a scenario names its session project with: each runs under both names."""
    return request.param


@pytest.fixture(autouse=True)
def _no_real_claude_config_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Every test sees its own empty Claude config dir, outside ``tmp_path``.

    The seat probe's free credential check reads the operator's real config dir when a test
    passes no ``environ``; a developer whose on-disk credential was expired saw 13 failures
    that CI, which has no credential, never sees.
    """
    # Beside ``tmp_path``, not inside it: tests that assert their own tree is empty must not see it.
    config_dir = tmp_path_factory.mktemp('claude-config')
    monkeypatch.setenv('CLAUDE_CONFIG_DIR', str(config_dir))


@pytest.fixture(autouse=True)
def _no_real_seat_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr('convoy.interface.run_service.seat_problem', lambda *_a, **_k: None)


@pytest.fixture(autouse=True)
def _no_real_agent_spawn(monkeypatch: pytest.MonkeyPatch) -> None:
    real_spawn = HeadlessSpawn.spawn

    def guarded(self: HeadlessSpawn, request: SpawnRequest, cwd: Path) -> SpawnResult:
        binary = self._claude_bin
        is_real = binary == _DEFAULT_BINARY or (
            _REAL_BINARY is not None and Path(binary).resolve() == _REAL_BINARY
        )
        if is_real:
            raise RuntimeError(
                'real agent spawn reached from the unit suite: this HeadlessSpawn names the '
                'real binary. Point it at a stub executable, or stub the spawn.'
            )
        return real_spawn(self, request, cwd)

    monkeypatch.setattr(HeadlessSpawn, 'spawn', guarded)
