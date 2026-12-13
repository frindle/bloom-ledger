"""Fan speeds for the "Now" snapshot (stdlib only, Python 3.9, no root, no subprocess, nothing installed).

Reads the Mac's fan sensors from the Apple SMC through IOKit with ctypes: open the "AppleSMC" service, then ask for keys with
IOConnectCallStructMethod (selector 2). Keys: FNum (how many fans) and, per fan n, F{n}Ac (actual rpm), F{n}Tg (target),
F{n}Mn (minimum), F{n}Mx (maximum), F{n}Md (mode). Each key's type comes from the key-info command and the bytes are decoded by
that type: 'flt ' (little-endian float32, Apple Silicon), 'fpe2' (big-endian unsigned 14.2 fixed point, Intel), ui8 / ui16 / ui32.

READ ONLY. The only SMC commands this module ever sends are read-key (5) and key-info (9). It never sends the write command (6)
or any other command or selector, so it cannot change a fan or any other SMC value; _call refuses every other command value
before anything reaches IOKit, and a test fails if one is ever sent.

sample() returns a list of {"fan", "rpm", "target", "min", "max", "mode"} (a value that could not be read is None; a fan whose
rpm cannot be read is left out), [] on a Mac without fans, and None on any error, off macOS, or when it takes longer than the
time bound. It never raises, and the connection is closed on every path."""
import ctypes
import math
import struct
import sys
import threading

SELECTOR = 2               # IOConnectCallStructMethod selector of the SMC user client (kSMCHandleYPCEvent)
CMD_READ_KEY = 5           # read the bytes of a key
CMD_KEY_INFO = 9           # size and type of a key
ALLOWED_CMDS = (CMD_READ_KEY, CMD_KEY_INFO)
TIMEOUT_S = 3.0            # hard bound for a whole sample
MAX_FANS = 10              # key names are 4 characters: F0Ac .. F9Ac
MAX_RPM = 20000.0
STRUCT_SIZE = 80


class _Vers(ctypes.Structure):
    _fields_ = [("major", ctypes.c_uint8), ("minor", ctypes.c_uint8), ("build", ctypes.c_uint8),
                ("reserved", ctypes.c_uint8), ("release", ctypes.c_uint16)]


class _PLimit(ctypes.Structure):
    _fields_ = [("version", ctypes.c_uint16), ("length", ctypes.c_uint16), ("cpu", ctypes.c_uint32),
                ("gpu", ctypes.c_uint32), ("mem", ctypes.c_uint32)]


class _KeyInfo(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("type", ctypes.c_uint32), ("attrs", ctypes.c_uint8)]


class KeyData(ctypes.Structure):
    """SMCKeyData_t: 80 bytes on a 64-bit Mac."""
    _fields_ = [("key", ctypes.c_uint32), ("vers", _Vers), ("plimit", _PLimit), ("info", _KeyInfo),
                ("result", ctypes.c_uint8), ("status", ctypes.c_uint8), ("data8", ctypes.c_uint8),
                ("data32", ctypes.c_uint32), ("bytes", ctypes.c_uint8 * 32)]


class SMCError(Exception):
    pass


def _fourcc(s):
    return struct.unpack(">I", s.encode("ascii"))[0]


def _call(backend, cmd, key, size=0):
    """Send one read-only command to the SMC and return the reply KeyData. Any command but read-key / key-info is refused."""
    if cmd not in ALLOWED_CMDS:
        raise SMCError("command %r is not read-only" % (cmd,))
    req = KeyData()
    req.key = _fourcc(key)
    req.data8 = cmd
    req.info.size = size
    raw = backend.call(SELECTOR, bytes(bytearray(req)))
    if not isinstance(raw, (bytes, bytearray)) or len(raw) < ctypes.sizeof(KeyData):
        raise SMCError("short reply")
    out = KeyData.from_buffer_copy(bytes(raw[:ctypes.sizeof(KeyData)]))
    if out.result != 0:
        raise SMCError("key %s: result %d" % (key, out.result))
    return out


def decode(typ, raw):
    """The number in `raw` (bytes) for an SMC type code, or None when the type is not known, the byte count is not the one that
    type has (truncated or odd), or the value is not finite."""
    n = len(raw)
    if typ == "flt " and n == 4:
        v = struct.unpack("<f", bytes(raw))[0]
    elif typ == "fpe2" and n == 2:
        v = struct.unpack(">H", bytes(raw))[0] / 4.0
    elif typ in ("ui8 ", "ui8") and n == 1:
        v = raw[0]
    elif typ == "ui16" and n == 2:
        v = struct.unpack(">H", bytes(raw))[0]
    elif typ == "ui32" and n == 4:
        v = struct.unpack(">I", bytes(raw))[0]
    else:
        return None
    v = float(v)
    return v if math.isfinite(v) else None


