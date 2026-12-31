"""A small video player that draws the same way as the live camera picture."""
from gi.repository import GLib, Gst, Gtk, Pango

from widgets import Viewfinder, icon_button


def _time(ns):
    s = max(ns, 0) // Gst.SECOND
    return f"{s // 60}:{s % 60:02}"


class Player(Gtk.Overlay):
    def __init__(self, on_broken):
        super().__init__(hexpand=True, vexpand=True)
        self.on_broken = on_broken
        self.pipe, self.playing, self.ended = None, False, False
        self._gen = self._tick = 0
        self.screen = Viewfinder()
        click = Gtk.GestureClick()
        click.connect("released", lambda *_: self.toggle())
        self.screen.add_controller(click)
        self.set_child(self.screen)
        bar = Gtk.Box(spacing=8, valign=Gtk.Align.END, halign=Gtk.Align.CENTER, margin_bottom=14)
        bar.add_css_class("panel")
        self.button = icon_button("play", "Play or pause (Space)", self.toggle)
        self.scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 1, 0.01)
        self.scale.set_size_request(420, -1)
        self.scale.set_draw_value(False)
        self.scale.connect("change-value", self._seek)
        self.label = Gtk.Label(label="0:00 / 0:00", width_chars=13, ellipsize=Pango.EllipsizeMode.END)
        for w in (self.button, self.scale, self.label):
            bar.append(w)
        self.add_overlay(bar)

    def open(self, path):
        self.close()
        gen = self._gen
        self.pipe = Gst.ElementFactory.make("playbin")
        self.pipe.set_property("uri", Gst.filename_to_uri(path))
        sink = Gst.parse_bin_from_description(
            "videoconvert ! video/x-raw,format=BGRA ! "
            "appsink name=out emit-signals=true max-buffers=1 drop=true", True)
        out = sink.get_by_name("out")
        out.connect("new-preroll", self._sample, "pull-preroll", gen)
        out.connect("new-sample", self._sample, "pull-sample", gen)
        self.pipe.set_property("video-sink", sink)
        bus = self.pipe.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self._message, gen)
        self.pipe.set_state(Gst.State.PAUSED)
        self._tick = GLib.timeout_add(100, self._progress)

    def close(self):
        self._gen += 1
        if self._tick:
            GLib.source_remove(self._tick)
            self._tick = 0
        if self.pipe:
            self.pipe.get_bus().remove_signal_watch()
            self.pipe.set_state(Gst.State.NULL)
            self.pipe = None
        self.screen.clear()
        self._set_playing(False)
        self.ended = False

    def toggle(self):
        if not self.pipe:
            return
        if self.ended:
            self._jump(0)
        self._set_playing(not self.playing)
        self.pipe.set_state(Gst.State.PLAYING if self.playing else Gst.State.PAUSED)

    def _set_playing(self, on):
        self.playing = on
        self.button.get_child().set_from_icon_name("cam-pause" if on else "cam-play")

    def _jump(self, position):
        self.ended = False
        self.pipe.seek_simple(Gst.Format.TIME, Gst.SeekFlags.FLUSH | Gst.SeekFlags.ACCURATE, position)

    def _seek(self, _scale, _kind, value):
        if self.pipe:
            self._jump(int(min(max(value, 0), 1) * self._duration()))
        return False

    def _duration(self):
        ok, d = self.pipe.query_duration(Gst.Format.TIME)
        return d if ok and d > 0 else 0

    def _progress(self):
        total = self._duration()
        ok, now = self.pipe.query_position(Gst.Format.TIME)
        if total and ok:
            now = total if self.ended else min(now, total)
            self.scale.set_value(now / total)
            self.label.set_label(f"{_time(now)} / {_time(total + Gst.SECOND // 2)}")
        return True

    def _sample(self, sink, pull, gen):
        sample = sink.emit(pull)
        if sample and gen == self._gen:
            s, buf = sample.get_caps().get_structure(0), sample.get_buffer()
            data = GLib.Bytes.new(buf.extract_dup(0, buf.get_size()))
            GLib.idle_add(self._draw, gen, data, s.get_value("width"), s.get_value("height"))
        return Gst.FlowReturn.OK

    def _draw(self, gen, data, w, h):
        if gen == self._gen:
            self.screen.show_frame(data, w, h)
        return False

    def _message(self, _bus, msg, gen):
        if gen != self._gen:
            return
        if msg.type == Gst.MessageType.EOS:
            self.ended = True
            self._set_playing(False)
            self.pipe.set_state(Gst.State.PAUSED)
        elif msg.type == Gst.MessageType.ERROR:
            print(f"camera-app: playback: {msg.parse_error()[0].message}")
            self.close()
            self.on_broken()
