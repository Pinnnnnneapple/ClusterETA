"""Windows receipt and process identity checks for local background tasks."""

import ntpath
import re
from contextlib import ExitStack
from pathlib import PureWindowsPath

import psutil
import pywintypes
import win32api
import win32con
import win32event
import win32file
import win32security


FILE_READ_ATTRIBUTES = 0x0080
FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def _process_sid(process):
    token = win32security.OpenProcessToken(process, win32con.TOKEN_QUERY)
    try:
        sid, _ = win32security.GetTokenInformation(token, win32security.TokenUser)
        return win32security.ConvertSidToStringSid(sid)
    finally:
        token.Close()


def _file_sid(handle):
    info = win32security.GetSecurityInfo(
        handle, win32security.SE_FILE_OBJECT, win32security.OWNER_SECURITY_INFORMATION
    )
    return win32security.ConvertSidToStringSid(info.GetSecurityDescriptorOwner())


def _receipt_handle(path, handles, *, directory):
    # Hold each ancestor without sharing writes or deletion through the read.
    # OPEN_REPARSE_POINT applies to the final component of each of these opens.
    native = "\\\\?\\" + str(path)
    flags = FILE_FLAG_OPEN_REPARSE_POINT | win32con.FILE_FLAG_BACKUP_SEMANTICS
    access = FILE_READ_ATTRIBUTES if directory else win32con.GENERIC_READ | win32con.READ_CONTROL
    try:
        handle = win32file.CreateFile(
            native, access, win32con.FILE_SHARE_READ, None, win32con.OPEN_EXISTING, flags, None
        )
    except pywintypes.error as exc:
        if exc.winerror in (2, 3):  # ERROR_FILE_NOT_FOUND, ERROR_PATH_NOT_FOUND
            raise FileNotFoundError("receipt not found") from None
        raise
    handles.callback(handle.Close)
    info = win32file.GetFileInformationByHandle(handle)
    attributes = info[0]
    if (win32file.GetFileType(handle) != win32file.FILE_TYPE_DISK
            or attributes & FILE_ATTRIBUTE_REPARSE_POINT
            or bool(attributes & win32con.FILE_ATTRIBUTE_DIRECTORY) != directory
            or ntpath.normcase(win32file.GetFinalPathNameByHandle(handle, 0)) != ntpath.normcase(native)):
        raise ValueError("receipt path is not an ordinary local file")
    return handle, info


def _file_version(info):
    # Last-access time can change on read. Compare other file metadata.
    return info[:2] + info[3:]


def owned_bytes(path, limit, identities=None):
    if (not path.is_absolute() or not re.fullmatch(r"[A-Za-z]:", path.drive) or len(path.parts) < 2
            or any(part.endswith((" ", ".")) or ":" in part or PureWindowsPath(part).is_reserved()
                   for part in path.parts[1:])):
        raise ValueError("unsupported receipt path")
    try:
        # DRIVE_FIXED. Network shares, devices and removable drives are ineligible.
        if win32file.GetDriveType(path.anchor) != 3:
            raise ValueError("unsupported receipt volume")
        owner = _process_sid(win32api.GetCurrentProcess())
        with ExitStack() as handles:
            for parent in reversed(path.parents):
                _receipt_handle(parent, handles, directory=True)
            handle, info = _receipt_handle(path, handles, directory=False)
            size = (info[5] << 32) | info[6]
            if size > limit or _file_sid(handle) != owner:
                raise ValueError("invalid receipt")
            error, data = win32file.ReadFile(handle, size) if size else (0, b"")
            after = win32file.GetFileInformationByHandle(handle)
            if error or len(data) != size or _file_version(after) != _file_version(info) or _file_sid(handle) != owner:
                raise ValueError("receipt changed during read")
            if identities is not None and (info[8] or info[9]):
                identities.append((info[4], info[8], info[9]))
            return data, info[3].timestamp()
    except pywintypes.error:
        raise OSError("Windows receipt could not be verified") from None


def _script_matches(entry, script):
    # Absolute specifications must match the whole path. Relative specifications
    # can identify a trailing component sequence in the worker's path.
    entry = ntpath.normcase(entry)
    script = ntpath.normcase(script)
    return entry == script or (not ntpath.splitdrive(script)[0] and not script.startswith("\\")
                               and entry.endswith("\\" + script))


def worker_arguments(executable, argv, script, args):
    if not argv:
        return False
    launcher = ntpath.basename(executable).lower()
    tail = argv[1:]
    entry = executable
    if re.fullmatch(r"(?:pythonw?|pypy)(?:\d+(?:\.\d+)*)?\.exe", launcher):
        while tail and tail[0] in ("-B", "-u", "-E", "-I", "-s", "-S"):
            tail = tail[1:]
        if tail and tail[0] == "--":
            tail = tail[1:]
        if not tail or tail[0].startswith("-"):
            return False
        entry, *tail = tail
    elif launcher in ("powershell.exe", "pwsh.exe"):
        while tail and tail[0].lower() in ("-noprofile", "-noninteractive", "-nologo"):
            tail = tail[1:]
        if len(tail) < 2 or tail[0].lower() != "-file":
            return False
        entry, *tail = tail[1:]
    elif launcher in ("node.exe", "ruby.exe", "perl.exe", "rscript.exe"):
        if tail and tail[0] == "--":
            tail = tail[1:]
        if not tail or tail[0].startswith("-"):
            return False
        entry, *tail = tail
    return _script_matches(entry, script) and (
        not args or any(tail[index:index + len(args)] == args for index in range(len(tail)))
    )


def _require_active(handle):
    state = win32event.WaitForSingleObject(handle, 0)
    if state == win32event.WAIT_OBJECT_0:
        raise ProcessLookupError("process exited")
    if state != win32event.WAIT_TIMEOUT:
        raise OSError("process wait state unavailable")


def worker(pid):
    try:
        handle = win32api.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION | win32con.SYNCHRONIZE, False, pid
        )
    except pywintypes.error as exc:
        if exc.winerror == 87:  # ERROR_INVALID_PARAMETER for a missing PID
            raise ProcessLookupError("process missing") from None
        raise
    try:
        _require_active(handle)
        if _process_sid(handle) != _process_sid(win32api.GetCurrentProcess()):
            raise PermissionError("process owner differs")
        process = psutil.Process(pid)
        birth, executable, argv = process.create_time(), process.exe(), process.cmdline()
        if not executable or not argv:
            raise ValueError("process arguments unavailable")
        if process.status() == psutil.STATUS_STOPPED:
            raise ProcessLookupError("process is suspended")
        # The native process must still be alive after all PID-based queries.
        _require_active(handle)
        return birth, executable, argv
    finally:
        handle.Close()


def background_live(pid, started_by, spec):
    try:
        birth, executable, argv = worker(pid)
    except (ProcessLookupError, psutil.NoSuchProcess):
        return False
    except (OSError, ValueError, pywintypes.error, psutil.Error):
        return None
    return 0 < birth <= started_by and worker_arguments(executable, argv, spec["script"], spec["args"])
