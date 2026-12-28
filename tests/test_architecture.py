"""The core/ package is pure: it may not import from convoy.interface.

Guards the functional-core / imperative-shell boundary (docs/GUARDRAILS.md): the
engine's decisions must stay testable without I/O and reusable behind any surface.
"""

import ast
import subprocess
import sys
from pathlib import Path

import pytest

_CORE = Path(__file__).resolve().parent.parent / 'src' / 'convoy' / 'core'
_FORBIDDEN_PREFIX = 'convoy.interface'


def _imported_names(tree: ast.AST) -> list[str]:
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.append(node.module or '')
    return names


def test_core_imports_nothing_from_interface() -> None:
    """Every module under core/ is free of convoy.interface imports."""
    core_files = sorted(_CORE.rglob('*.py'))
    assert core_files, f'no core modules found under {_CORE}'

    offenders = [
        f'{path.relative_to(_CORE)}: {name}'
        for path in core_files
        for name in _imported_names(ast.parse(path.read_text(encoding='utf-8')))
        if name.startswith(_FORBIDDEN_PREFIX)
    ]
    assert offenders == []


@pytest.mark.parametrize('module', ['gate_service', 'hook', 'verify_service'])
def test_the_gate_s_modules_do_not_load_the_frozen_driver(module: str) -> None:
    """Asked of a fresh interpreter: what this one has loaded says nothing of an import."""
    script = (
        f'import sys, convoy.interface.{module}\n'
        'print([name for name in sys.modules\n'
        "       if name.startswith(('convoy.interface.drivers', 'convoy.loop'))])\n"
    )
    loaded = subprocess.run(
        [sys.executable, '-c', script],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding='utf-8',
        check=True,
    ).stdout.strip()
    assert loaded == '[]'


def test_the_exit_codes_are_the_ones_the_formats_document_lists() -> None:
    from convoy.core import exit_codes

    codes = (
        exit_codes.EXIT_OK,
        exit_codes.EXIT_BLOCKED,
        exit_codes.EXIT_INFRASTRUCTURE,
        exit_codes.EXIT_USAGE,
        exit_codes.EXIT_BUDGET,
        exit_codes.EXIT_ACCEPTED,
    )
    assert codes == (0, 1, 2, 3, 4, 5)
