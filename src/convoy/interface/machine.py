"""The one folder of a machine that the gates of every account share (shell).

It holds ``machine.toml``, the settings of every gate of the machine, and ``slots/``, where the
lock files of its slots lie. Without it each account has its own (``convoy.interface.gate_slot``,
which reads the file and keeps the queue), and two of them do not wait for each other. A gate
never makes it: :func:`init_machine` does, once, for ``convoy machine init``.

Who may do what in it is set outright when it is made, and not left to what the account that makes
it happens to give a new file:

- every account reads the folder and the file, and only the account that made them writes there. So
  nobody else can change the file, nor replace it through the folder;
- every account makes, opens and locks the files of ``slots/``, and none but that one takes the
  folder itself away. On POSIX it is sticky, so an account deletes its own files alone. Windows
  refuses to delete a file that is open, which is what a file of the queue is while it counts.

On Windows any account may make a folder in the place the system has for such data. So neither the
command nor a gate relies on one that another account made, or that leads elsewhere, and what is
made there with an administrator's rights is given to the group of the administrators, by which the
gates of the other accounts know it. An administrator who did not make the folder has to take it
over before changing it, as the system lets one do.
"""

import ctypes
import errno
import os
import stat
import sys
from collections.abc import Generator, Mapping
from contextlib import ExitStack, contextmanager, suppress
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
    # Whether the gates of every account take it (:func:`shared_folder`), or those of this one.
    for_all: bool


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


def shared_folder(env: Mapping[str, str]) -> tuple[Path | None, str]:
    """The folder of this machine when its gates can share it, or ``None`` and why there is none.

    One with no ``slots/`` is none. Nor is one in the system's place that any account may have
    made, as Windows lets each of them: there the folder and its parts have to belong to this
    account or to the system's own, and no part may be a link. What cannot be asked counts as such
    a part. A folder that ``$CONVOY_MACHINE_DIR`` names was chosen by whoever runs the gate, and is
    taken as it is.
    """
    folder = machine_folder(env)
    slots = folder / SLOTS_FOLDER
    if not env.get(MACHINE_DIR_ENV):
        for path in (folder, slots, folder / MACHINE_FILE):
            try:
                part = _ask(path)
                fault = '' if part is None else _fault(part)
            except (OSError, ValueError) as exc:
                fault = f'cannot be examined ({exc})'
            if fault:
                why = 'and while that is so the folder of this machine is not used'
                return None, f'{path} {fault}, {why}'
    if not slots.is_dir():
        return None, f'this machine has no folder for its slots ({folder})'
    return folder, ''


def fault_of(path: Path, kind: str) -> str | None:
    """Why *path* is no *kind*, ``file`` or ``folder``, that this account can rely on.

    ``''`` for one that is this account's or the system's own, and ``None`` for nothing. A link is a
    fault, whatever it leads to. Raises ``OSError`` when the system does not say.
    """
    part = _ask(path)
    if part is None:
        return None
    return _fault(part) or ('' if part.kind == kind else f'is not a {kind}')


def init_machine(env: Mapping[str, str]) -> MachineFolder:
    """Make the folder of this machine, with its file and its ``slots/``, or what it lacks of them.

    Raises :class:`MachineFolderError`, which names the folder or the part, when one cannot be made
    and when one that is there belongs to another account or is a link. Nothing is changed then: the
    other account could change what every account relies on, and a link would have the rights of
    something else set.
    """
    folder = machine_folder(env)
    parts = (folder, folder / MACHINE_FILE, folder / SLOTS_FOLDER)
    try:
        there = [_ours(path) for path in parts]
        made = [part and part.kind for part in there] != ['folder', 'file', 'folder']
        if made:
            folder.parent.mkdir(parents=True, exist_ok=True)
            _make(*parts)
            there = [_ours(path) for path in parts]
    except MachineFolderError:
        raise
    except (OSError, ValueError) as exc:
        raise MachineFolderError(f'the machine folder {folder} cannot be made: {exc}') from exc
    system = all(part is not None and part.owner in _SYSTEM_OWNERS for part in there)
    return MachineFolder(folder, made=made, for_all=system or bool(env.get(MACHINE_DIR_ENV)))


