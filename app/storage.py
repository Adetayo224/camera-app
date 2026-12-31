"""Settings and saved files. Everything lives on this computer only."""
import json
import os
import shutil
import tempfile
import time

from gi.repository import Gio, GLib

PHOTO_EXT = (".jpg", ".jpeg", ".png")
VIDEO_EXT = (".mp4", ".webm", ".mkv", ".mov")
MIN_FREE = 300 * 1024 * 1024     # stop recording before the disk is full

DEFAULTS = {
    "camera": "",
    "resolutions": {},            # camera key -> "1280x720"
    "photo_dir": "",              # empty = Pictures/Camera
    "video_dir": "",              # empty = Videos/Camera
    "photo_format": "jpg",
    "video_quality": "high",
    "microphone": "",             # empty = system default
    "record_sound": True,
    "shutter_sound": True,
    "mirror": True,
    "save_mirrored": False,
    "grid": False,
    "timer": 0,
    "aspect": "full",
    "lapse_interval": 2.0,
    "controls": {},               # camera key -> {control id: value}
}


def _special(which, fallback):
    return GLib.get_user_special_dir(which) or os.path.join(GLib.get_home_dir(), fallback)


def default_photo_dir():
    return os.path.join(_special(GLib.UserDirectory.DIRECTORY_PICTURES, "Pictures"), "Camera")


def default_video_dir():
    return os.path.join(_special(GLib.UserDirectory.DIRECTORY_VIDEOS, "Videos"), "Camera")


class Settings:
    def __init__(self, path=None):
        self.path = path or os.path.join(GLib.get_user_config_dir(), "camera-app", "settings.json")
        self.data = json.loads(json.dumps(DEFAULTS))
        try:
            with open(self.path, encoding="utf-8") as f:
                loaded = json.load(f)
        except (OSError, ValueError):
            loaded = {}
        if isinstance(loaded, dict):
            for key, default in DEFAULTS.items():
                value = loaded.get(key)
                if isinstance(default, float) and type(value) is int:
                    value = float(value)
                if type(value) is type(default):      # ignore damaged entries
                    self.data[key] = value

    def __getitem__(self, key):
        return self.data[key]

    def __setitem__(self, key, value):
        if self.data.get(key) != value:
            self.data[key] = value
            self.save()

    def save(self):
        folder = os.path.dirname(self.path)
        try:
            os.makedirs(folder, mode=0o700, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=folder, prefix=".settings")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.data, f, indent=2)
            os.replace(tmp, self.path)
        except OSError as e:
            print(f"camera-app: could not save settings: {e}")

    @property
    def photo_dir(self):
        return self.data["photo_dir"] or default_photo_dir()

    @property
    def video_dir(self):
        return self.data["video_dir"] or default_video_dir()


def reserve(folder, prefix, ext, when=None):
    """Create an empty file with a fresh name, so nothing is ever overwritten."""
    os.makedirs(folder, mode=0o700, exist_ok=True)
    stem = f"{prefix}_{time.strftime('%Y%m%d_%H%M%S', time.localtime(when))}"
    for n in range(1, 10000):
        path = os.path.join(folder, f"{stem}{'' if n == 1 else f'_{n}'}{ext}")
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600))
            return path
        except FileExistsError:
            continue
    raise OSError("too many files with the same name")


def free_space(folder):
    while folder and not os.path.isdir(folder):
        folder = os.path.dirname(folder)
    try:
        return shutil.disk_usage(folder or "/").free
    except OSError:
        return 0


def is_remote(path):
    """True for network shares, which would send files off this computer."""
    try:
        info = Gio.File.new_for_path(path).query_filesystem_info(Gio.FILE_ATTRIBUTE_FILESYSTEM_REMOTE, None)
        return info.get_attribute_boolean(Gio.FILE_ATTRIBUTE_FILESYSTEM_REMOTE) or "/gvfs/" in path
    except GLib.Error:
        return "/gvfs/" in path


def is_video(path):
    return path.lower().endswith(VIDEO_EXT)


def captures(settings):
    """All photos and videos in the save folders, newest first."""
    found = {}
    for folder, exts in ((settings.photo_dir, PHOTO_EXT), (settings.video_dir, VIDEO_EXT)):
        try:
            with os.scandir(folder) as entries:
                for e in entries:
                    if e.name.lower().endswith(exts) and not e.name.startswith(".") and e.is_file():
                        st = e.stat()
                        if st.st_size:
                            found[e.path] = st.st_mtime
        except OSError:
            continue
    return sorted(found, key=lambda p: (found[p], p), reverse=True)


def trash(path):
    Gio.File.new_for_path(path).trash(None)