def read_key(backend, key):
    """The decoded number of one key, or None when it cannot be read or decoded."""
    try:
        info = _call(backend, CMD_KEY_INFO, key).info
        size = info.size
        if not 1 <= size <= 32:
            return None
        typ = struct.pack(">I", info.type).decode("ascii", "replace")
        got = _call(backend, CMD_READ_KEY, key, size)
        return decode(typ, bytes(bytearray(got.bytes))[:size])
    except Exception:  # noqa: BLE001 - one unreadable key must not stop the others
        return None


def _in_range(v, lo=0.0, hi=MAX_RPM):
    return v if v is not None and lo <= v <= hi else None


def read_fans(backend):
    """[fan dicts] from an open backend; [] when FNum is 0; None when FNum cannot be read."""
    num = read_key(backend, "FNum")
    if num is None or not 0 <= num <= 255:
        return None
    out = []
    for n in range(min(int(num), MAX_FANS)):
        rpm = _in_range(read_key(backend, "F%dAc" % n))
        if rpm is None:
            continue
        mode = read_key(backend, "F%dMd" % n)
        out.append({"fan": n, "rpm": rpm, "target": _in_range(read_key(backend, "F%dTg" % n)),
                    "min": _in_range(read_key(backend, "F%dMn" % n)), "max": _in_range(read_key(backend, "F%dMx" % n)),
                    "mode": int(mode) if mode is not None and 0 <= mode <= 255 else None})
    return out


class IOKitBackend:
    """The real SMC connection. Only used on a Mac."""

    def __init__(self):
        self.conn = None
        self.iokit = ctypes.CDLL("/System/Library/Frameworks/IOKit.framework/IOKit")
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        k = self.iokit
        k.IOServiceMatching.restype = ctypes.c_void_p
        k.IOServiceMatching.argtypes = [ctypes.c_char_p]
        k.IOServiceGetMatchingService.restype = ctypes.c_uint32
        k.IOServiceGetMatchingService.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
        k.IOServiceOpen.restype = ctypes.c_int32
        k.IOServiceOpen.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32)]
        k.IOServiceClose.restype = ctypes.c_int32
        k.IOServiceClose.argtypes = [ctypes.c_uint32]
        k.IOObjectRelease.restype = ctypes.c_int32
        k.IOObjectRelease.argtypes = [ctypes.c_uint32]
        k.IOConnectCallStructMethod.restype = ctypes.c_int32
        k.IOConnectCallStructMethod.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_size_t,
                                                ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t)]
        self.task = ctypes.c_uint32.in_dll(libc, "mach_task_self_").value

    def open(self):
        service = self.iokit.IOServiceGetMatchingService(0, self.iokit.IOServiceMatching(b"AppleSMC"))
        if not service:
            raise SMCError("no AppleSMC service")
        try:
            conn = ctypes.c_uint32(0)
            if self.iokit.IOServiceOpen(service, self.task, 0, ctypes.byref(conn)) != 0 or not conn.value:
                raise SMCError("cannot open AppleSMC")
            self.conn = conn.value
        finally:
            self.iokit.IOObjectRelease(service)

    def call(self, selector, data):
        if selector != SELECTOR or self.conn is None:
            raise SMCError("selector not allowed")
        inbuf = ctypes.create_string_buffer(data, len(data))
        outbuf = ctypes.create_string_buffer(STRUCT_SIZE)
        outsize = ctypes.c_size_t(STRUCT_SIZE)
        if self.iokit.IOConnectCallStructMethod(self.conn, selector, inbuf, len(data), outbuf, ctypes.byref(outsize)) != 0:
            raise SMCError("IOConnectCallStructMethod failed")
        return outbuf.raw[:outsize.value]

    def close(self):
        conn, self.conn = self.conn, None
        if conn:
            self.iokit.IOServiceClose(conn)


def _work(make, box):
    backend = None
    try:
        backend = make()
        backend.open()
        box.append(read_fans(backend))
    except Exception:  # noqa: BLE001
        box.append(None)
    finally:
        try:
            if backend is not None:
                backend.close()
        except Exception:  # noqa: BLE001
            pass


def sample(backend=None, timeout=TIMEOUT_S):
    """Every fan's speeds (see the module docstring), [] without fans, None on error, off macOS, or after `timeout` seconds.
    `backend` is a factory returning an object with open(), call(selector, bytes) -> bytes and close(); tests give a fake."""
    try:
        if backend is None:
            if sys.platform != "darwin":
                return None
            backend = IOKitBackend
        box = []
        t = threading.Thread(target=_work, args=(backend, box), daemon=True)   # a stuck IOKit call cannot be interrupted: bound it from outside
        t.start()
        t.join(timeout)
        if t.is_alive() or not box:
            return None
        return box[0]
    except Exception:  # noqa: BLE001 - the fan reading must never stop the status post
        return None
