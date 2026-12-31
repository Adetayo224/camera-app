"""Network lock: makes it impossible for this app to open an internet connection.

Before anything else is loaded, a seccomp filter is installed in the Linux
kernel for this process. From then on the kernel refuses to create any socket
that is not local to this computer. The filter cannot be removed again, and every
thread and child process inherits it. Local sockets (display, sound server,
D-Bus) keep working because they never leave the machine.
"""
import ctypes
import errno
import platform
import struct

AF_UNIX, AF_NETLINK = 1, 16
_PR_SET_NO_NEW_PRIVS = 38
_SECCOMP_SET_MODE_FILTER = 1
_SECCOMP_FILTER_FLAG_TSYNC = 1

# machine: (audit arch, socket(), io_uring_setup(), seccomp())
_ARCH = {
    "x86_64": (0xC000003E, 41, 425, 317),
    "aarch64": (0xC00000B7, 198, 425, 277),
}

_LD, _JEQ, _JGE, _RET = 0x20, 0x15, 0x35, 0x06
_ALLOW = 0x7FFF0000
_DENY = 0x00050000 | errno.EACCES

_active = False


class _Prog(ctypes.Structure):
    _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.c_void_p)]


def _program(arch, nr_socket, nr_uring):
    # Jump offsets are relative to the next instruction; 11 = deny, 12 = allow.
    ins = [
        (_LD, 0, 0, 4),                    # 0  load architecture
        (_JEQ, 0, 9, arch),                # 1  foreign ABI -> deny
        (_LD, 0, 0, 0),                    # 2  load syscall number
        (_JGE, 7, 0, 0x40000000),          # 3  x32 ABI -> deny
        (_JEQ, 6, 0, nr_uring),            # 4  io_uring can open sockets -> deny
        (_JEQ, 0, 6, nr_socket),           # 5  anything but socket() -> allow
        (_LD, 0, 0, 16),                   # 6  load socket family
        (_JEQ, 4, 0, AF_UNIX),             # 7  local sockets -> allow
        (_JEQ, 3, 0, AF_NETLINK),          # 8  kernel messages -> allow
        (_RET, 0, 0, _DENY),               # 9  internet, bluetooth, raw... -> deny
        (_RET, 0, 0, _DENY),               # 10
        (_RET, 0, 0, _DENY),               # 11
        (_RET, 0, 0, _ALLOW),              # 12
    ]
    return b"".join(struct.pack("=HBBI", *i) for i in ins), len(ins)


def lock_network():
    """Install the filter. Returns True when the kernel accepted it."""
    global _active
    if _active:
        return True
    info = _ARCH.get(platform.machine())
    if info is None:
        return False
    arch, nr_socket, nr_uring, nr_seccomp = info
    code, count = _program(arch, nr_socket, nr_uring)
    buf = ctypes.create_string_buffer(code, len(code))
    prog = _Prog(count, ctypes.cast(buf, ctypes.c_void_p))
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        return False
    libc.syscall.restype = ctypes.c_long
    _active = libc.syscall(ctypes.c_long(nr_seccomp), ctypes.c_ulong(_SECCOMP_SET_MODE_FILTER),
                           ctypes.c_ulong(_SECCOMP_FILTER_FLAG_TSYNC), ctypes.byref(prog)) == 0
    return _active


def is_locked():
    return _active
