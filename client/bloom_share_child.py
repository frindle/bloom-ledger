"""The one thing bloom_models_share.py runs in a process of their own, so a hung network share can be abandoned (stdlib only, Python 3.9).

  bloom_share_child.py probe MOUNT_POINT WEIGHTS_SUBDIR MARKER_FILE MARKER_ID
      Prints one JSON line {"marker": "ok"|"mismatch"|"missing"|"error", "listable": bool, "count": int}. Reads the marker file
      at the share root (a regular file, at most 256 bytes) and lists the weights folder. A dead SMB mount can hang stat() and
      listdir() forever; the parent gives this process a hard timeout and kills it, so nothing of the parent ever blocks.

  bloom_share_child.py realpath PATH
      Prints os.path.realpath(PATH) (symlinks resolved; PATH may be under the share, so this too runs under a hard timeout).

It writes nothing and never sees a password (mounting is done by bloom_models_share.py with mount_smbfs)."""
import json
import os
import stat
import sys

MARKER_MAX = 256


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


def main(argv):
    if len(argv) == 6 and argv[1] == "probe":
        print(json.dumps(probe(argv[2], argv[3], argv[4], argv[5])))
        return 0
    if len(argv) == 3 and argv[1] == "realpath":
        print(os.path.realpath(argv[2]))
        return 0
    print("usage: bloom_share_child.py probe MOUNT_POINT WEIGHTS_SUBDIR MARKER_FILE MARKER_ID | realpath PATH", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
