"""Finds cameras and talks to their drivers directly through V4L2 ioctls."""
import errno
import fcntl
import glob
import os
import re
import struct
from dataclasses import dataclass, field


def _ioc(direction, nr, size):
    return (direction << 30) | (size << 16) | (ord("V") << 8) | nr


_QUERYCAP = _ioc(2, 0, 104)
_ENUM_FMT = _ioc(3, 2, 64)
_G_CTRL = _ioc(3, 27, 8)
_S_CTRL = _ioc(3, 28, 8)
_QUERYCTRL = _ioc(3, 36, 68)
_QUERYMENU = _ioc(3, 37, 44)
_ENUM_SIZES = _ioc(3, 74, 44)
_ENUM_INTERVALS = _ioc(3, 75, 52)

_CAP_CAPTURE = 0x1
_CAP_DEVICE_CAPS = 0x80000000
_BUF_CAPTURE = 1
_NEXT_CTRL = 0x80000000
_FLAG_DISABLED, _FLAG_READ_ONLY, _FLAG_INACTIVE = 0x1, 0x4, 0x10

# fourcc -> GStreamer raw format name (MJPG/JPEG are handled separately)
RAW_FORMATS = {"YUYV": "YUY2", "UYVY": "UYVY", "NV12": "NV12", "YU12": "I420",
               "YV12": "YV12", "RGB3": "RGB", "BGR3": "BGR", "GREY": "GRAY8"}
GREY_ONLY = {"GREY", "Y8  ", "Y10 ", "Y12 ", "Y16 ", "Y8I ", "Y12I"}
COMMON_SIZES = [(1920, 1080), (1280, 720), (960, 540), (640, 480), (640, 360)]


@dataclass(frozen=True)
class Mode:
    fourcc: str
    width: int
    height: int
    num: int = 0          # frame rate as a fraction, 0 = let the driver choose
    den: int = 1

    @property
    def fps(self):
        return self.num / self.den if self.num else 30.0

    @property
    def label(self):
        return f"{self.width} × {self.height}, {self.fps:.0f} fps"

    @property
    def key(self):
        return f"{self.width}x{self.height}"


@dataclass
class Camera:
    path: str
    name: str
    driver: str
    bus: str
    modes: list = field(default_factory=list)
    kind: str = "v4l2"
    infrared: bool = False

    @property
    def key(self):
        return f"{self.name}|{self.bus}|{'ir' if self.infrared else 'rgb'}"

    @property
    def label(self):
        return f"{self.name} (infrared)" if self.infrared else self.name

    def best_mode(self, wanted=None):
        """The wanted size if available, otherwise the sharpest smooth mode."""
        for m in self.modes:
            if m.key == wanted:
                return m
        smooth = [m for m in self.modes if m.fps >= 24 and m.width <= 1920]
        pool = smooth or self.modes
        return max(pool, key=lambda m: (m.width * m.height, m.fps))


def _text(raw):
    return raw.split(b"\0", 1)[0].decode("utf-8", "replace").strip()


def clean_name(name):
    """Drivers report 'Integrated_Webcam_HD: Integrate'; make that readable."""
    head, _, tail = name.partition(":")
    if tail and head.strip().lower().replace("_", " ").startswith(tail.strip().lower()[:6].replace("_", " ")):
        name = head
    return re.sub(r"\s+", " ", name.replace("_", " ")).strip() or "Camera"


def _call(fd, request, buf):
    fcntl.ioctl(fd, request, buf, True)
    return buf


def _enumerate(fd, request, make):
    index = 0
    while index < 256:
        try:
            yield bytes(_call(fd, request, make(index)))
        except OSError:
            return
        index += 1


def _intervals(fd, pixfmt, w, h):
    rates = []
    for raw in _enumerate(fd, _ENUM_INTERVALS,
                          lambda i: bytearray(struct.pack("=5I", i, pixfmt, w, h, 0) + bytes(32))):
        kind, num, den = struct.unpack_from("=3I", raw, 16)
        if num and den:
            rates.append((den, num))
        if kind != 1:      # continuous or stepwise: the first entry is the fastest rate
            break
    return rates


