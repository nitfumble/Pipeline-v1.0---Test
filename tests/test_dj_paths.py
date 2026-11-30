"""dj_paths: Windows <-> WSL path conversion, and the Windows Music folder default.
Run:  python tests/test_dj_paths.py   (or pytest)   -- inside WSL for the last test
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dj_paths import to_win, to_key, to_posix, is_wsl, windows_music_dir   # noqa: E402


def test_bare_drive_root_is_a_windows_path_not_mnt():
    # Regression: '/mnt/d' used to come back as '\mnt\d', which the folder
    # picker then offered as "the folder" to select.
    assert to_win("/mnt/d") == "D:\\"
    assert to_win("/mnt/d/") == "D:\\"
    assert to_key("/mnt/d") == "d:/"


def test_normal_paths_still_convert():
    assert to_win("/mnt/e/Music/x.mp3") == "E:\\Music\\x.mp3"
    assert to_win("e:/Music") == "E:\\Music"
    assert to_posix("E:\\Music") == "/mnt/e/Music"
    assert to_key("/mnt/e/Music Library/x.mp3") == "e:/music library/x.mp3"


def test_mnt_folders_that_are_not_drives_are_left_alone():
    assert to_key("/mnt/wslg/x") == "/mnt/wslg/x"
    assert to_win("/mnt/wsl/x") == "\\mnt\\wsl\\x"


def test_conversions_are_idempotent():
    for p in ("/mnt/e/Music/a.mp3", "E:\\Music\\a.mp3", "e:/music/a.mp3", "/mnt/d"):
        k = to_key(p)
        assert to_key(to_posix(k)) == k == to_key(to_win(k))


def test_music_folder_default_is_the_windows_one_not_the_wsl_home():
    d = windows_music_dir()
    if not is_wsl():
        assert d.endswith("Music")          # plain Linux: ~/Music
        return
    # Windows user (e.g. C:\Users\bart_\Music), never /home/<wsl user>/...
    assert d[1:3] == ":\\" and d.lower().endswith("\\music"), d
    assert not d.startswith("/"), d


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"  ok    {name}")
            except AssertionError as e:
                failed += 1
                print(f"  FAIL  {name}  {e}")
    print("\nFAILED" if failed else "\nall passed")
    sys.exit(1 if failed else 0)
