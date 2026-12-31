"""Records video with sound, and time lapses, to an MP4 file."""
import os
import threading

from gi.repository import GLib, Gst, GstApp  # noqa: F401

QUALITY = {"high": 19, "medium": 23, "small": 28}     # x264 quantizer, lower is better
_BIG_QUEUE = "queue max-size-time=0 max-size-bytes=0 max-size-buffers=0"
_MAX_BACKLOG = 250 * 1024 * 1024
LAPSE_FPS = 30


def list_microphones():
    """[(id, name)] of real inputs, leaving out 'monitor' (speaker loopback) devices."""
    monitor = Gst.DeviceMonitor.new()
    monitor.add_filter("Audio/Source", None)
    mics = []
    if not monitor.start():
        return mics
    for dev in monitor.get_devices() or []:
        props = dev.get_properties()
        el = dev.create_element(None)
        node = el.get_property("device") if el and el.find_property("device") else None
        if not node and props:
            node = props.get_string("node.name")
        if props and props.get_string("device.class") == "monitor":
            continue
        if node and not node.endswith(".monitor") and node not in (m[0] for m in mics):
            mics.append((node, dev.get_display_name()))
    monitor.stop()
    return mics


class Recorder:
    """Feed it frames with push(). The file is playable even after a power cut."""

    def __init__(self, path, caps, quality="high", sound=False, microphone="", base_time=0,
                 lapse=0.0, on_level=None, on_problem=None):
        self.path, self.lapse = path, lapse
        self.on_level, self.on_problem = on_level, on_problem
        self.frames = self.dropped = 0
        self.paused = self.finished = False
        self._lock = threading.Lock()
        self._start = None
        self._offset = 0
        self._gap_from = None
        self._last_seen = 0
        self._last_pts = -1
        self._next_lapse = 0
        self.mic = None
        sound = sound and not lapse
        if sound:
            self._open_microphone(microphone, base_time)
        self.has_sound = self.mic is not None

        desc = (
            f"appsrc name=video is-live=true format=time max-bytes=0 ! {_BIG_QUEUE} ! videoconvert ! "
            f"x264enc pass=quant quantizer={QUALITY.get(quality, 19)} speed-preset=veryfast "
            "key-int-max=60 bframes=0 ! video/x-h264,profile=high ! h264parse ! "
            f"{_BIG_QUEUE} ! mux. "
            "mp4mux name=mux fragment-duration=1000 fragment-mode=first-moov-then-finalise ! "
            "filesink name=file "
        )
        if self.has_sound:
            desc += (f"appsrc name=audio is-live=true format=time max-bytes=0 ! {_BIG_QUEUE} ! "
                     "audioconvert ! audioresample ! audiorate ! avenc_aac bitrate=160000 ! aacparse ! "
                     f"{_BIG_QUEUE} ! mux. ")
        self.pipeline = Gst.parse_launch(desc)
        self.pipeline.get_by_name("file").set_property("location", path)
        self.video = self.pipeline.get_by_name("video")
        self.video.set_property("caps", caps)
        self.audio = self.pipeline.get_by_name("audio")
        if self.audio:
            self.audio.set_property("caps", Gst.Caps.from_string(self.AUDIO_CAPS))
        self.pipeline.set_state(Gst.State.PLAYING)

    AUDIO_CAPS = "audio/x-raw,format=S16LE,rate=48000,channels=2,layout=interleaved"

    def _open_microphone(self, device, base_time):
        mic = Gst.parse_launch(
            "pulsesrc name=src client-name=Camera ! queue ! audioconvert ! audioresample ! "
            f"{self.AUDIO_CAPS} ! level interval=100000000 ! "
            "appsink name=sink emit-signals=true sync=false async=false max-buffers=200 drop=true")
        if device:
            mic.get_by_name("src").set_property("device", device)
        mic.use_clock(Gst.SystemClock.obtain())
        mic.set_start_time(Gst.CLOCK_TIME_NONE)
        mic.set_base_time(base_time)
        mic.get_by_name("sink").connect("new-sample", self._sound)
        mic.set_state(Gst.State.PLAYING)
        change, _, _ = mic.get_state(3 * Gst.SECOND)
        if change in (Gst.StateChangeReturn.FAILURE, Gst.StateChangeReturn.ASYNC):
            mic.set_state(Gst.State.NULL)
            return
        bus = mic.get_bus()
        bus.enable_sync_message_emission()
        bus.connect("sync-message", self._mic_message)
        self.mic = mic

    # ---------------------------------------------------------------- feeding
    def _map_time(self, t):
        """Camera time -> position in the file, with pauses cut out."""
        if self._start is None:
            return None
        return t - self._start - self._offset

    def push(self, sample, t):
        """Called on the camera thread for every frame."""
        if t == Gst.CLOCK_TIME_NONE:
            return
        with self._lock:
            if self.finished:
                return
            if self.paused:
                if self._gap_from is None:
                    self._gap_from = self._last_seen or t
                return
            if self._gap_from is not None:
                self._offset += t - self._gap_from
                self._gap_from = None
            if self._start is None:
                self._start = t
            self._last_seen = t
            pts = self._map_time(t)
            if self.lapse:
                if pts < self._next_lapse:
                    return
                self._next_lapse += int(self.lapse * Gst.SECOND)
                pts = self.frames * Gst.SECOND // LAPSE_FPS
            if pts <= self._last_pts:
                return
            if self.video.get_property("current-level-bytes") > _MAX_BACKLOG:
                self.dropped += 1            # laptop too slow: skip frames, never eat all memory
                return
            self._last_pts = pts
            self.frames += 1
            buf = sample.get_buffer().copy()
            buf.pts, buf.dts = pts, Gst.CLOCK_TIME_NONE
            self.video.emit("push-buffer", buf)

    def _sound(self, sink):
        sample = sink.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.OK
        with self._lock:
            if self.finished or self.paused or self._gap_from is not None:
                return Gst.FlowReturn.OK
            src = sample.get_buffer()
            pts = self._map_time(src.pts)
            if pts is None or pts < 0:
                return Gst.FlowReturn.OK
            buf = src.copy()
            buf.pts, buf.dts = pts, Gst.CLOCK_TIME_NONE
            self.audio.emit("push-buffer", buf)
        return Gst.FlowReturn.OK

    def _mic_message(self, _bus, msg):
        if msg.type == Gst.MessageType.ELEMENT and self.on_level:
            s = msg.get_structure()
            if s and s.get_name() == "level":
                peak = max(s.get_value("peak"))
                GLib.idle_add(self.on_level, min(max((peak + 50) / 50, 0.0), 1.0))
        elif msg.type == Gst.MessageType.ERROR and not self.finished:
            # Microphone unplugged: end the sound track, keep filming.
            self.audio.emit("end-of-stream")
            if self.on_problem:
                GLib.idle_add(self.on_problem, "The microphone stopped. The video continues without sound.")

    # --------------------------------------------------------------- controls
    def set_paused(self, paused):
        with self._lock:
            self.paused = paused

    @property
    def seconds(self):
        """Length of the finished video so far."""
        return max(self._last_pts, 0) / Gst.SECOND

    def error(self):
        """A write problem such as a full disk, or None."""
        msg = self.pipeline.get_bus().pop_filtered(Gst.MessageType.ERROR)
        return msg.parse_error()[0].message if msg else None

    def finish(self):
        """Close the file. Blocks, so call it from a worker thread. Returns path or None."""
        with self._lock:
            if self.finished:
                return None
            self.finished = True
        if self.mic:
            self.mic.set_state(Gst.State.NULL)
        self.video.emit("end-of-stream")
        if self.audio:
            self.audio.emit("end-of-stream")
        if self.frames:
            self.pipeline.get_bus().timed_pop_filtered(
                120 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
        self.pipeline.set_state(Gst.State.NULL)
        if not self.frames or not os.path.getsize(self.path):
            try:
                os.unlink(self.path)
            except OSError:
                pass
            return None
        return self.path
