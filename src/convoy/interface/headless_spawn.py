"""Headless agent spawn — drive the ``claude`` CLI as a subprocess (shell).

This is the v1 :class:`~convoy.interface.spawn.AgentSpawn` implementation: it runs
``claude -p <brief> --output-format stream-json`` as a detached child process, streams the
newline-delimited JSON it writes to stdout, and materializes the final ``result`` event
into a :class:`~convoy.interface.spawn.SpawnEconomy` for the telemetry record.

It is written to the non-optional invariants the design pins for a scored, reproducible
spawn:

* **Credential-only config isolation** — the child sees a ``CLAUDE_CONFIG_DIR`` pointing at
  a directory that holds the authenticating credential and nothing else, so no ambient
  project config, memory, or history leaks into the run.
* **Env strip of billing / routing overrides** — API keys, auth tokens, base-URL
  overrides, and alternate-backend routing flags are removed from the child environment, so
  a stray host variable cannot silently re-route the spawn to a different backend or change
  who pays (which would break both the isolation claim and cost comparability).
* **Whole-process-tree kill on timeout** — the CLI spawns tool grandchildren; a naive
  ``run`` timeout kills only the direct child and orphans them into the scored workspace.
  The child is launched in its own session/group (POSIX) or process group (Windows) so the
  whole tree can be reaped via :func:`~convoy.interface.proc.kill_process_tree`. The wait
  after the kill has a limit, whatever the kill did not reach.
* **Partial-stream economy recovery** — a stream cut off mid-line (a timeout kill, a crash)
  still yields whatever economy the assistant messages carried before it ended.
* **Infrastructure-failure classification** — an auth-expired, usage-limit, or
  retry-exhausted signature is reported as ``'infrastructure'`` so a driver halts cleanly
  instead of scoring the run.

The reported ``cost_usd`` is exactly what the CLI reports; it may be ``0`` under
subscription auth, and a later layer fills the estimate — this adapter does not estimate.
"""

import json
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from convoy.interface.config_isolation import write_isolation_settings
from convoy.interface.proc import wait_with_timeout
from convoy.interface.spawn import SpawnEconomy, SpawnRequest, SpawnResult

# Host environment variables that would divert a spawn off the isolated credential: an API
# key or auth token bills a different account, and a base-URL override or alternate-backend
# routing flag sends the request to a different backend entirely. Any of these present in
# the host env would silently change who pays and which backend answers — breaking both the
# isolation guarantee and USD comparability — so they are stripped from every spawn env.
_ENV_STRIP: frozenset[str] = frozenset(
    {
        'ANTHROPIC_API_KEY',
        'ANTHROPIC_AUTH_TOKEN',
        'ANTHROPIC_BASE_URL',
        'ANTHROPIC_BEDROCK_BASE_URL',
        'ANTHROPIC_VERTEX_BASE_URL',
        'CLAUDE_CODE_USE_BEDROCK',
        'CLAUDE_CODE_USE_VERTEX',
        'AWS_BEARER_TOKEN_BEDROCK',
    }
)

# Auth / credential failures: the login is broken or expired. Never a task outcome, and no
# number of retries can fix it — classified infrastructure so a driver halts cleanly.
_AUTH_RE = re.compile(
    r'(invalid api key'
    r'|authentication.{0,20}fail'
    r'|not logged ?in'
    r'|please run.{0,20}/?login'
    r'|unauthorized'
    r'|invalid.{0,20}credential'
    r'|oauth.{0,20}(expired|invalid)'
    r'|credit balance is too low)',
    re.IGNORECASE,
)

# Usage-limit / quota exhaustion: a hard cap distinct from a transient rate limit. Includes
# the CLI's rolling-window "session limit — resets HH:MM" wording. Classified infrastructure
# so a matrix stops cleanly instead of scoring the refusal.
_USAGE_LIMIT_RE = re.compile(
    r'(usage limit'
    r'|usage cap'
    r'|reached your (usage |monthly |weekly )?limit'
    r'|limit reached'
    r'|quota (exceeded|exhausted)'
    r'|out of (credits|quota)'
    r'|session limit'
    r'|upgrade to (pro|max))',
    re.IGNORECASE,
)

