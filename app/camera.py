"""Live camera pipeline: picture in, preview and full size frames out."""
import threading
import time

import gi

gi.require_version("Gst", "1.0")
gi.require_version("GstApp", "1.0")
gi.require_version("GstVideo", "1.0")
from gi.repository import GLib, Gst, GstApp, GstVideo  # noqa: E402,F401

from devices import RAW_FORMATS  # noqa: E402

ASPECTS = {"full": None, "16:9": 16 / 9, "4:3": 4 / 3, "1:1": 1.0}

# name -> (coloreffects preset, brightness, contrast, saturation)
FILTERS = {
    "None": ("none", 0, 1, 1),
    "Vivid": ("none", 0, 1.12, 1.45),
    "Soft": ("none", 0.06, 0.85, 0.85),
    "Mono": ("none", 0, 1, 0),
    "Noir": ("none", -0.04, 1.45, 0),
    "Sepia": ("sepia", 0, 1, 1),
    "Film": ("xpro", 0, 1, 1),
    "Heat": ("heat", 0, 1, 1),
    "X ray": ("xray", 0, 1, 1),
}
PREVIEW_WIDTH = 1280
MAX_ZOOM = 5.0
STALL_SECONDS = 6


def even(n):
    return max(2, int(round(n)) // 2 * 2)


def crop_box(width, height, aspect, zoom, cx=0.5, cy=0.5):
    """Returns (left, right, top, bottom, output width, output height)."""
    out_w, out_h = width, height
    if aspect:
        if width / height > aspect:
            out_w = height * aspect
        else:
            out_h = width / aspect
    out_w, out_h = even(out_w), even(out_h)
    w, h = even(out_w / zoom), even(out_h / zoom)
    left = int(min(max(cx * width - w / 2, 0), width - w)) // 2 * 2
    top = int(min(max(cy * height - h / 2, 0), height - h)) // 2 * 2
    return left, width - w - left, top, height - h - top, out_w, out_h


def source_description(cam, mode):
    if cam.kind == "test":
        return ("videotestsrc is-live=true pattern=ball ! "
                f"video/x-raw,format=I420,width={mode.width},height={mode.height},framerate=30/1")
    if cam.kind == "demo":           # a still picture, used for screenshots and tests
        return (f'filesrc location="{cam.path}" ! decodebin ! videoconvert ! videoscale ! '
                f"video/x-raw,format=I420,width={mode.width},height={mode.height} ! "
                "imagefreeze is-live=true ! video/x-raw,framerate=30/1")
    size = f"width={mode.width},height={mode.height}"
    if mode.num:
        size += f",framerate={mode.num}/{mode.den}"
    if cam.kind == "libcamera":
        return f"libcamerasrc ! video/x-raw,{size}"
    if mode.fourcc in ("MJPG", "JPEG"):
        return f'v4l2src device="{cam.path}" ! image/jpeg,{size} ! queue max-size-buffers=2 leaky=downstream ! jpegdec'
    return f'v4l2src device="{cam.path}" ! video/x-raw,format={RAW_FORMATS[mode.fourcc]},{size}'


class CameraStream:
    """Owns one GStreamer pipeline. Callbacks named on_* arrive on the GTK thread."""

    def __init__(self, on_frame, on_error):
        self.on_frame, self.on_error = on_frame, on_error
        self.pipeline = None
        self.cam = self.mode = None
        self.zoom, self.center = 1.0, (0.5, 0.5)
        self.aspect = "full"
        self.filter = "None"
        self.adjust = {"brightness": 0.0, "contrast": 1.0, "saturation": 1.0}
        self.mirror, self.save_mirrored = True, False
        self.size = (0, 0)
        self._lock = threading.Lock()
        self._consumers = []          # full size frame receivers (recorder, burst...)
        self._sample = None
        self._pending = None
        self._generation = 0
        self._last_frame = 0.0
        self._watchdog = 0

    # ------------------------------------------------------------- life cycle
    def start(self, cam, mode):
        self.stop()
        self.cam, self.mode = cam, mode
        desc = (
            f"{source_description(cam, mode)} ! queue max-size-buffers=3 leaky=downstream ! "
            "videoconvert ! videocrop name=crop ! videoscale add-borders=false ! capsfilter name=out ! "
            "videobalance name=balance ! videoflip name=flip_saved ! tee name=t "
            "t. ! queue max-size-buffers=3 ! sel.sink_0 "
            "t. ! valve name=fx_valve drop=true ! queue max-size-buffers=3 ! videoconvert ! "
            "coloreffects name=fx ! videoconvert ! video/x-raw,format=I420 ! sel.sink_1 "
            "input-selector name=sel sync-streams=false ! tee name=o "
            "o. ! queue max-size-buffers=3 leaky=downstream ! "
            "appsink name=full emit-signals=true sync=false async=false max-buffers=3 drop=true "
            "o. ! queue max-size-buffers=2 leaky=downstream ! videoscale add-borders=false ! videoconvert ! "
            "capsfilter name=small ! videoflip name=flip_preview ! "
            "appsink name=preview emit-signals=true sync=false async=false max-buffers=1 drop=true"
        )
        self._generation += 1
        gen = self._generation
        self.pipeline = Gst.parse_launch(desc)
        clock = Gst.SystemClock.obtain()
        self.pipeline.use_clock(clock)       # shared with the microphone, keeps lips in sync
        self._apply_geometry()
        self._apply_look()
        self._apply_flip()
        self._el("full").connect("new-sample", self._full_frame, gen)
        self._el("preview").connect("new-sample", self._preview_frame, gen)
        bus = self.pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self._message, gen)
        self._last_frame = time.monotonic()
        self._watchdog = GLib.timeout_add_seconds(1, self._check_stall, gen)
        # A failure here is also posted on the bus, which reports the reason.
        self.pipeline.set_state(Gst.State.PLAYING)

    def stop(self):
        self._generation += 1
        if self._watchdog:
            GLib.source_remove(self._watchdog)
            self._watchdog = 0
        if self.pipeline:
            self.pipeline.get_bus().remove_signal_watch()
            self.pipeline.set_state(Gst.State.NULL)
            self.pipeline = None
        with self._lock:
            self._sample = self._pending = None

    @property
    def running(self):
        return self.pipeline is not None

    def _el(self, name):
        return self.pipeline.get_by_name(name)

    # ------------------------------------------------------------ live changes
    def _apply_geometry(self):
        if not self.pipeline:
            return
        l, r, t, b, w, h = crop_box(self.mode.width, self.mode.height, ASPECTS[self.aspect],
                                    self.zoom, *self.center)
        crop = self._el("crop")
        for k, v in (("left", l), ("right", r), ("top", t), ("bottom", b)):
            crop.set_property(k, v)
        if self.size != (w, h) or self._el("out").get_property("caps").is_any():
            self.size = (w, h)
            self._el("out").set_property("caps", Gst.Caps.from_string(
                f"video/x-raw,format=I420,width={w},height={h},pixel-aspect-ratio=1/1"))
            scale = min(1.0, PREVIEW_WIDTH / w)
            self._el("small").set_property("caps", Gst.Caps.from_string(
                f"video/x-raw,format=BGRA,width={even(w * scale)},height={even(h * scale)},"
                "pixel-aspect-ratio=1/1"))

    def _apply_look(self):
        if not self.pipeline:
            return
        preset, brightness, contrast, saturation = FILTERS[self.filter]
        a, bal = self.adjust, self._el("balance")
        bal.set_property("brightness", max(-1.0, min(1.0, brightness + a["brightness"])))
        bal.set_property("contrast", max(0.0, min(2.0, contrast * a["contrast"])))
        bal.set_property("saturation", max(0.0, min(2.0, saturation * a["saturation"])))
        use_fx, sel = preset != "none", self._el("sel")
        if use_fx:
            Gst.util_set_object_arg(self._el("fx"), "preset", preset)
        self._el("fx_valve").set_property("drop", not use_fx)
        sel.set_property("active-pad", sel.get_static_pad("sink_1" if use_fx else "sink_0"))

    def _apply_flip(self):
        if self.pipeline:
            saved = self.mirror and self.save_mirrored
            for name, on in (("flip_saved", saved), ("flip_preview", self.mirror and not saved)):
                Gst.util_set_object_arg(self._el(name), "method", "horizontal-flip" if on else "none")

    def set_zoom(self, zoom, center=None):
        self.zoom = min(max(zoom, 1.0), MAX_ZOOM)
        half = 0.5 / self.zoom
        cx, cy = center or self.center
        self.center = (min(max(cx, half), 1 - half), min(max(cy, half), 1 - half))
        self._apply_geometry()

    def set_aspect(self, aspect):
        self.aspect = aspect if aspect in ASPECTS else "full"
        self._apply_geometry()

    def set_filter(self, name):
        self.filter = name
        self._apply_look()

    def set_adjust(self, key, value):
        self.adjust[key] = value
        self._apply_look()

    def set_mirror(self, mirror, save_mirrored):
        self.mirror, self.save_mirrored = mirror, save_mirrored
        self._apply_flip()

    # ----------------------------------------------------------------- frames
    def add_consumer(self, func):
        """func(sample, running_time) runs on the camera thread for each frame."""
        with self._lock:
            self._consumers = self._consumers + [func]

    def remove_consumer(self, func):
        with self._lock:
            self._consumers = [f for f in self._consumers if f != func]

    def latest(self):
        with self._lock:
            return self._sample

    def _full_frame(self, sink, gen):
        sample = sink.emit("pull-sample")
        if sample is None or gen != self._generation:
            return Gst.FlowReturn.OK
        with self._lock:
            self._sample = sample
            consumers = self._consumers
        self._last_frame = time.monotonic()
        for func in consumers:
            func(sample, sample.get_buffer().pts)
        return Gst.FlowReturn.OK

    def _preview_frame(self, sink, gen):
        sample = sink.emit("pull-sample")
        if sample is None or gen != self._generation:
            return Gst.FlowReturn.OK
        s = sample.get_caps().get_structure(0)
        buf = sample.get_buffer()
        ok, info = buf.map(Gst.MapFlags.READ)
        if not ok:
            return Gst.FlowReturn.OK
        frame = (GLib.Bytes.new(info.data), s.get_value("width"), s.get_value("height"))
        buf.unmap(info)
        with self._lock:
            idle = self._pending is None      # drop frames the screen cannot keep up with
            self._pending = frame
        if idle:
            GLib.idle_add(self._deliver, gen, priority=GLib.PRIORITY_DEFAULT)
        return Gst.FlowReturn.OK

    def _deliver(self, gen):
        with self._lock:
            frame, self._pending = self._pending, None
        if frame and gen == self._generation:
            self.on_frame(*frame)
        return False

    # ----------------------------------------------------------------- errors
    def _message(self, _bus, msg, gen):
        if gen != self._generation:
            return
        if msg.type == Gst.MessageType.ERROR:
            err, debug = msg.parse_error()
            print(f"camera-app: {err.message} ({debug})")
            self._fail(classify(err.message, debug or ""))
        elif msg.type == Gst.MessageType.EOS:
            self._fail("lost")

    def _check_stall(self, gen):
        if gen != self._generation:
            return False
        if time.monotonic() - self._last_frame > STALL_SECONDS:
            self._watchdog = 0
            self._fail("silent")
            return False
        return True

    def _fail(self, reason):
        self.stop()
        self.on_error(reason)


def classify(message, debug):
    text = f"{message} {debug}".lower()
    if "busy" in text:
        return "busy"
    if "permission" in text:
        return "permission"
    if "no such device" in text or "no such file" in text or "cannot identify device" in text:
        return "lost"
    if "not-negotiated" in text or "negotiat" in text:
        return "format"
    return "failed"
