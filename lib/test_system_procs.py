"""Client process filtering: macOS system processes never count as other work; a busy one is recorded as sys=<cpu%>:name."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bloom_power_lib as L  # noqa: E402

FP = "/System/Library/PrivateFrameworks/FileProvider.framework/Support/fileproviderd"


def names(rows):
    return L.detect_other_work(rows, [])


def test_system_paths_never_other_work():
    for path in (FP, "/usr/libexec/corespotlightd", "/usr/sbin/cfprefsd", "/sbin/launchd", "/usr/bin/backupd-helper",
                 "/Library/Apple/System/Library/CoreServices/Foo"):
        assert names([(1, 170.0, path, 501)]) == [f"sys=170:{path.rsplit('/', 1)[-1]}"], path


def test_system_account_owner_is_system():
    assert names([(1, 200.0, "/opt/thing/daemon --x", 0)]) == ["sys=200:daemon"]
    assert names([(1, 200.0, "/opt/thing/daemon", 89)]) == ["sys=200:daemon"]


def test_owner_processes_still_count():
    assert names([(1, 200.0, "/Applications/Blender.app/Contents/MacOS/Blender", 501)]) == ["cpu>150%:Blender"]
    assert names([(1, 200.0, "/usr/bin/python3 train.py", 501)]) == ["cpu>150%:python3"]   # the owner's own script


def test_below_thresholds_quiet():
    assert names([(1, 30.0, FP, 501), (2, 120.0, "/opt/x/app", 501)]) == []
    assert names([(1, 60.0, FP, 501)]) == ["sys=60:fileproviderd"]   # recorded (for the runaway rule), not other work


def test_three_field_rows_still_work():
    assert names([(1, 200.0, "/opt/x/app")]) == ["cpu>150%:app"]


def test_local_work_patterns_unchanged():
    assert names([(1, 5.0, "/opt/homebrew/bin/ollama runner --x", 501)]) == ["ollama runner"]