# Retry exhaustion: transient failures were retried until the attempt budget ran out. The
# spawn never produced a task result, so it is infrastructure, not a task outcome.
_RETRY_EXHAUSTED_RE = re.compile(
    r'(retr(y|ies).{0,20}(exhausted|exceeded)'
    r'|max.{0,12}retr(y|ies)'
    r'|exhausted.{0,12}retr(y|ies)'
    r'|giving up after.{0,20}(attempt|retr))',
    re.IGNORECASE,
)


# The CLI's ``result`` subtype when a spawn was cut short by its ``--max-budget-usd`` cap. A
# budget truncation is a governance limit — not infrastructure, not a clean task result — so
# convoy classifies it distinctly and the driver halts the PR (truncated work is untrustworthy).
_BUDGET_RESULT_SUBTYPE = 'error_max_budget_usd'

# Every ``result`` subtype convoy has an explicit decision for, and what that decision is.
# This is the structured signal the CLI already publishes, and it is preferred over matching
# the CLI's prose wherever it exists — prose is a permanent tax with a silent failure mode.
#
# A NON-SUCCESS spawn whose subtype is not in here is classified ``infrastructure``, not
# scored. An unrecognised error name is a reason convoy does not understand, and "clean task
# result with zero economy" is the one guess that is wrong silently and costs money: an
# operator then sees a blocked run with $0 spend and no diagnosis. The recovery when the CLI
# ships a new subtype is to add it here with a recorded decision, not to widen the guess.
_RESULT_SUBTYPES: dict[str, str] = {
    'success': 'ok',
    # The agent ran and produced work; the task itself did not succeed. A task outcome, so
    # the driver commits and gates it — the gate is the arbiter, not the exit code.
    'error_during_execution': 'ok',
    'error_max_turns': 'ok',
    _BUDGET_RESULT_SUBTYPE: 'budget',
}


# How much of the deciding text to carry as the spawn's ``diagnosis``. The HEAD, not the
# tail: a diagnosis leads with the diagnosis, unlike a raw stream whose useful part is at
# the end. Bounded because this is embedded in one-line messages, not stored.
_DIAGNOSIS_CHARS = 300

# Said plainly when the CLI failed before emitting a ``result`` event and wrote nothing on
# stderr either. It is a real diagnosis: "the CLI never ran the task" is the whole finding.
_NO_RESULT_DIAGNOSIS = 'the CLI exited nonzero without emitting a result event'


def _is_infrastructure_signature(text: str) -> bool:
    """True when ``text`` carries an auth / usage-limit / retry-exhausted signature."""
    return bool(
        _AUTH_RE.search(text) or _USAGE_LIMIT_RE.search(text) or _RETRY_EXHAUSTED_RE.search(text)
    )


def _one_line(text: str, subtype: str) -> str:
    """``text`` as a bounded single line, or the result subtype when it carries nothing.

    Whitespace is collapsed rather than preserved because the destination is a one-line
    message — a ``Problem`` rendered one per line, a reporter line — and an embedded newline
    would silently break that layout for every reader downstream. The subtype fallback keeps
    the field useful when the CLI failed without prose: ``error_during_execution`` is thin,
    but it is a name, and the raw stream is still there for the reader who needs more.
    """
    head = ' '.join(text.split())[:_DIAGNOSIS_CHARS].strip()
    if head:
        return head
    return f'result subtype {subtype!r}' if subtype else ''


@dataclass
class _Parsed:
    """Economy and outcome fields recovered from one spawn's stream-json output."""

    result_text: str = ''
    cost_usd: float = 0.0
    num_turns: int = 0
    duration_s: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    model: str = ''
    is_error: bool = False
    saw_result: bool = False
    subtype: str = ''


