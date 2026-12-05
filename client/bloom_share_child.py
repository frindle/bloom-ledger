"""Two things bloom_models_share.py runs in a process of their own, so a hung network share can be abandoned (stdlib only, Python 3.9).

  bloom_share_child.py probe MOUNT_POINT WEIGHTS_SUBDIR MARKER_FILE MARKER_ID
      Prints one JSON line {"marker": "ok"|"mismatch"|"missing"|"error", "listable": bool, "count": int}. Reads the marker file
      at the share root (a regular file, at most 256 bytes) and lists the weights folder. A dead SMB mount can hang stat() and
      listdir() forever; the parent gives this process a hard timeout and kills it, so nothing of the parent ever blocks.
  bloom_share_child.py netfs-mount URL MOUNT_POINT [USER]
      Mounts smb://... at MOUNT_POINT read-only with NetFS (NetFSMountURLSync through ctypes), with the no-UI option, no user
      name or password of ours: NetFS looks the password up in the login Keychain (the one Finder's "Remember this password"
      saved). Prints one JSON line {"rc": int}. Never prompts, never shows a window, never reads or prints a password.

Neither command writes anything except the mount point folder itself (netfs-mount creates it when it is missing)."""
import json
import os
import stat
import sys

MARKER_MAX = 256
MNT_RDONLY = 0x00000001
UTF8 = 0x08000100
CF_NUMBER_SINT32 = 3
URL_POSIX_PATH_STYLE = 0


def probe(mount_point, subdir, marker_file, marker_id):
    out = {"marker": "error", "listable": False, "count": 0}
    path = os.path.join(mount_point, marker_file)
    fd = None
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            out["marker"] = "mismatch"
        else:
            got = os.read(fd, MARKER_MAX + 1)
            ok = len(got) <= MARKER_MAX and got.decode("utf-8", "replace").strip() == marker_id
            out["marker"] = "ok" if ok else "mismatch"
    except FileNotFoundError:
        out["marker"] = "missing"
    except OSError:
        out["marker"] = "error"
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
    try:
        names = os.listdir(os.path.join(mount_point, subdir))
        out["listable"], out["count"] = True, len(names)
    except OSError:
        pass
    return out


def netfs_mount(url, mount_point, user=None):
    """NetFSMountURLSync(url, mountpath, user, passwd=NULL, open_options, mount_options, &mountpoints). Open options: UIOption =
    NoUI (never a dialog; with no saved password the call fails instead of asking). Mount options: MountFlags = MNT_RDONLY, and
    MountAtMountDir = true (mount at MOUNT_POINT itself, not in a new folder under it)."""
    import ctypes
    from ctypes import c_char_p, c_long, c_uint32, c_ubyte, c_void_p, byref
    try:
        os.makedirs(mount_point, mode=0o755, exist_ok=True)
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        nf = ctypes.CDLL("/System/Library/Frameworks/NetFS.framework/NetFS")
        cf.CFStringCreateWithCString.restype = c_void_p
        cf.CFStringCreateWithCString.argtypes = [c_void_p, c_char_p, c_uint32]
        cf.CFURLCreateWithString.restype = c_void_p
        cf.CFURLCreateWithString.argtypes = [c_void_p, c_void_p, c_void_p]
        cf.CFURLCreateWithFileSystemPath.restype = c_void_p
        cf.CFURLCreateWithFileSystemPath.argtypes = [c_void_p, c_void_p, c_long, c_ubyte]
        cf.CFDictionaryCreateMutable.restype = c_void_p
        cf.CFDictionaryCreateMutable.argtypes = [c_void_p, c_long, c_void_p, c_void_p]
        cf.CFDictionarySetValue.argtypes = [c_void_p, c_void_p, c_void_p]
        cf.CFNumberCreate.restype = c_void_p
        cf.CFNumberCreate.argtypes = [c_void_p, c_long, c_void_p]
        nf.NetFSMountURLSync.restype = ctypes.c_int32
        nf.NetFSMountURLSync.argtypes = [c_void_p, c_void_p, c_void_p, c_void_p, c_void_p, c_void_p, c_void_p]

        def s(text):
            return cf.CFStringCreateWithCString(None, text.encode("utf-8"), UTF8)

        key_cb = ctypes.addressof(ctypes.c_char.in_dll(cf, "kCFTypeDictionaryKeyCallBacks"))
        val_cb = ctypes.addressof(ctypes.c_char.in_dll(cf, "kCFTypeDictionaryValueCallBacks"))
        true = c_void_p.in_dll(cf, "kCFBooleanTrue").value
        open_opts = cf.CFDictionaryCreateMutable(None, 0, key_cb, val_cb)
        mount_opts = cf.CFDictionaryCreateMutable(None, 0, key_cb, val_cb)
        cf.CFDictionarySetValue(open_opts, s("UIOption"), s("NoUI"))                      # kNAUIOptionKey / kNAUIOptionNoUI
        flags = ctypes.c_int32(MNT_RDONLY)
        cf.CFDictionarySetValue(mount_opts, s("MountFlags"), cf.CFNumberCreate(None, CF_NUMBER_SINT32, byref(flags)))
        cf.CFDictionarySetValue(mount_opts, s("MountAtMountDir"), true)
        cf_url = cf.CFURLCreateWithString(None, s(url), None)
        cf_dir = cf.CFURLCreateWithFileSystemPath(None, s(mount_point), URL_POSIX_PATH_STYLE, 1)
        if not cf_url or not cf_dir:
            return {"rc": -1}
        mounted = c_void_p()
        rc = nf.NetFSMountURLSync(cf_url, cf_dir, s(user) if user else None, None, open_opts, mount_opts, byref(mounted))
        return {"rc": int(rc)}
    except (OSError, AttributeError, ValueError):
        return {"rc": -1}


def main(argv):
    if len(argv) == 6 and argv[1] == "probe":
        print(json.dumps(probe(argv[2], argv[3], argv[4], argv[5])))
        return 0
    if len(argv) in (4, 5) and argv[1] == "netfs-mount":
        print(json.dumps(netfs_mount(argv[2], argv[3], argv[4] if len(argv) == 5 else None)))
        return 0
    print("usage: bloom_share_child.py probe|netfs-mount ...", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
