"""The codes a convoy process exits with (pure).

One table for every command; ``docs/design/02-formats.md`` says which command ends with which.
They live here so that no module of the gate has to load the run driver to name one. ``convoy
hook`` speaks the hook protocol's codes instead (``convoy.interface.hook``).
"""

EXIT_OK = 0
EXIT_BLOCKED = 1
EXIT_INFRASTRUCTURE = 2
EXIT_USAGE = 3
EXIT_BUDGET = 4
# Of ``convoy verify`` alone: every check is covered, one of them by an accepted red.
EXIT_ACCEPTED = 5