def _tokens(usage: Mapping[str, Any]) -> tuple[int, int]:
    """``(input, output)`` token counts from a CLI usage mapping, defensively.

    Input folds in the cache read / creation buckets the CLI reports separately so a
    cached-heavy run is not undercounted to near zero.
    """
    tin = int(usage.get('input_tokens') or 0)
    tin += int(usage.get('cache_read_input_tokens') or 0)
    tin += int(usage.get('cache_creation_input_tokens') or 0)
    tout = int(usage.get('output_tokens') or 0)
    return tin, tout


def _parse_stream(stdout: str) -> _Parsed:
    """Parse ``--output-format stream-json`` NDJSON into economy fields, defensively.

    Each non-empty line is one JSON object. A line that fails to parse (the fragment a
    timeout kill leaves mid-write) is skipped. The terminal ``result`` event carries the
    authoritative economy; when the stream ends before it arrives, usage and turn count are
    recovered from the last assistant message so a partial run still reports what it burned.
    """
    parsed = _Parsed()
    last_assistant_usage: dict[str, Any] = {}
    assistant_turns = 0
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:  # json.JSONDecodeError is a ValueError subclass
            continue  # a line cut off mid-write — tolerate it
        if not isinstance(obj, dict):
            continue
        kind = obj.get('type')
        if kind == 'system' and obj.get('subtype') == 'init':
            model = obj.get('model')
            if isinstance(model, str) and model:
                parsed.model = model
        elif kind == 'assistant':
            msg = obj.get('message')
            if isinstance(msg, dict):
                usage = msg.get('usage')
                if isinstance(usage, dict):
                    last_assistant_usage = usage
                    assistant_turns += 1
                model = msg.get('model')
                if isinstance(model, str) and model and not parsed.model:
                    parsed.model = model
        elif kind == 'result':
            parsed.saw_result = True
            subtype = obj.get('subtype')
            if isinstance(subtype, str):
                parsed.subtype = subtype
            result_text = obj.get('result')
            if isinstance(result_text, str):
                parsed.result_text = result_text
            cost = obj.get('total_cost_usd')
            if isinstance(cost, (int, float)):
                parsed.cost_usd = float(cost)
            turns = obj.get('num_turns')
            # The terminal result carries the authoritative turn count; when it omits or
            # mistypes num_turns, fall back to the assistant turns counted so far (the result
            # is terminal, so that count is complete) rather than silently reporting 0.
            parsed.num_turns = turns if isinstance(turns, int) else assistant_turns
            duration = obj.get('duration_ms')
            if isinstance(duration, (int, float)):
                parsed.duration_s = float(duration) / 1000.0
            parsed.is_error = bool(obj.get('is_error', parsed.is_error))
            usage = obj.get('usage')
            if isinstance(usage, dict):
                parsed.input_tokens, parsed.output_tokens = _tokens(usage)
            model = obj.get('model')
            if isinstance(model, str) and model:
                parsed.model = model
    if not parsed.saw_result:
        # Partial stream: recover what economy the assistant messages carried.
        parsed.input_tokens, parsed.output_tokens = _tokens(last_assistant_usage)
        parsed.num_turns = assistant_turns
    return parsed


