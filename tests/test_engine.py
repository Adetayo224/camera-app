"""Run with: /usr/bin/python3 -m unittest discover -s tests -v"""
import json
import os
import stat
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

APP = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app")
sys.path.insert(0, APP)

import gi  # noqa: E402

gi.require_version("Gst", "1.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GLib, Gst  # noqa: E402

Gst.init(None)
import camera  # noqa: E402
import devices  # noqa: E402
import photo  # noqa: E402
import storage  # noqa: E402
from recorder import Recorder  # noqa: E402

TEST_CAM = devices.Camera("test", "Test", "test", "", [devices.Mode("", 1280, 720, 30, 1)], kind="test")


def spin(seconds, until=None):
    ctx, end = GLib.MainContext.default(), time.monotonic() + seconds
    while time.monotonic() < end and not (until and until()):
        ctx.iteration(False)
        time.sleep(0.002)


def probe_file(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-count_frames", "-show_streams", "-show_format",
                          "-of", "json", path], capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


class Pure(unittest.TestCase):
    def test_crop_never_leaves_the_picture(self):
        for w, h in ((1920, 1080), (1280, 720), (640, 480), (320, 180)):
            for aspect in camera.ASPECTS.values():
                for zoom in (1, 1.3, 2.7, 5):
                    for cx, cy in ((0, 0), (0.5, 0.5), (1, 1)):
                        l, r, t, b, ow, oh = camera.crop_box(w, h, aspect, zoom, cx, cy)
                        self.assertTrue(min(l, r, t, b) >= 0)
                        self.assertTrue(w - l - r >= 2 and h - t - b >= 2)
                        self.assertEqual((ow % 2, oh % 2), (0, 0))

    def test_mjpg_wins_when_raw_is_slow(self):
        modes = devices.select_modes([devices.Mode("YUYV", 1280, 720, 10), devices.Mode("MJPG", 1280, 720, 30),
                                      devices.Mode("YUYV", 640, 480, 30)])
        self.assertEqual(modes[0].fourcc, "MJPG")

    def test_smooth_mode_chosen_over_slow_sharp_one(self):
        cam = devices.Camera("x", "x", "uvcvideo", "", [devices.Mode("YUYV", 1920, 1080, 5),
                                                        devices.Mode("MJPG", 1280, 720, 30)])
        self.assertEqual(cam.best_mode().height, 720)
        self.assertEqual(cam.best_mode("1920x1080").height, 1080)

    def test_infrared_camera_is_never_first(self):
        ir = devices.Camera("/dev/video0", "IR", "uvcvideo", "", [devices.Mode("GREY", 1920, 1080, 30)], infrared=True)
        rgb = devices.Camera("/dev/video2", "HD", "uvcvideo", "", [devices.Mode("MJPG", 1280, 720, 30)])
        self.assertIs(sorted([ir, rgb], key=devices.rank)[0], rgb)

    def test_names(self):
        self.assertEqual(devices.clean_name("Integrated_Webcam_HD: Integrate"), "Integrated Webcam HD")
        self.assertEqual(devices.clean_name("USB Cam: Front"), "USB Cam: Front")

    def test_damaged_settings_are_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s.json")
            for text in ("{broken", "[]", '{"timer": "x", "grid": 5, "photo_dir": null, "lapse_interval": 5}'):
                with open(p, "w") as f:
                    f.write(text)
                s = storage.Settings(p)
                self.assertEqual((s["timer"], s["grid"], s["photo_dir"]), (0, False, ""))
            self.assertEqual(s["lapse_interval"], 5.0)

    def test_files_are_private_and_never_overwritten(self):
        with tempfile.TemporaryDirectory() as d:
            folder = os.path.join(d, "Camera")
            names = {storage.reserve(folder, "IMG", ".jpg", 0) for _ in range(20)}
            self.assertEqual(len(names), 20)
            self.assertEqual(stat.S_IMODE(os.stat(names.pop()).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.stat(folder).st_mode), 0o700)


class FakeDriver:
    """Answers ioctls like a laptop webcam: MJPG is fast, YUYV is slow, brightness was changed."""
    FORMATS = [(b"MJPG", [(1280, 720, 30), (640, 480, 30)]), (b"YUYV", [(1280, 720, 10), (640, 480, 30)])]

    def __init__(self, name=b"Integrated_Webcam_HD: Integrate", formats=None):
        self.name, self.formats = name, formats or self.FORMATS
        self.values = {0x00980900: 90, 0x00980918: 2}

    def __call__(self, _fd, req, buf, _mutate=True):
        def u(off):
            return struct.unpack_from("=I", buf, off)[0]
        if req == devices._QUERYCAP:
            struct.pack_into("=16s32s32sIII", buf, 0, b"uvcvideo", self.name, b"usb-0000:00:14.0-6", 0,
                             0x84A00001, 0x04200001)
        elif req == devices._ENUM_FMT and u(0) < len(self.formats):
            buf[44:48] = self.formats[u(0)][0]
        elif req in (devices._ENUM_SIZES, devices._ENUM_INTERVALS):
            sizes = dict(self.formats)[struct.pack("=I", u(4))]
            if req == devices._ENUM_SIZES and u(0) < len(sizes):
                struct.pack_into("=III", buf, 8, 1, *sizes[u(0)][:2])
            elif req == devices._ENUM_INTERVALS and u(0) == 0:
                fps = next(f for w, h, f in sizes if (w, h) == (u(8), u(12)))
                struct.pack_into("=III", buf, 16, 1, 1, fps)
            else:
                raise OSError(22, "end")
        elif req == devices._QUERYCTRL:
            ctrl = next((c for c in sorted(self.values) if c > u(0) & 0x7FFFFFFF), None)
            if ctrl is None:
                raise OSError(22, "end")
            kind, name, lo, hi, default = ((1, b"Brightness", 0, 255, 128) if ctrl == 0x00980900
                                           else (3, b"Power Line Frequency", 0, 2, 1))
            struct.pack_into("=II32siiiiI", buf, 0, ctrl, kind, name, lo, hi, 1, default, 0)
        elif req == devices._QUERYMENU:
            buf[8:14] = [b"Off   ", b"50 Hz ", b"60 Hz "][u(4)]
        elif req == devices._G_CTRL:
            struct.pack_into("=i", buf, 4, self.values[u(0)])
        elif req == devices._S_CTRL:
            self.values[u(0)] = struct.unpack_from("=i", buf, 4)[0]
        else:
            raise OSError(22, "end")
        return 0


class Driver(unittest.TestCase):
    def run_with(self, driver, func):
        with mock.patch.object(devices.fcntl, "ioctl", driver):
            return func("/dev/null")

    def test_laptop_webcam(self):
        cam, info = self.run_with(FakeDriver(), devices.probe)
        self.assertEqual((cam.name, cam.infrared, info["problem"]), ("Integrated Webcam HD", False, ""))
        self.assertEqual(cam.best_mode(), devices.Mode("MJPG", 1280, 720, 30, 1))

    def test_infrared_sensor(self):
        cam, _ = self.run_with(FakeDriver(formats=[(b"GREY", [(640, 360, 30)])]), devices.probe)
        self.assertTrue(cam.infrared)

    def test_controls_and_factory_reset(self):
        drv = FakeDriver()
        items = {c.name: c for c in self.run_with(drv, lambda p: devices.Controls(p).list())}
        self.assertEqual(items["Brightness"].value, 90)
        self.assertEqual(items["Power Line Frequency"].menu[1].strip(), "50 Hz")
        self.run_with(drv, lambda p: devices.Controls(p).reset())
        self.assertEqual(drv.values, {0x00980900: 128, 0x00980918: 1})

    def test_missing_camera_is_reported(self):
        for fourcc in ("MJPG", "YUYV", "GREY"):
            errors = []
            stream = camera.CameraStream(lambda *_: None, errors.append)
            cam = devices.Camera("/dev/video99", "x", "uvcvideo", "", [devices.Mode(fourcc, 640, 480, 30, 1)])
            stream.start(cam, cam.modes[0])
            spin(4, lambda: errors)
            self.assertEqual(errors, ["lost"])
            self.assertFalse(stream.running)


class NetworkLock(unittest.TestCase):
    def test_internet_is_impossible_and_local_works(self):
        code = f"""
import sys, socket, subprocess, threading
sys.path.insert(0, {APP!r})
import privacy
assert privacy.lock_network()
def blocked(fam, kind=socket.SOCK_STREAM):
    try: socket.socket(fam, kind)
    except PermissionError: return True
    return False
assert blocked(socket.AF_INET) and blocked(socket.AF_INET6)
assert blocked(socket.AF_INET, socket.SOCK_DGRAM)
res = []
t = threading.Thread(target=lambda: res.append(blocked(socket.AF_INET))); t.start(); t.join()
assert res == [True]
socket.socket(socket.AF_UNIX).close()
child = subprocess.run([sys.executable, '-c', 'import socket; socket.socket()'], capture_output=True)
assert b'PermissionError' in child.stderr
import ctypes
libc = ctypes.CDLL(None, use_errno=True)
assert libc.syscall(425, 1, None) == -1 and ctypes.get_errno() == 13
"""
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)


