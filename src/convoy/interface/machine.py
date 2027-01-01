"""The one folder of a machine that the gates of every account share (shell).

It holds ``machine.toml``, the settings of every gate of the machine, and ``slots/``, where the
lock files of its slots lie. Without it each account has its own (``convoy.interface.gate_slot``,
which reads the file and keeps the queue), and two of them do not wait for each other. A gate
never makes it: :func:`init_machine` does, once, for ``convoy machine init``.

Who may do what in it is set outright when it is made, and not left to what the account that makes
it happens to give a new file:

- every account reads the folder and the file, and only the account that made them writes there. So
  nobody else can change the file, nor replace it through the folder;
- every account makes, opens and locks the files of ``slots/``. On POSIX the folder is sticky, so
  an account deletes its own files alone. Windows refuses to delete a file that is open, which is
  what a file of the queue is while it counts.

On Windows an administrator who did not make the folder has to take it over first, as the system
lets one do.
"""

import ctypes
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from convoy.interface.gate_slot import MACHINE_FILE

# Moves the folder, for a machine that keeps such things elsewhere, and for a test.
MACHINE_DIR_ENV = 'CONVOY_MACHINE_DIR'
SLOTS_FOLDER = 'slots'

_FILE_TEXT = """\
# The settings of convoy on this machine, for the gates of every account. They are used in place
# of an account's own machine.toml, and a variable of the environment wins over them.
convoy_schema = 1

[gate]
# How many gates run their checks at once. 0 is no limit.
slots = 1
# Whether a gate of the hook waits for a slot. With false it runs beside the others.
hook_waits_for_slot = true
# How long a gate waits for a slot, in whole seconds. Without the key there is no limit.
# wait_seconds = 600
"""


class MachineFolderError(ValueError):
    """The folder of the machine cannot be made, or not so that it is safe to share."""


@dataclass(frozen=True)
class MachineFolder:
    """What :func:`init_machine` found or made."""

    path: Path
    # False for a folder that had all its parts, of which nothing was changed.
    made: bool


def machine_folder(env: Mapping[str, str]) -> Path:
    """Where the folder of this machine is, or would be.

    ``$CONVOY_MACHINE_DIR`` when it is set and not empty, else :func:`system_folder`.
    """
    explicit = env.get(MACHINE_DIR_ENV)
    if not explicit:
        return system_folder(env)
    try:
        return Path(explicit).absolute()
    except OSError:
        return Path(explicit)  # a relative one, in a directory that is gone


def system_folder(env: Mapping[str, str], *, platform: str = sys.platform) -> Path:
    """convoy's folder in the place the system has for data of the whole machine."""
    if platform == 'win32':
        # A plain mapping tells case apart, which the environment of Windows does not.
        data = env.get('ProgramData') or env.get('PROGRAMDATA') or 'C:\\ProgramData'
        return Path(data, 'convoy')
    if platform == 'darwin':
        return Path('/Library/Application Support/convoy')
    return Path('/var/lib/convoy')


def shared_folder(env: Mapping[str, str]) -> Path | None:
    """The folder of this machine when its gates can share it; one with no ``slots/`` is none."""
    folder = machine_folder(env)
    return folder if (folder / SLOTS_FOLDER).is_dir() else None


def init_machine(env: Mapping[str, str]) -> MachineFolder:
    """Make the folder of this machine, with its file and its ``slots/``, or what it lacks of them.

    Raises :class:`MachineFolderError`, which names the folder, when a part cannot be made and
    when the folder is there and belongs to another account: that one could replace the file.
    """
    folder = machine_folder(env)
    file, slots = folder / MACHINE_FILE, folder / SLOTS_FOLDER
    if file.is_file() and slots.is_dir():
        return MachineFolder(folder, made=False)
    try:
        folder.parent.mkdir(parents=True, exist_ok=True)
        # Each part is made for its account alone and opened to the others after, and ``slots/``
        # comes last: a gate takes a folder without it for none.
        _make_for_me(folder)
        if not _is_mine(folder):
            raise MachineFolderError(
                f'{folder} belongs to another account, which could replace what is made in it; '
                f'remove it, or name another folder in {MACHINE_DIR_ENV}'
            )
        _let_all_read(folder)
        if not file.is_file():
            with file.open('x', encoding='utf-8', newline='\n') as text:
                text.write(_FILE_TEXT)
        _let_all_read(file)
        _make_for_me(slots)
        _let_all_use(slots)
    except (OSError, ValueError) as exc:
        if isinstance(exc, MachineFolderError):
            raise
        raise MachineFolderError(f'the machine folder {folder} cannot be made: {exc}') from exc
    return MachineFolder(folder, made=True)


def _make_for_me(folder: Path) -> None:
    """Make *folder*, which no other account can enter yet; one that is there stays as it is."""
    try:
        os.mkdir(folder, 0o700)
    except FileExistsError:
        if not folder.is_dir():
            raise