def _classify(stderr: str, parsed: _Parsed, *, success: bool) -> tuple[str, str]:
    """The spawn's classification and the text that decided it.

    One function so the verdict and its evidence cannot drift: the ``diagnosis`` quotes
    whichever channel chose the classification. That is what lets a caller say *why* a spawn
    was called an infrastructure failure instead of dumping the whole stream and leaving the
    reader to find the sentence that mattered.

    Precedence, strongest signal first:

    1. The CLI's OWN stderr carrying an infra signature — a trustworthy channel, and it
       overrides even a budget cap (an auth/usage failure during a budget-capped run is
       still a real infra halt).
    2. A budget-cap result subtype — the authoritative "truncated by ``--max-budget-usd``".
    3. A cleanly successful spawn is a task result, whatever anything says. One that
       mentions "usage limit" (an error handler it wrote, a test name) stays ``'ok'`` with
       an empty diagnosis.
    4. A non-success spawn that produced **no ``result`` event at all** — the CLI never got
       as far as running the task. An argument the CLI rejects at parse (a flag renamed
       upstream, a value dropped from a choice list) lands here, and used to be scored as a
       clean task result with $0 economy while the seat probe, which blocks only on
       ``'infrastructure'``, waved it through.
    5. A non-success spawn whose AGENT-authored result text carries an infra signature — the
       weakest signal, so it must not override a budget subtype: an agent that merely wrote
       "limit reached" in its truncated output is task content, not an infra halt.
    6. A non-success spawn carrying a subtype outside :data:`_RESULT_SUBTYPES`. Convoy has
       no decision for it, and assuming a clean result is the assumption that fails silently.
    """
    if _is_infrastructure_signature(stderr):
        return 'infrastructure', _one_line(stderr, parsed.subtype)
    if parsed.subtype == _BUDGET_RESULT_SUBTYPE:
        return 'budget', _one_line(parsed.result_text, parsed.subtype)
    if success:
        return 'ok', ''
    if not parsed.saw_result:
        return 'infrastructure', _one_line(stderr, parsed.subtype) or _NO_RESULT_DIAGNOSIS
    if _is_infrastructure_signature(parsed.result_text):
        return 'infrastructure', _one_line(parsed.result_text, parsed.subtype)
    if _RESULT_SUBTYPES.get(parsed.subtype) != 'ok':
        return 'infrastructure', _one_line(parsed.result_text, parsed.subtype)
    return 'ok', ''