class Live(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.frames, self.errors = [], []
        self.stream = camera.CameraStream(lambda b, w, h: self.frames.append((w, h, len(b.get_data()))),
                                          self.errors.append)
        self.stream.start(TEST_CAM, TEST_CAM.modes[0])
        spin(5, lambda: self.stream.latest() and self.frames)

    def tearDown(self):
        self.stream.stop()
        self.dir.cleanup()
        self.assertEqual(self.errors, [])

    def test_photo_in_every_filter_and_shape(self):
        for name in camera.FILTERS:
            self.stream.set_filter(name)
            spin(0.4)
            pix = photo.to_pixbuf(self.stream.latest())
            self.assertEqual((pix.get_width(), pix.get_height()), (1280, 720))
        self.stream.set_filter("None")
        for aspect, size in (("1:1", (720, 720)), ("4:3", (960, 720)), ("full", (1280, 720))):
            self.stream.set_aspect(aspect)
            self.stream.set_zoom(2.5, (0.9, 0.1))
            spin(0.5)
            for fmt in ("jpg", "png"):
                path = photo.save(self.stream.latest(), self.dir.name, fmt)
                s = probe_file(path)["streams"][0]
                self.assertEqual((s["width"], s["height"]), size)

    def test_low_light_reduces_noise(self):
        import numpy as np
        caps = Gst.Caps.from_string("video/x-raw,format=I420,width=64,height=64,framerate=30/1")
        rng = np.random.default_rng(1)
        shots = []
        for _ in range(16):
            y = np.clip(rng.normal(120, 12, 4096), 0, 255).astype(np.uint8)
            shots.append(Gst.Sample.new(Gst.Buffer.new_wrapped(y.tobytes() + b"\x80" * 2048), caps, None, None))
        one, many = photo.frame_array(shots[0])[:4096].std(), photo.frame_array(photo.low_light(shots))[:4096].std()
        self.assertLess(many, one / 3)

    def _record(self, seconds, **kw):
        path = storage.reserve(self.dir.name, "VID", ".mp4")
        rec = Recorder(path, self.stream.latest().get_caps(), base_time=self.stream.pipeline.get_base_time(), **kw)
        self.stream.add_consumer(rec.push)
        spin(seconds)
        return rec, path

    def _finish(self, rec):
        self.stream.remove_consumer(rec.push)
        return rec.finish()

    def test_pause_is_cut_out(self):
        rec, path = self._record(2)
        rec.set_paused(True)
        spin(2)
        rec.set_paused(False)
        self.stream.set_zoom(3)
        spin(2)
        self.assertEqual(self._finish(rec), path)
        info = probe_file(path)
        self.assertAlmostEqual(float(info["format"]["duration"]), 4, delta=0.5)
        self.assertGreater(int(info["streams"][0]["nb_read_frames"]), 90)

    def test_time_lapse_speeds_up(self):
        rec, path = self._record(3, lapse=0.2)
        self._finish(rec)
        info = probe_file(path)
        self.assertAlmostEqual(int(info["streams"][0]["nb_read_frames"]), 15, delta=2)
        self.assertLess(float(info["format"]["duration"]), 0.8)

    def test_crash_leaves_a_playable_file(self):
        rec, path = self._record(6)
        time.sleep(0.2)
        with open(path, "rb") as f:
            snapshot = f.read()              # what is on disk if the power dies now
        self._finish(rec)
        broken = path + ".crash.mp4"
        with open(broken, "wb") as f:
            f.write(snapshot)
        self.assertGreater(int(probe_file(broken)["streams"][0]["nb_read_frames"]), 60)

    def test_nothing_recorded_leaves_no_file(self):
        path = storage.reserve(self.dir.name, "VID", ".mp4")
        rec = Recorder(path, self.stream.latest().get_caps())
        self.assertIsNone(rec.finish())
        self.assertFalse(os.path.exists(path))

    @unittest.skipUnless(os.environ.get("CAMERA_TEST_SOUND"), "needs a sound server")
    def test_sound_stays_in_sync(self):
        rec, path = self._record(3, sound=True)
        self.assertTrue(rec.has_sound)
        rec.set_paused(True)
        spin(1)
        rec.set_paused(False)
        spin(2)
        self._finish(rec)
        streams = {s["codec_type"]: s for s in probe_file(path)["streams"]}
        self.assertAlmostEqual(float(streams["audio"]["duration"]), float(streams["video"]["duration"]), delta=0.3)


if __name__ == "__main__":
    unittest.main()