if sys.platform == 'win32':
    # What an account may do, as Windows writes it: all of it; read; read, write and delete. Given
    # to the files and folders that will be made inside too.
    _ALL, _READ, _MODIFY = 'FA', '0x1200a9', '0x1301bf'
    # Every account that has signed in.
    _EVERYBODY = 'AU'
    _FILE_OBJECT = 1
    _OWNER, _RIGHTS = 0x00000001, 0x00000004
    # Instead of what the folder above would give, and not beside it.
    _NOTHING_FROM_ABOVE = 0x80000000
    _TOKEN_QUERY = 0x0008
    _TOKEN_USER = 1
    # The group of the administrators and the system itself, which own what an installer makes.
    _SYSTEM_OWNERS = frozenset({'S-1-5-32-544', 'S-1-5-18'})

    _advapi32 = ctypes.WinDLL('advapi32', use_last_error=True)
    _kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    _kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    _kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
    _kernel32.LocalFree.argtypes = (ctypes.c_void_p,)
    _advapi32.OpenProcessToken.argtypes = (ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p)
    _advapi32.GetTokenInformation.argtypes = (
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_void_p,
    )
    _advapi32.ConvertSidToStringSidW.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
    _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = (
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_void_p,
    )
    _advapi32.GetSecurityDescriptorDacl.argtypes = (ctypes.c_void_p,) * 4
    _advapi32.SetNamedSecurityInfoW.argtypes = (
        ctypes.c_wchar_p,
        ctypes.c_int,
        ctypes.c_uint32,
        *((ctypes.c_void_p,) * 4),
    )
    _advapi32.GetNamedSecurityInfoW.argtypes = (
        ctypes.c_wchar_p,
        ctypes.c_int,
        ctypes.c_uint32,
        *((ctypes.c_void_p,) * 5),
    )

    def _call(worked: int) -> None:
        """Raise what the system said of a call that did not work."""
        if not worked:
            raise ctypes.WinError(ctypes.get_last_error())

    def _sid_text(sid: ctypes.c_void_p) -> str:
        text = ctypes.c_wchar_p()
        _call(_advapi32.ConvertSidToStringSidW(sid, ctypes.byref(text)))
        try:
            return text.value or ''
        finally:
            _kernel32.LocalFree(text)

    def _my_sid() -> str:
        """The account this process runs as, as its security identifier."""
        token = ctypes.c_void_p()
        process = _kernel32.GetCurrentProcess()
        _call(_advapi32.OpenProcessToken(process, _TOKEN_QUERY, ctypes.byref(token)))
        try:
            size = ctypes.c_uint32()
            # Asked first for the size alone, which the system answers with a refusal.
            _advapi32.GetTokenInformation(token, _TOKEN_USER, None, 0, ctypes.byref(size))
            user = ctypes.create_string_buffer(size.value)
            _call(_advapi32.GetTokenInformation(token, _TOKEN_USER, user, size, ctypes.byref(size)))
            # The answer begins with a pointer to the identifier, which lies behind it.
            return _sid_text(ctypes.cast(user, ctypes.POINTER(ctypes.c_void_p))[0])
        finally:
            _kernel32.CloseHandle(token)

    def _is_mine(folder: Path) -> bool:
        owner, descriptor = ctypes.c_void_p(), ctypes.c_void_p()
        error = _advapi32.GetNamedSecurityInfoW(
            str(folder),
            _FILE_OBJECT,
            _OWNER,
            ctypes.byref(owner),
            None,
            None,
            None,
            ctypes.byref(descriptor),
        )
        if error:
            raise ctypes.WinError(error)
        try:
            return _sid_text(owner) in _SYSTEM_OWNERS | {_my_sid()}
        finally:
            _kernel32.LocalFree(descriptor)

    def _set_rights(path: Path, others: str) -> None:
        """Give this account everything on *path*, the others *others*, and nobody anything else."""
        inside = 'OICI' if path.is_dir() else ''
        rights = f'D:P(A;{inside};{_ALL};;;{_my_sid()})(A;{inside};{others};;;{_EVERYBODY})'
        descriptor, rules = ctypes.c_void_p(), ctypes.c_void_p()
        there, by_default = ctypes.c_int(), ctypes.c_int()
        _call(
            _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                rights, 1, ctypes.byref(descriptor), None
            )
        )
        try:
            _call(
                _advapi32.GetSecurityDescriptorDacl(
                    descriptor,
                    ctypes.byref(there),
                    ctypes.byref(rules),
                    ctypes.byref(by_default),
                )
            )
            error = _advapi32.SetNamedSecurityInfoW(
                str(path), _FILE_OBJECT, _RIGHTS | _NOTHING_FROM_ABOVE, None, None, rules, None
            )
            if error:
                raise ctypes.WinError(error)
        finally:
            _kernel32.LocalFree(descriptor)

    def _let_all_read(path: Path) -> None:
        _set_rights(path, _READ)

    def _let_all_use(folder: Path) -> None:
        _set_rights(folder, _MODIFY)

else:

    def _is_mine(folder: Path) -> bool:
        return folder.stat().st_uid == os.geteuid()

    def _let_all_read(path: Path) -> None:
        path.chmod(0o755 if path.is_dir() else 0o644)

    def _let_all_use(folder: Path) -> None:
        # Sticky: an account deletes and renames its own files in it, and no other's.
        folder.chmod(0o1777)