class HeadlessSpawn:
    """An :class:`~convoy.interface.spawn.AgentSpawn` that drives the ``claude`` CLI headless.

    Each :meth:`spawn` invokes ``claude -p <brief> --output-format stream-json`` in a
    detached child process under an isolated, credential-only ``CLAUDE_CONFIG_DIR``, parses
    the streamed economy from the final ``result`` event, and returns a
    :class:`~convoy.interface.spawn.SpawnResult`.
    """

    def __init__(self, claude_bin: str = 'claude', config_dir: Path | None = None) -> None:
        """Bind the CLI executable and the optional credential-only config directory.

        ``claude_bin`` is the executable (or a stub, for tests). ``config_dir``, when given,
        is passed as ``CLAUDE_CONFIG_DIR`` so the spawn authenticates from it and sees no
        other project config; when ``None`` the child inherits the host's config directory.
        """
        self._claude_bin = claude_bin
        self._config_dir = config_dir

    def _build_argv(self, request: SpawnRequest, settings_layer: Path | None = None) -> list[str]:
        """Assemble the ``claude`` argv from ``request``. Pure — no I/O.

        The budget bound is ``--max-budget-usd`` (the installed CLI's spend cap). ``--verbose``
        is required for ``stream-json`` to emit its per-event stream. There is no
        auto-approve flag: the pinned ``--permission-mode`` plus the explicit
        ``--allowed-tools`` allowlist is the boundary. ``settings_layer``, when given, is the
        isolation layer passed with ``--settings``.
        """
        argv = [
            self._claude_bin,
            '-p',
            request.brief,
            '--output-format',
            'stream-json',
            '--verbose',
            '--model',
            request.model,
            '--effort',
            request.effort,
            '--permission-mode',
            request.permission_mode,
            '--no-session-persistence',
        ]
        if request.tools:
            argv += ['--allowed-tools', ','.join(request.tools)]
        if request.budget_usd:
            argv += ['--max-budget-usd', str(request.budget_usd)]
        if settings_layer is not None:
            argv += ['--settings', str(settings_layer)]
        return argv

    def _build_env(self) -> dict[str, str]:
        """The child environment: the host env minus billing/routing diverters, with
        ``CLAUDE_CONFIG_DIR`` pinned to the credential-only directory when one was given.

        Under isolation the account's claude.ai connectors are turned off too: they reach a
        session whatever its config dir, and whether they arrive before the first turn
        varies from spawn to spawn.
        """
        env = os.environ.copy()
        for name in _ENV_STRIP:
            env.pop(name, None)
        if self._config_dir is not None:
            env['CLAUDE_CONFIG_DIR'] = str(self._config_dir)
            env['ENABLE_CLAUDEAI_MCP_SERVERS'] = 'false'
        return env

    def _economy(
        self, parsed: _Parsed, request: SpawnRequest, fallback_duration_s: float
    ) -> SpawnEconomy:
        """Build the :class:`SpawnEconomy` from parsed fields, falling back on wall time.

        ``effective_model`` falls back to ``request.model`` when the stream carried no
        model (a timeout or crash kills it before the ``system/init`` event), so a
        telemetry consumer never reads a blank model on a partial spawn.
        """
        duration_s = parsed.duration_s if parsed.duration_s else fallback_duration_s
        return SpawnEconomy(
            input_tokens=parsed.input_tokens,
            output_tokens=parsed.output_tokens,
            num_turns=parsed.num_turns,
            duration_s=duration_s,
            cost_usd=parsed.cost_usd,
            effective_model=parsed.model or request.model,
        )

    def spawn(self, request: SpawnRequest, cwd: Path) -> SpawnResult:
        """Run the CLI against ``request`` in ``cwd`` and return its result plus economy.

        Launches the child detached (own session on POSIX, own process group on Windows) so
        the whole tree can be reaped, and collects its output with
        :func:`~convoy.interface.proc.wait_with_timeout`. On a timeout, which kills the process
        tree, it recovers whatever economy streamed before the kill and returns an
        ``'infrastructure'`` result, whose ``diagnosis`` says so when the agent, or a process
        that holds its output, survived the timeout. Otherwise the stream is parsed and the run is
        classified ``'infrastructure'`` on an auth / usage-limit / retry-exhausted signature, or
        ``'ok'`` on any real task result.
        """
        layer = (
            write_isolation_settings(self._config_dir, cwd)
            if self._config_dir is not None
            else None
        )
        argv = self._build_argv(request, layer)
        env = self._build_env()

        # Launch detached from convoy's own group/session so the whole tree can be killed on
        # timeout (a naive timeout would orphan the CLI's tool grandchildren into the scored
        # workspace). Both knobs are passed on every platform at their no-op defaults so the
        # Popen overload still resolves; the Windows flag is only read under the win32 guard.
        creationflags = 0
        new_session = False
        if sys.platform == 'win32':
            creationflags = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            new_session = True

        child = subprocess.Popen(
            argv,
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            env=env,
            creationflags=creationflags,
            start_new_session=new_session,
        )
        assert child.stdin is not None
        child.stdin.close()
        ended = wait_with_timeout(child, request.timeout_seconds)
        stdout, stderr = ended.stdout, ended.stderr
        parsed = _parse_stream(stdout)
        exit_code = ended.exit_code

        if ended.timed_out:
            # Stated here rather than looked for in the stream: the timeout IS the
            # diagnosis, and whatever the CLI was saying when it was killed is not.
            diagnosis = f'no result within the {request.timeout_seconds}s timeout'
            if ended.survivor:
                # No kill is named: on Windows an agent that has exited gets none.
                diagnosis += (
                    '; the agent or a process it started survived it '
                    'and may still write in the workspace'
                )
            return SpawnResult(
                exit_code=exit_code,
                output=stdout + stderr,
                economy=self._economy(
                    parsed, request, fallback_duration_s=float(request.timeout_seconds)
                ),
                classification='infrastructure',
                diagnosis=diagnosis,
            )

        success = exit_code == 0 and not parsed.is_error

        # The verdict and the text that decided it come from one place, so a caller can
        # report why without re-deriving it (see _classify for the precedence).
        classification, diagnosis = _classify(stderr, parsed, success=success)

        return SpawnResult(
            exit_code=exit_code,
            output=stdout + stderr,
            economy=self._economy(parsed, request, fallback_duration_s=0.0),
            classification=classification,
            diagnosis=diagnosis,
        )