def _make(folder: Path, file: Path, slots: Path) -> None:
    """Make what is missing of the three, and set the rights of all of them.

    Each is opened and looked at again, since somebody may have put another one there after the
    first look, and is then kept open: its rights are set by what was opened and not by its name.
    All that are there are open before anything is changed.
    """
    with ExitStack() as held:

        def hold(path: Path, kind: str, within: int | None = None) -> int:
            opened = held.enter_context(_held(path, within))
            part = _look(opened)
            _refuse(path, _fault(part))
            if part.kind != kind:
                raise MachineFolderError(f'{path} is in the way: it is not a {kind}')
            if kind == 'file' and part.names > 1:
                _refuse(path, 'has more than one name, so it may be a file of something else')
            return opened

        _make_for_me(folder)
        root = hold(folder, 'folder')
        within = _inside(root)
        there: dict[Path, int] = {}
        for path, kind in ((file, 'file'), (slots, 'folder')):
            with suppress(FileNotFoundError):
                there[path] = hold(path, kind, within)
        # Each part is made for its account alone and opened to the others after, and ``slots/``
        # comes last: a gate takes a folder without it for none.
        _let_all_read(root)
        _give_to_the_system(folder)
        if file not in there:
            _write_settings(file, within)
            there[file] = hold(file, 'file', within)
        _let_all_read(there[file])
        _give_to_the_system(file)
        if slots not in there:
            _make_for_me(slots, within)
            there[slots] = hold(slots, 'folder', within)
        _let_all_use(there[slots])
        _give_to_the_system(slots)


def _ours(path: Path) -> _Part | None:
    """What *path* is, or ``None`` for nothing; refused when it is not to be relied on."""
    part = _ask(path)
    if part is not None:
        _refuse(path, _fault(part))
    return part


def _refuse(path: Path, fault: str) -> None:
    if fault:
        raise MachineFolderError(
            f'{path} {fault}; remove it, or name another folder in {MACHINE_DIR_ENV}'
        )


@dataclass(frozen=True)
class _Part:
    """What the system says of a file or folder itself, and not of what a link leads to."""

    # The account it belongs to, as the system numbers them.
    owner: str
    is_link: bool
    # ``folder``, ``file``, or ``''`` for anything else.
    kind: str
    # How many names it has: a file with two can be reached from another folder.
    names: int


def _fault(part: _Part) -> str:
    """Why *part* is not to be relied on; ``''`` when it is this account's or the system's own."""
    if part.is_link:
        return 'is a link or a junction'
    if part.owner not in _SYSTEM_OWNERS | {_my_id()}:
        return f'belongs to another account ({part.owner})'
    return ''


def _make_for_me(folder: Path, within: int | None = None) -> None:
    """Make *folder*, which no other account can enter yet; what is there stays as it is."""
    with suppress(FileExistsError):
        os.mkdir(_named(folder, within), 0o700, dir_fd=within)


