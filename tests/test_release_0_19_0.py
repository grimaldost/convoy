"""The 0.19.0 cut keeps its record: the changelog section and the backlog rows.

The cut serves the 2026-12-06 round (T117a, T118a, T95a with T84b's remainder, T102a). These
checks hold after later releases too. The version sites agreeing with each other, and the lock
following them, are guarded by `test_manifest.py::test_versions_are_locked` and `uv lock --check`.
"""

import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_VERSION = '0.19.0'
_ROWS = {
    'CONV-B77': 'T117a',
    'CONV-B78': 'T118a',
    'CONV-B79': 'T95a',
    'CONV-B80': 'T102a',
}


def _read(*parts: str) -> str:
    return _ROOT.joinpath(*parts).read_text(encoding='utf-8')


def test_the_changelog_has_the_release_section_with_its_framing() -> None:
    changelog = _read('CHANGELOG.md')
    match = re.search(
        rf'^## \[{re.escape(_VERSION)}\] - \d{{4}}-\d{{2}}-\d{{2}}\n(.*?)(?=^## \[|\Z)',
        changelog,
        re.M | re.S,
    )
    assert match is not None, 'no [0.19.0] section'
    body = match.group(1)
    assert body.lstrip().startswith('**Minor**'), 'the framing paragraph opens the section'
    assert body.count('(consumer-affecting)') >= 2


def test_the_backlog_records_the_round_and_maps_every_row() -> None:
    backlog = _read('docs', 'backlog.md')
    heading = 'Built in the 2026-12-06 round (served by 0.19.0)'
    assert f'### {heading}' in backlog
    section = backlog.split(f'### {heading}', 1)[1].split('\n### ', 1)[0]
    for row, triage in _ROWS.items():
        assert f'| {row} ({triage}' in section, row
        assert f'| {triage}' in backlog.split('## Row-ID map', 1)[1], triage
    assert 'T84b' in backlog.split('## Row-ID map', 1)[1]
    assert section.count('| 0.19.0 |') == len(_ROWS)