def _sizes(fd, pixfmt):
    out = []
    for raw in _enumerate(fd, _ENUM_SIZES,
                          lambda i: bytearray(struct.pack("=3I", i, pixfmt, 0) + bytes(32))):
        kind = struct.unpack_from("=I", raw, 8)[0]
        if kind == 1:
            out.append(struct.unpack_from("=2I", raw, 12))
        else:
            min_w, max_w, _, min_h, max_h, _ = struct.unpack_from("=6I", raw, 12)
            out += [(w, h) for w, h in COMMON_SIZES if min_w <= w <= max_w and min_h <= h <= max_h]
            if not out:
                out.append((max_w, max_h))
            break
    return out


def select_modes(candidates):
    """Keep one mode per size: the fastest, and MJPG when speeds are equal."""
    best = {}
    for m in candidates:
        old = best.get((m.width, m.height))
        rank = (round(min(m.fps, 30)), m.fourcc in ("MJPG", "JPEG"), m.fps)
        if old is None or rank > old[0]:
            best[(m.width, m.height)] = (rank, m)
    return sorted((m for _, m in best.values()), key=lambda m: -(m.width * m.height))


def probe(path):
    """Read one /dev/videoN. Returns (Camera or None, info dict for reports)."""
    info = {"path": path, "name": "", "driver": "", "formats": [], "problem": ""}
    try:
        fd = os.open(path, os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError as e:
        info["problem"] = "no permission to open it" if e.errno == errno.EACCES else os.strerror(e.errno)
        return None, info
    try:
        try:
            raw = bytes(_call(fd, _QUERYCAP, bytearray(104)))
        except OSError as e:
            info["problem"] = os.strerror(e.errno)
            return None, info
        driver, card, bus = _text(raw[:16]), _text(raw[16:48]), _text(raw[48:80])
        caps, dev_caps = struct.unpack_from("=2I", raw, 84)
        info.update(name=card, driver=driver, bus=bus)
        if not (dev_caps if caps & _CAP_DEVICE_CAPS else caps) & _CAP_CAPTURE:
            info["problem"] = "not a picture device (metadata or output only)"
            return None, info
        fourccs, candidates = [], []
        for item in _enumerate(fd, _ENUM_FMT,
                               lambda i: bytearray(struct.pack("=2I", i, _BUF_CAPTURE) + bytes(56))):
            pixfmt = struct.unpack_from("=I", item, 44)[0]
            fourcc = struct.pack("=I", pixfmt & 0x7FFFFFFF).decode("latin1")
            fourccs.append(fourcc)
            sizes = _sizes(fd, pixfmt)
            info["formats"].append((fourcc, sizes))
            if fourcc not in RAW_FORMATS and fourcc not in ("MJPG", "JPEG"):
                continue
            for w, h in sizes:
                rates = _intervals(fd, pixfmt, w, h) or [(0, 1)]
                num, den = max(rates, key=lambda r: (r[0] / r[1] if r[1] else 0) if r[0] <= 60 * r[1] else 0)
                candidates.append(Mode(fourcc, w, h, num, den))
        if "ipu" in driver.lower() or "isys" in driver.lower():
            info["problem"] = "raw Intel IPU6 sensor, needs Intel camera packages to give a picture"
            return None, info
        if not candidates:
            info["problem"] = "no usable picture format"
            return None, info
        words = set(re.split(r"[^a-z]+", card.lower()))
        infrared = bool(words & {"ir", "infrared"}) or all(f in GREY_ONLY for f in fourccs)
        return Camera(path, clean_name(card), driver, bus, select_modes(candidates),
                      infrared=infrared), info
    finally:
        os.close(fd)


def video_nodes():
    return sorted(glob.glob("/dev/video[0-9]*"), key=lambda p: int(re.sub(r"\D", "", p)))


def rank(cam):
    """Colour cameras first, then the one with the best picture."""
    top = max((m.width * m.height for m in cam.modes), default=0)
    return (cam.infrared, -top, cam.path)


def list_cameras(with_reports=False):
    cams, reports = [], []
    for path in video_nodes():
        cam, info = probe(path)
        reports.append(info)
        if cam:
            cams.append(cam)
    cams.sort(key=rank)
    if not any(not c.infrared for c in cams) and any("IPU6" in r["problem"] for r in reports):
        from gi.repository import Gst
        if Gst.ElementFactory.find("libcamerasrc"):
            cams.insert(0, Camera("libcamera", "Built in camera", "libcamera", "", kind="libcamera",
                                  modes=[Mode("", 1280, 720), Mode("", 640, 480)]))
    return (cams, reports) if with_reports else cams


def users_of(path):
    """Names of other programs that currently hold the camera open."""
    found = set()
    try:
        target = os.stat(path).st_rdev
    except OSError:
        return []
    for link in glob.glob("/proc/[0-9]*/fd/*"):
        pid = link.split("/")[2]
        if int(pid) == os.getpid():
            continue
        try:
            if os.readlink(link).startswith("/dev/video") and os.stat(link).st_rdev == target:
                with open(f"/proc/{pid}/comm", encoding="utf-8", errors="replace") as f:
                    found.add(f.read().strip())
        except OSError:
            continue
    return sorted(found)


# ------------------------------------------------------------ driver controls
@dataclass
class Control:
    id: int
    name: str
    type: str             # "int", "bool" or "menu"
    min: int
    max: int
    step: int
    default: int
    value: int
    inactive: bool
    menu: dict = field(default_factory=dict)


_CTRL_TYPES = {1: "int", 2: "bool", 3: "menu"}


class Controls:
    """Reads and writes the settings stored inside the camera itself."""

    def __init__(self, path):
        self.path = path

    def _open(self):
        return os.open(self.path, os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC)

    def list(self):
        try:
            fd = self._open()
        except OSError:
            return []
        out, ctrl_id = [], 0
        try:
            while len(out) < 100:
                try:
                    raw = bytes(_call(fd, _QUERYCTRL,
                                      bytearray(struct.pack("=I", ctrl_id | _NEXT_CTRL) + bytes(64))))
                except OSError:
                    break
                ctrl_id, kind = struct.unpack_from("=2I", raw, 0)
                lo, hi, step, default, flags = struct.unpack_from("=4iI", raw, 40)
                if kind not in _CTRL_TYPES or flags & (_FLAG_DISABLED | _FLAG_READ_ONLY):
                    continue
                try:
                    value = struct.unpack("=Ii", _call(fd, _G_CTRL, bytearray(struct.pack("=Ii", ctrl_id, 0))))[1]
                except OSError:
                    continue
                menu = {}
                if kind == 3:
                    for i in range(max(lo, 0), min(hi, 32) + 1):
                        try:
                            item = _call(fd, _QUERYMENU, bytearray(struct.pack("=2I", ctrl_id, i) + bytes(36)))
                            menu[i] = _text(bytes(item[8:40]))
                        except OSError:
                            continue
                out.append(Control(ctrl_id, _text(raw[8:40]), _CTRL_TYPES[kind], lo, hi, max(step, 1),
                                   default, value, bool(flags & _FLAG_INACTIVE), menu))
        finally:
            os.close(fd)
        return out

    def set(self, ctrl_id, value):
        try:
            fd = self._open()
        except OSError:
            return False
        try:
            _call(fd, _S_CTRL, bytearray(struct.pack("=Ii", ctrl_id, int(value))))
            return True
        except OSError:
            return False
        finally:
            os.close(fd)

    def reset(self):
        """Factory values. Twice, because some only unlock once 'auto' is back on."""
        for _ in range(2):
            for c in self.list():
                if c.value != c.default:
                    self.set(c.id, c.default)