def _write_settings(file: Path, within: int | None) -> None:
    """Make the new *file* with the defaults in it."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    fd = os.open(_named(file, within), flags, 0o600, dir_fd=within)
    with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as text:
        text.write(_FILE_TEXT)


def _named(path: Path, within: int | None) -> Path | str:
    """How *path* is called from the open folder *within*, or from anywhere."""
    return path if within is None else path.name


if sys.platform == 'win32':
    # What an account may do, as Windows writes it: all of it; read; read and write; read, write
    # and delete.
    _ALL, _READ, _WRITE, _MODIFY = 'FA', '0x1200a9', '0x1201bf', '0x1301bf'
    # Whom a right is for: the folder and what will be made in it, or the second alone.
    _AND_INSIDE, _INSIDE_ALONE = 'OICI', 'OICIIO'
    # Every account that has signed in.
    _EVERYBODY = 'AU'
    _FILE_OBJECT = 1
    _OWNER, _RIGHTS = 0x00000001, 0x00000004
    # What a handle may be used for: reading the folder or the file, its owner and rights, its
    # attributes, and setting the rights.
    _READ_DATA, _READ_RIGHTS, _READ_ATTRIBUTES, _SET_RIGHTS = 0x1, 0x20000, 0x80, 0x40000
    _SET_OWNER = 0x80000
    _SHARE_READ, _SHARE_ALL = 0x1, 0x7
    _OPEN_EXISTING = 3
    # A folder can be opened with the first; the second opens a link, and not what it leads to.
    _HOW_TO_OPEN = 0x02000000 | 0x00200000
    _NO_HANDLE = ctypes.c_void_p(-1).value
    # The two questions asked of an open file or folder, and the marks of a link in the answer.
    _STANDARD_INFO, _ATTRIBUTE_TAG_INFO = 1, 9
    _REPARSE_POINT, _NAMES_ANOTHER = 0x400, 0x20000000
    # Instead of what the folder above would give, and not beside it.
    _NOTHING_FROM_ABOVE = 0x80000000
    _TOKEN_QUERY = 0x0008
    _TOKEN_USER = 1
    # The group of the administrators and the system itself, which own what an installer makes.
    _ADMINISTRATORS = 'S-1-5-32-544'
    _SYSTEM_OWNERS = frozenset({_ADMINISTRATORS, 'S-1-5-18'})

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
    _advapi32.SetSecurityInfo.argtypes = (
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_uint32,
        *((ctypes.c_void_p,) * 4),
    )
    _advapi32.ConvertStringSidToSidW.argtypes = (ctypes.c_wchar_p, ctypes.c_void_p)
    _advapi32.CheckTokenMembership.argtypes = (ctypes.c_void_p,) * 3
    _kernel32.CreateFileW.restype = ctypes.c_void_p
    _kernel32.CreateFileW.argtypes = (
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    )
    _kernel32.GetFileInformationByHandleEx.argtypes = (
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_uint32,
    )
    _advapi32.GetSecurityInfo.argtypes = (
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_uint32,
        *((ctypes.c_void_p,) * 5),
    )

    class _StandardInfo(ctypes.Structure):
        """``FILE_STANDARD_INFO``."""

        _fields_ = (
            ('allocated', ctypes.c_int64),
            ('size', ctypes.c_int64),
            ('names', ctypes.c_uint32),
            ('is_going', ctypes.c_uint8),
            ('is_folder', ctypes.c_uint8),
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

    @contextmanager
    def _sid(text: str) -> Generator[ctypes.c_void_p]:
        sid = ctypes.c_void_p()
        _call(_advapi32.ConvertStringSidToSidW(text, ctypes.byref(sid)))
        try:
            yield sid
        finally:
            _kernel32.LocalFree(sid)

    def _my_id() -> str:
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

    def _open(path: Path, uses: int, shared: int) -> int:
        handle = _kernel32.CreateFileW(
            str(path), uses, shared, None, _OPEN_EXISTING, _HOW_TO_OPEN, None
        )
        if handle in (None, _NO_HANDLE):
            raise ctypes.WinError(ctypes.get_last_error())
        return handle

    def _ask(path: Path) -> _Part | None:
        """What *path* is, or ``None`` for nothing. Raises ``OSError`` when it cannot be asked."""
        try:
            handle = _open(path, _READ_RIGHTS | _READ_ATTRIBUTES, _SHARE_ALL)
        except FileNotFoundError, NotADirectoryError:
            return None
        try:
            return _look(handle)
        finally:
            _kernel32.CloseHandle(handle)

    def _look(handle: int) -> _Part:
        standard, tag = _StandardInfo(), (ctypes.c_uint32 * 2)()
        for question, answer in ((_STANDARD_INFO, standard), (_ATTRIBUTE_TAG_INFO, tag)):
            _call(
                _kernel32.GetFileInformationByHandleEx(
                    handle, question, ctypes.byref(answer), ctypes.sizeof(answer)
                )
            )
        attributes, kind_of_link = tag
        return _Part(
            owner=_owner(handle),
            # Of the marks a file may carry, those of a link alone name another file or folder.
            is_link=bool(attributes & _REPARSE_POINT and kind_of_link & _NAMES_ANOTHER),
            kind='folder' if standard.is_folder else 'file',
            names=standard.names,
        )

    def _owner(handle: int) -> str:
        owner, descriptor = ctypes.c_void_p(), ctypes.c_void_p()
        error = _advapi32.GetSecurityInfo(
            handle,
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
            return _sid_text(owner)
        finally:
            _kernel32.LocalFree(descriptor)

    @contextmanager
    def _held(path: Path, within: int | None = None) -> Generator[int]:
        """Open *path* itself, and keep it where it is: nobody moves, deletes or replaces it until
        the end of the ``with`` block, nor a folder above it, and nobody has it open to write.
        """
        handle = _open(path, _READ_DATA | _READ_RIGHTS | _SET_RIGHTS, _SHARE_READ)
        try:
            yield handle
        finally:
            _kernel32.CloseHandle(handle)

    def _inside(folder: int) -> int | None:
        """Nothing: a folder that is held keeps its path, by which its parts are found."""

    def _set_rights(handle: int, *others: tuple[str, str]) -> None:
        """Give this account everything on what *handle* opened, the others each pair of *others*,
        which is whom a right is for and what it is, and nobody anything else.
        """
        inside = _AND_INSIDE if _look(handle).kind == 'folder' else ''
        rights = f'D:P(A;{inside};{_ALL};;;{_my_id()})' + ''.join(
            f'(A;{whom};{what};;;{_EVERYBODY})' for whom, what in others or ((inside, _READ),)
        )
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
            error = _advapi32.SetSecurityInfo(
                handle, _FILE_OBJECT, _RIGHTS | _NOTHING_FROM_ABOVE, None, None, rules, None
            )
            if error:
                raise ctypes.WinError(error)
        finally:
            _kernel32.LocalFree(descriptor)

    def _let_all_read(handle: int) -> None:
        _set_rights(handle)

    def _let_all_use(handle: int) -> None:
        # To delete is a right on the files alone. On the folder it would let any account move it
        # away, and with it the slots of all the others.
        _set_rights(handle, ('', _WRITE), (_INSIDE_ALONE, _MODIFY))

    def _runs_as_administrator() -> bool:
        """Whether this process has the rights of the administrators, and not only the account."""
        member = ctypes.c_int()
        with _sid(_ADMINISTRATORS) as group:
            _call(_advapi32.CheckTokenMembership(None, group, ctypes.byref(member)))
        return bool(member)

    def _give_to_the_system(path: Path) -> None:
        """Have *path*, which is held, belong to the administrators when this has their rights.

        Windows may have given it to the account alone, and the gates of another one would then not
        tell it from a folder that anybody made.
        """
        if not _runs_as_administrator():
            return
        handle = _open(path, _SET_OWNER, _SHARE_ALL)
        try:
            with _sid(_ADMINISTRATORS) as group:
                error = _advapi32.SetSecurityInfo(
                    handle, _FILE_OBJECT, _OWNER, group, None, None, None
                )
            if error:
                raise ctypes.WinError(error)
        finally:
            _kernel32.CloseHandle(handle)

else:
    _SYSTEM_OWNERS = frozenset({'0'})

    def _my_id() -> str:
        """The account this process runs as, as its number."""
        return str(os.geteuid())

    def _ask(path: Path) -> _Part | None:
        """What *path* is, or ``None`` for nothing. Raises ``OSError`` when it cannot be asked."""
        try:
            return _said(os.lstat(path))
        except FileNotFoundError, NotADirectoryError:
            return None

    def _look(fd: int) -> _Part:
        return _said(os.fstat(fd))

    def _said(facts: os.stat_result) -> _Part:
        kinds = {stat.S_IFDIR: 'folder', stat.S_IFREG: 'file'}
        return _Part(
            owner=str(facts.st_uid),
            is_link=stat.S_ISLNK(facts.st_mode),
            kind=kinds.get(stat.S_IFMT(facts.st_mode), ''),
            names=facts.st_nlink,
        )

    @contextmanager
    def _held(path: Path, within: int | None = None) -> Generator[int]:
        """Open *path* itself. What is done to the descriptor is done to what was opened, whatever
        has the name by then. *within* is the descriptor of its folder, which may have moved.
        """
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        try:
            fd = os.open(_named(path, within), flags, dir_fd=within)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                _refuse(path, 'is a link or a junction')
            raise
        try:
            yield fd
        finally:
            os.close(fd)

    def _inside(folder: int) -> int | None:
        """What the parts of the open *folder* are found by, whatever has its path by then."""
        return folder

    def _give_to_the_system(path: Path) -> None:
        """Nothing: what an administrator makes here belongs to root."""

    def _let_all_read(fd: int) -> None:
        os.fchmod(fd, 0o755 if stat.S_ISDIR(os.fstat(fd).st_mode) else 0o644)

    def _let_all_use(fd: int) -> None:
        # Sticky: an account deletes and renames its own files in it, and no other's.
        os.fchmod(fd, 0o1777)
