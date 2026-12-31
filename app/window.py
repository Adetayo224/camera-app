"""The camera window."""
import os
import time

from gi.repository import Adw, Gdk, GLib, Gst, Gtk

import photo
import storage
from camera import ASPECTS, FILTERS, CameraStream
from devices import Controls, list_cameras, users_of, video_nodes
from preferences import Preferences
from recorder import Recorder
from viewer import Viewer
from widgets import Viewfinder, icon, icon_button, in_background, load_thumbnail, tool

TIMERS = [0, 3, 5, 10]
INTERVALS = [0.5, 1.0, 2.0, 5.0, 10.0, 30.0, 60.0]
MODES = [("photo", "Photo"), ("video", "Video"), ("lapse", "Time lapse")]
POWER_LINE = 0x00980918            # V4L2_CID_POWER_LINE_FREQUENCY
SHUTTER_SOUND = "/usr/share/sounds/freedesktop/stereo/camera-shutter.oga"
BURST_MAX = 50

PROBLEMS = {
    "none": ("No camera found", "Linux does not see a usable camera. If your laptop has a camera key or a slider "
             "over the lens, try that first. An external USB camera will be picked up as soon as you plug it in."),
    "ipu6": ("The built in camera needs a driver", "Your laptop uses an Intel IPU6 camera. The README explains "
             "which packages to install. Any USB camera works without them."),
    "busy": ("The camera is in use", "Close the other app and the picture will come back by itself."),
    "permission": ("No permission to use the camera", "Add your user to the video group with "
                   "“sudo usermod -aG video $USER”, then log out and back in."),
    "lost": ("The camera was disconnected", "Plug it back in and the picture will come back by itself."),
    "silent": ("The camera is not sending a picture", "It opened, but no picture arrived. Try again, or choose a smaller "
               "picture size in Settings. If it keeps happening, restart the laptop."),
    "format": ("This picture size does not work", "The camera refused the chosen size. Pick another one in Settings."),
    "failed": ("The camera could not start", "Try again. If it keeps failing, copy the camera report from Settings."),
}


def mains_frequency(timezone):
    """1 = 50 Hz, 2 = 60 Hz. The wrong value makes lamps flicker in the picture."""
    sixty = ("America/", "US/", "Canada/", "Pacific/Honolulu", "Pacific/Guam", "Asia/Seoul", "Asia/Manila",
             "Asia/Taipei", "Asia/Riyadh")
    fifty = ("America/Argentina", "America/Buenos", "America/Santiago", "America/Montevideo", "America/Asuncion",
             "America/La_Paz", "America/Jamaica", "America/Punta")
    if timezone.startswith(sixty) and not timezone.startswith(fifty):
        return 2
    return 1


def clock(seconds):
    s = int(seconds)
    return f"{s // 3600}:{s // 60 % 60:02}:{s % 60:02}" if s >= 3600 else f"{s // 60:02}:{s % 60:02}"


class CameraWindow(Adw.ApplicationWindow):
    def __init__(self, app, settings, extra_cameras=()):
        super().__init__(application=app, title="Camera", default_width=1180, default_height=720)
        self.add_css_class("camera")
        self.set_size_request(760, 560)
        self.settings, self.extra = settings, list(extra_cameras)
        self.cameras, self.cam, self.mode = [], None, None
        self.shot_mode = "photo"
        self.recorder = None
        self.starting = self.finishing = self.closing = self.shooting = False
        self.count_source = self.burst_source = 0
        self.retry_source = self.suspend_source = 0
        self.problem = None
        self.dark_checks = 0
        self.low_light = self.flash = False
        self.sound = None
        self.stream = CameraStream(self._frame, self._camera_problem)
        self.stream.set_aspect(settings["aspect"])
        self.stream.set_mirror(settings["mirror"], settings["save_mirrored"])

        self.toasts = Adw.ToastOverlay()
        self.pages = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, transition_duration=150, vexpand=True)
        self.viewer = Viewer(settings, self.close_viewer, self.toast)
        self.pages.add_named(self._camera_page(), "camera")
        self.pages.add_named(self.viewer, "viewer")
        header = Adw.HeaderBar()
        self.settings_btn = Gtk.Button(child=icon("settings", 20), tooltip_text="Settings (Ctrl+,)")
        self.settings_btn.add_css_class("flat")
        self.settings_btn.connect("clicked", lambda *_: self.open_settings())
        header.pack_end(self.settings_btn)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.append(header)
        box.append(self.pages)
        self.toasts.set_child(box)
        self.set_content(self.toasts)

        keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._key)
        self.add_controller(keys)
        self.connect("close-request", self._close)
        if self.find_property("suspended"):       # GTK 4.12+: window is fully hidden
            self.connect("notify::suspended", self._suspended)
        GLib.timeout_add(250, self._tick)
        self._sync_ui()
        self.refresh_thumbnail()
        GLib.idle_add(lambda: self.start_camera() and False)

    # ----------------------------------------------------------------- layout
    def _camera_page(self):
        page = Gtk.Box()
        page.append(self._tools())

        self.finder = Viewfinder()
        self.finder.set_grid(self.settings["grid"])
        over = Gtk.Overlay(child=self.finder, hexpand=True, vexpand=True)

        self.status = Adw.StatusPage(visible=False, icon_name="cam-nocamera")
        retry = Gtk.Button(label="Try again", halign=Gtk.Align.CENTER)
        retry.add_css_class("retry")
        retry.connect("clicked", lambda *_: self.start_camera())
        self.status.set_child(retry)
        over.add_overlay(self.status)

        self.count = Gtk.Label(halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER, visible=False, can_target=False)
        self.count.add_css_class("count")
        over.add_overlay(self.count)

        self.hint = Gtk.Label(halign=Gtk.Align.CENTER, valign=Gtk.Align.START, margin_top=16, visible=False, wrap=True,
                              max_width_chars=60, can_target=False)
        self.hint.add_css_class("hint")
        over.add_overlay(self.hint)

        self.rec_pill = Gtk.Box(spacing=9, halign=Gtk.Align.CENTER, valign=Gtk.Align.START, margin_top=14, visible=False)
        self.rec_pill.add_css_class("pill")
        self.rec_pill.add_css_class("time")
        self.dot = Gtk.Box(valign=Gtk.Align.CENTER)
        self.dot.add_css_class("dot")
        self.rec_time = Gtk.Label(label="00:00")
        self.level = Gtk.LevelBar(valign=Gtk.Align.CENTER, tooltip_text="Microphone level")
        for name in ("low", "high", "full"):
            self.level.remove_offset_value(name)
        for w in (self.dot, self.rec_time, self.level):
            self.rec_pill.append(w)
        over.add_overlay(self.rec_pill)

        bottom = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, valign=Gtk.Align.END, halign=Gtk.Align.CENTER,
                         margin_bottom=16)
        self.panels = Gtk.Stack(vhomogeneous=False, hhomogeneous=False)
        self.panels.add_named(self._filter_panel(), "filter")
        self.panels.add_named(self._adjust_panel(), "adjust")
        self.panel_box = Gtk.Revealer(child=self.panels, transition_type=Gtk.RevealerTransitionType.CROSSFADE,
                                      visible=False)
        bottom.append(self.panel_box)
        zoom = Gtk.Box(halign=Gtk.Align.CENTER)
        zoom.add_css_class("pill")
        for text, tip, step in (("−", "Zoom out", 1 / 1.25), (None, None, None), ("+", "Zoom in", 1.25)):
            if text is None:
                self.zoom_label = Gtk.Button(label="1.0×", tooltip_text="Back to 1×")
                self.zoom_label.add_css_class("value")
                self.zoom_label.connect("clicked", lambda *_: self.zoom_to(1))
                zoom.append(self.zoom_label)
            else:
                b = Gtk.Button(label=text, tooltip_text=tip)
                b.connect("clicked", lambda _b, s=step: self.zoom_to(self.stream.zoom * s))
                zoom.append(b)
        self.zoom_box = zoom
        bottom.append(zoom)
        over.add_overlay(bottom)

        wheel = Gtk.EventControllerScroll(flags=Gtk.EventControllerScrollFlags.VERTICAL)
        wheel.connect("scroll", lambda _c, _dx, dy: self.zoom_to(self.stream.zoom * (0.92 ** dy)) or True)
        self.finder.add_controller(wheel)
        pinch = Gtk.GestureZoom()
        pinch.connect("begin", lambda *_: setattr(self, "_pinch", self.stream.zoom))
        pinch.connect("scale-changed", lambda _g, s: self.zoom_to(self._pinch * s))
        self.finder.add_controller(pinch)
        drag = Gtk.GestureDrag()
        drag.connect("drag-begin", lambda *_: setattr(self, "_pan", self.stream.center))
        drag.connect("drag-update", self._drag)
        self.finder.add_controller(drag)
        page.append(over)
        page.append(self._shutter_rail())
        return page

    def _tools(self):
        rail = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, valign=Gtk.Align.CENTER, margin_start=7,
                       margin_end=7)
        s = self.settings
        self.t_timer = tool("timer", "", "Countdown before the shot (T)")
        self.t_timer.connect("clicked", lambda *_: self._cycle("timer", TIMERS))
        self.t_interval = tool("interval", "", "Time between time lapse pictures")
        self.t_interval.connect("clicked", lambda *_: self._cycle("lapse_interval", INTERVALS))
        self.t_flash = tool("flash", "Flash", "Light up the screen for the photo (F)", True)
        self.t_flash.connect("toggled", lambda b: setattr(self, "flash", b.get_active()))
        self.t_low = tool("lowlight", "Low light", "Combine many frames for a clean photo in the dark. Hold still. (L)", True)
        self.t_low.connect("toggled", lambda b: setattr(self, "low_light", b.get_active()))
        self.t_aspect = tool("aspect", "", "Picture shape (A)")
        self.t_aspect.connect("clicked", lambda *_: self._cycle("aspect", self._shapes()))
        self.t_filter = tool("filter", "Filters", "Filters", True)
        self.t_filter.connect("toggled", lambda b: self._panel("filter", b))
        self.t_adjust = tool("adjust", "Adjust", "Brightness, contrast and colour", True)
        self.t_adjust.connect("toggled", lambda b: self._panel("adjust", b))
        self.t_mirror = tool("mirror", "Mirror", "Mirror the live picture (M)", True)
        self.t_mirror.set_active(s["mirror"])
        self.t_mirror.connect("toggled", lambda b: (s.__setitem__("mirror", b.get_active()), self.apply_mirror()))
        self.t_grid = tool("grid", "Grid", "Show guide lines (G)", True)
        self.t_grid.set_active(s["grid"])
        self.t_grid.connect("toggled", lambda b: (s.__setitem__("grid", b.get_active()), self.finder.set_grid(b.get_active())))
        for t in (self.t_timer, self.t_interval, self.t_flash, self.t_low, self.t_aspect, self.t_filter, self.t_adjust,
                  self.t_mirror, self.t_grid):
            rail.append(t)
        scroll = Gtk.ScrolledWindow(child=rail, hscrollbar_policy=Gtk.PolicyType.NEVER,
                                    vscrollbar_policy=Gtk.PolicyType.EXTERNAL, propagate_natural_width=True)
        scroll.add_css_class("rail")
        return scroll

    def _shutter_rail(self):
        rail = Gtk.CenterBox(orientation=Gtk.Orientation.VERTICAL, width_request=132)
        rail.add_css_class("rail")
        top = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, margin_top=16)
        self.switch_btn = icon_button("switch", "Next camera (C)", self.next_camera)
        self.still_btn = icon_button("still", "Take a photo while recording (P)", self.snap_while_recording)
        top.append(self.switch_btn)
        top.append(self.still_btn)
        rail.set_start_widget(top)

        mid = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16, halign=Gtk.Align.CENTER)
        modes = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self.mode_btns = {}
        for i, (key, name) in enumerate(MODES):
            b = Gtk.ToggleButton(label=name, tooltip_text=f"{name} ({i + 1})", group=self.mode_btns.get("photo"))
            b.add_css_class("mode")
            b.connect("toggled", lambda b, k=key: b.get_active() and self.set_mode(k))
            self.mode_btns[key] = b
            modes.append(b)
        self.mode_btns["photo"].set_active(True)
        self.modes_box = modes
        mid.append(modes)
        core = Gtk.Box(hexpand=True, vexpand=True)
        core.add_css_class("core")
        self.shutter_btn = Gtk.Button(child=core, halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER, vexpand=False,
                                      tooltip_text="Take a photo (Space)")
        self.shutter_btn.add_css_class("shutter")
        self.shutter_btn.connect("clicked", lambda *_: self.shutter())
        hold = Gtk.GestureLongPress(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        hold.connect("pressed", self._held)
        hold.connect("end", lambda *_: self.stop_burst())
        hold.connect("cancel", lambda *_: self.stop_burst())
        self.shutter_btn.add_controller(hold)
        mid.append(self.shutter_btn)
        self.pause_btn = icon_button("pause", "Pause recording (R)", self.toggle_pause)
        mid.append(self.pause_btn)
        rail.set_center_widget(mid)

        self.thumb_pic = Gtk.Image(pixel_size=60)
        self.thumb = Gtk.Button(child=self.thumb_pic, halign=Gtk.Align.CENTER, margin_bottom=18,
                                tooltip_text="Look at your photos and videos (V)")
        self.thumb.add_css_class("thumb")
        self.thumb.set_overflow(Gtk.Overflow.HIDDEN)
        self.thumb.connect("clicked", lambda *_: self.open_viewer())
        rail.set_end_widget(self.thumb)
        return rail

    def _filter_panel(self):
        box = Gtk.Box(spacing=2)
        box.add_css_class("panel")
        first = None
        for name in FILTERS:
            b = Gtk.ToggleButton(label=name, group=first, active=name == "None")
            b.add_css_class("mode")
            b.connect("toggled", lambda b, n=name: b.get_active() and self._filter(n))
            first = first or b
            box.append(b)
        return box

    def _adjust_panel(self):
        grid = Gtk.Grid(column_spacing=12, row_spacing=2)
        grid.add_css_class("panel")
        self.scales = {}
        for i, (key, name, lo, hi, normal) in enumerate((("brightness", "Brightness", -0.4, 0.4, 0.0),
                                                         ("contrast", "Contrast", 0.5, 1.5, 1.0),
                                                         ("saturation", "Colour", 0.0, 2.0, 1.0))):
            scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, lo, hi, 0.02)
            scale.set_size_request(300, -1)
            scale.set_draw_value(False)
            scale.add_mark(normal, Gtk.PositionType.BOTTOM, None)
            scale.set_value(normal)
            scale.connect("value-changed", lambda s, k=key: self._adjusted(k, s.get_value()))
            self.scales[key] = (scale, normal)
            grid.attach(Gtk.Label(label=name, xalign=0), 0, i, 1, 1)
            grid.attach(scale, 1, i, 1, 1)
        reset = Gtk.Button(label="Reset", halign=Gtk.Align.CENTER)
        reset.add_css_class("mode")
        reset.connect("clicked", lambda *_: [s.set_value(n) for s, n in self.scales.values()])
        grid.attach(reset, 0, 3, 2, 1)
        return grid

    # ------------------------------------------------------------- UI helpers
    def toast(self, text):
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(text), timeout=3))

    def _cycle(self, key, values):
        now = self.settings[key]
        self.settings[key] = values[(values.index(now) + 1) % len(values)] if now in values else values[0]
        if key == "aspect":
            self.stream.set_aspect(self.settings["aspect"])
        self._sync_ui()

    def _shapes(self):
        """Skip the shape the camera already has, it would do nothing."""
        native = self.mode.width / self.mode.height if self.mode else 0
        return [k for k, v in ASPECTS.items() if v is None or abs(v - native) > 0.02]

    def _panel(self, name, button):
        other = self.t_adjust if name == "filter" else self.t_filter
        if button.get_active():
            other.set_active(False)
            self.panels.set_visible_child_name(name)
        show = self.t_filter.get_active() or self.t_adjust.get_active()
        self.panel_box.set_visible(show)
        self.panel_box.set_reveal_child(show)

    def _filter(self, name):
        self.stream.set_filter(name)
        self.t_filter.caption.set_label("Filters" if name == "None" else name)

    def _adjusted(self, key, value):
        self.stream.set_adjust(key, value)

    def apply_mirror(self):
        self.stream.set_mirror(self.settings["mirror"], self.settings["save_mirrored"])

    def zoom_to(self, zoom, center=None):
        self.stream.set_zoom(zoom, center)
        self.zoom_label.set_label(f"{self.stream.zoom:.1f}×")

    def _drag(self, _gesture, dx, dy):
        _, _, w, h = self.finder.picture_box()
        if self.stream.zoom > 1 and w and h:
            sign = 1 if self.settings["mirror"] else -1
            self.zoom_to(self.stream.zoom, (self._pan[0] + sign * dx / w / self.stream.zoom,
                                            self._pan[1] - dy / h / self.stream.zoom))

    def _sync_ui(self):
        s, rec = self.settings, self.recorder
        busy = bool(rec) or self.starting or self.finishing
        photo_mode, lapse = self.shot_mode == "photo", self.shot_mode == "lapse"
        self.t_timer.caption.set_label(f"{s['timer']} s" if s["timer"] else "Timer")
        self._mark(self.t_timer, s["timer"])
        gap = s["lapse_interval"]
        self.t_interval.caption.set_label(f"{gap:g} s")
        self.t_aspect.caption.set_label("Full" if s["aspect"] == "full" else s["aspect"])
        self._mark(self.t_aspect, s["aspect"] != "full")
        self.t_interval.set_visible(lapse)
        self.t_flash.set_visible(photo_mode)
        self.t_low.set_visible(photo_mode)
        for w in (self.t_timer, self.t_interval, self.t_aspect, self.t_mirror, self.settings_btn, self.thumb):
            w.set_sensitive(not busy)           # these would change the size or stop the video
        self.modes_box.set_visible(not busy)
        self.switch_btn.set_visible(not busy and len(self.cameras) > 1)
        self.still_btn.set_visible(bool(rec))
        self.pause_btn.set_visible(bool(rec))
        self.rec_pill.set_visible(bool(rec))
        self.level.set_visible(bool(rec and rec.has_sound))
        self.shutter_btn.set_sensitive(self.problem is None and not self.starting and not self.finishing)
        for name, on in (("video", not photo_mode), ("busy", bool(rec)), ("counting", bool(self.count_source))):
            (self.shutter_btn.add_css_class if on else self.shutter_btn.remove_css_class)(name)
        self.shutter_btn.set_tooltip_text("Stop recording (Space)" if rec else "Cancel (Space)" if self.count_source else
                                          "Take a photo (Space). Hold for a burst." if photo_mode else
                                          "Start recording (Space)")
        self.zoom_box.set_visible(self.problem is None)

    @staticmethod
    def _mark(widget, on):
        (widget.add_css_class if on else widget.remove_css_class)("on")

    def set_mode(self, mode):
        if self.recorder or self.starting:
            return
        self.cancel_countdown()
        self.shot_mode = mode
        if hasattr(self, "thumb"):
            self._sync_ui()

    # ----------------------------------------------------------------- camera
    def start_camera(self):
        """Look for cameras and start the preferred one."""
        self._stop_retry()
        cams, reports = list_cameras(with_reports=True)
        self.cameras = self.extra + cams
        if not self.cameras:
            denied = any("permission" in r["problem"] for r in reports)
            raw = any("IPU6" in r["problem"] for r in reports)
            self._camera_problem("permission" if denied else "ipu6" if raw else "none")
            return
        saved = self.settings["camera"]
        self._run(next((c for c in self.cameras if c.key == saved), self.cameras[0]))

    def _run(self, cam):
        self.cam, self.mode = cam, cam.best_mode(self.settings["resolutions"].get(cam.key))
        self.problem = None
        self.status.set_visible(False)
        self.dark_checks = 0
        self.hint.set_visible(False)
        self.stream.start(cam, self.mode)
        self.zoom_to(1)
        self._apply_controls()
        self._sync_ui()

    def use_camera(self, cam):
        self.settings["camera"] = cam.key
        self._run(cam)

    def use_resolution(self, key):
        self.settings["resolutions"] = {**self.settings["resolutions"], self.cam.key: key}
        self._run(self.cam)

    def next_camera(self):
        if len(self.cameras) > 1 and not self.recorder and not self.starting:
            keys = [c.key for c in self.cameras]
            i = keys.index(self.cam.key) if self.cam and self.cam.key in keys else -1
            self.use_camera(self.cameras[(i + 1) % len(keys)])
            self.toast(self.cam.label)

    def _apply_controls(self):
        if self.cam.kind != "v4l2":
            return
        path, saved = self.cam.path, dict(self.settings["controls"].get(self.cam.key) or {})
        zone = GLib.TimeZone.new_local().get_identifier()

        def work():
            controls = Controls(path)
            existing = {c.id: c for c in controls.list()}
            wanted = {POWER_LINE: mains_frequency(zone)}
            for key, value in saved.items():
                if str(key).isdigit() and type(value) is int:
                    wanted[int(key)] = value
            for ctrl_id, value in wanted.items():
                if ctrl_id in existing and existing[ctrl_id].value != value:
                    controls.set(ctrl_id, value)
        in_background(work)

    def remember_control(self, ctrl_id, value):
        saved = self.settings["controls"]
        self.settings["controls"] = {**saved, self.cam.key: {**(saved.get(self.cam.key) or {}), str(ctrl_id): value}}

    def forget_controls(self):
        self.settings["controls"] = {k: v for k, v in self.settings["controls"].items() if k != self.cam.key}
        self._apply_controls()

    def _frame(self, data, w, h):
        self.finder.show_frame(data, w, h)

    def _camera_problem(self, reason):
        self.cancel_countdown()
        self.stop_burst()
        if self.recorder:
            self.stop_recording()              # keep what was filmed so far
        self.problem = reason
        title, text = PROBLEMS[reason]
        if reason == "busy" and self.cam:
            others = users_of(self.cam.path)
            if others:
                text = f"{', '.join(others)} is using it. {text}"
        self.status.set_title(title)
        self.status.set_description(GLib.markup_escape_text(text))
        self.status.set_visible(True)
        self.hint.set_visible(False)
        self.finder.clear()
        self._sync_ui()
        self._stop_retry()
        nodes = video_nodes()
        path = self.cam.path if self.cam else None

        def check():
            changed = video_nodes() != nodes
            freed = reason == "busy" and path and not users_of(path)
            if (changed or freed) and self.pages.get_visible_child_name() == "camera":
                self.retry_source = 0
                self.start_camera()
                return False
            return True
        self.retry_source = GLib.timeout_add_seconds(2, check)

    def _stop_retry(self):
        if self.retry_source:
            GLib.source_remove(self.retry_source)
            self.retry_source = 0

    def _suspended(self, *_):
        """Switch the camera off when the window has been hidden for a moment."""
        hidden = self.get_property("suspended")
        if self.suspend_source:
            GLib.source_remove(self.suspend_source)
            self.suspend_source = 0
        if hidden:
            def off():
                self.suspend_source = 0
                if not self.recorder and not self.starting and not self.count_source:
                    self.stream.stop()
                return False
            self.suspend_source = GLib.timeout_add_seconds(5, off)
        elif not self.stream.running and self.problem is None and self.pages.get_visible_child_name() == "camera":
            self.start_camera()

    def _tick(self):
        rec = self.recorder
        if rec:
            self.rec_time.set_label(clock(rec.seconds))
            error = rec.error()
            if error:
                self.toast(f"Recording stopped: {error}")
                self.stop_recording()
            elif storage.free_space(os.path.dirname(rec.path)) < storage.MIN_FREE:
                self.toast("Recording stopped because the disk is almost full")
                self.stop_recording()
        elif self.stream.running and self.dark_checks < 40:
            self._check_dark()
        return True

    def _check_dark(self):
        """A perfectly even black picture nearly always means a closed shutter."""
        sample = self.stream.latest()
        if not sample:
            return
        self.dark_checks += 1
        if self.dark_checks % 8:
            return
        w, h = self.stream.size
        luma = photo.frame_array(sample)[:w * h:37]
        dark = luma.mean() < 22 and luma.std() < 3
        self.hint.set_label("The picture is black. Is the slider over the lens closed, or the camera key switched off?")
        self.hint.set_visible(bool(dark))
        if dark:
            self.dark_checks = 0               # keep looking until light comes in

    # ----------------------------------------------------------------- photos
    def shutter(self):
        if self.count_source:
            self.cancel_countdown()
        elif self.recorder:
            self.stop_recording()
        elif self.problem is None and not (self.starting or self.finishing or self.shooting or self.burst_source):
            if not self.stream.latest():
                return
            self.countdown(self.take_photo if self.shot_mode == "photo" else self.start_recording)

    def countdown(self, action):
        left = self.settings["timer"]
        if not left:
            action()
            return
        self.count.set_label(str(left))
        self.count.set_visible(True)

        def step():
            nonlocal left
            left -= 1
            if left:
                self.count.set_label(str(left))
                return True
            self.count_source = 0
            self.count.set_visible(False)
            self._sync_ui()
            action()
            return False
        self.count_source = GLib.timeout_add_seconds(1, step)
        self._sync_ui()

    def cancel_countdown(self):
        if self.count_source:
            GLib.source_remove(self.count_source)
            self.count_source = 0
            self.count.set_visible(False)
            self._sync_ui()

    def take_photo(self):
        self.shooting = True
        if not self.flash:
            self._expose()
            return
        light = Gtk.Window(transient_for=self, decorated=False)
        light.add_css_class("whiteout")
        light.fullscreen()
        light.present()

        def fire():                            # give the camera time to adapt to the light
            self._expose(light.destroy)
            return False
        GLib.timeout_add(900, fire)

    def _expose(self, done=lambda: None):
        if self.low_light:
            shots = []

            def collect(sample, _t):
                if len(shots) < photo.LOW_LIGHT_FRAMES:
                    shots.append(sample)
            self.stream.add_consumer(collect)
            deadline = time.monotonic() + 4
            self.toast("Hold still…")

            def wait():
                if len(shots) < photo.LOW_LIGHT_FRAMES and time.monotonic() < deadline:
                    return True
                self.stream.remove_consumer(collect)
                done()
                same = [s for s in shots if s.get_caps().is_equal(shots[0].get_caps())]
                if same:
                    self._store(lambda: photo.low_light(same))
                else:
                    self.shooting = False
                return False
            GLib.timeout_add(30, wait)
            return
        sample = self.stream.latest()
        done()
        if sample:
            self._store(lambda: sample)
        else:
            self.shooting = False

    def _store(self, make_sample):
        self.finder.do_blink()
        self._click()
        folder, fmt = self.settings.photo_dir, self.settings["photo_format"]

        def saved(_path, error):
            self.shooting = False
            if error:
                self.toast(f"The photo could not be saved: {getattr(error, 'strerror', None) or error}")
            self.refresh_thumbnail()
        in_background(lambda: photo.save(make_sample(), folder, fmt), saved)

    def _click(self):
        if self.settings["shutter_sound"] and not self.recorder and os.path.exists(SHUTTER_SOUND):
            if self.sound is None:
                self.sound = Gst.parse_launch(f"filesrc location={SHUTTER_SOUND} ! decodebin ! audioconvert ! "
                                              "audioresample ! autoaudiosink")
            self.sound.set_state(Gst.State.NULL)
            self.sound.set_state(Gst.State.PLAYING)

    def snap_while_recording(self):
        if self.recorder and self.stream.latest() and not self.shooting:
            self.shooting = True
            sample = self.stream.latest()
            self._store(lambda: sample)

    def start_burst(self):
        if self.shot_mode != "photo" or self.problem or self.shooting or self.count_source or self.burst_source:
            return
        taken, last, folder, fmt = 0, None, self.settings.photo_dir, self.settings["photo_format"]
        when, pending = time.time(), []

        def shot():
            nonlocal taken, last
            sample = self.stream.latest()
            pending[:] = [t for t in pending if t.is_alive()]
            if sample and sample is not last and len(pending) < 8:
                last = sample
                taken += 1
                self.finder.do_blink()
                self.count.set_label(str(taken))
                pending.append(in_background(lambda: photo.save(sample, folder, fmt, when),
                                             lambda _p, e: e and self.toast("A photo could not be saved")))
            if taken >= BURST_MAX:
                self.stop_burst()
                return False
            return True
        self._click()
        self.count.set_visible(True)
        shot()
        self.burst_source = GLib.timeout_add(150, shot)

    def stop_burst(self):
        if not self.burst_source:
            return False
        GLib.source_remove(self.burst_source)
        self.burst_source = 0
        self.count.set_visible(False)
        GLib.timeout_add(700, lambda: self.refresh_thumbnail() and False)
        return True

    def _held(self, gesture, _x, _y):
        if self.shot_mode == "photo" and not self.count_source:
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)     # so letting go is not also a click
            self.start_burst()

    # -------------------------------------------------------------- recording
    def start_recording(self):
        s = self.settings
        folder, lapse = s.video_dir, s["lapse_interval"] if self.shot_mode == "lapse" else 0.0
        if storage.free_space(folder) < storage.MIN_FREE * 2:
            self.toast("There is not enough free space to record")
            return
        sample = self.stream.latest()
        if not sample:
            return
        self.starting = True
        self._sync_ui()
        base, caps = self.stream.pipeline.get_base_time(), sample.get_caps()

        def begin():
            path = storage.reserve(folder, "LAPSE" if lapse else "VID", ".mp4")
            try:
                return Recorder(path, caps, s["video_quality"], s["record_sound"], s["microphone"], base, lapse,
                                on_level=self.level.set_value, on_problem=self.toast)
            except Exception:
                os.unlink(path)
                raise

        def ready(rec, error):
            self.starting = False
            if error:
                self.toast(f"Could not start recording: {getattr(error, 'strerror', None) or error}")
            elif self.problem or not self.stream.running or self.closing:
                in_background(rec.finish)
            else:
                self.recorder = rec
                self.stream.add_consumer(rec.push)
                self.inhibit = self.get_application().inhibit(
                    self, Gtk.ApplicationInhibitFlags.IDLE | Gtk.ApplicationInhibitFlags.SUSPEND, "Recording video")
                if s["record_sound"] and not lapse and not rec.has_sound:
                    self.toast("No working microphone, recording without sound")
            self._sync_ui()
        in_background(begin, ready)

    def toggle_pause(self):
        if self.recorder:
            paused = not self.recorder.paused
            self.recorder.set_paused(paused)
            self.pause_btn.get_child().set_from_icon_name("cam-resume" if paused else "cam-pause")
            self.pause_btn.set_tooltip_text("Continue recording (R)" if paused else "Pause recording (R)")
            (self.dot.add_css_class if paused else self.dot.remove_css_class)("paused")

    def stop_recording(self, then=None):
        rec = self.recorder
        if not rec:
            return
        if rec.paused:
            self.toggle_pause()
        self.recorder, self.finishing = None, True
        self.stream.remove_consumer(rec.push)
        if self.inhibit:
            self.get_application().uninhibit(self.inhibit)
        self._sync_ui()

        def finished(path, error):
            self.finishing = False
            self._sync_ui()
            if error:
                self.toast(f"The video could not be finished: {error}")
            elif path:
                text = f"Saved {clock(rec.seconds)} of video"
                self.toast(text + (f". {rec.dropped} frames were skipped" if rec.dropped > 5 else ""))
            else:
                self.toast("Nothing was recorded")
            self.refresh_thumbnail()
            if then:
                then()
        in_background(rec.finish, finished)

    # ----------------------------------------------------------------- viewer
    def refresh_thumbnail(self):
        def show(paths, _error):
            self.thumb.set_visible(bool(paths))
            if paths:
                load_thumbnail(paths[0], self.thumb_pic.set_from_paintable)
        in_background(lambda: storage.captures(self.settings), show)

    def open_viewer(self):
        if self.recorder or self.starting or self.finishing or self.count_source:
            return
        if self.viewer.open():
            self.stream.stop()                 # camera light off while looking at pictures
            self.settings_btn.set_visible(False)
            self.pages.set_visible_child_name("viewer")

    def close_viewer(self):
        self.viewer.close()
        self.settings_btn.set_visible(True)
        self.pages.set_visible_child_name("camera")
        self.refresh_thumbnail()
        self.start_camera()

    def open_settings(self):
        if not self.recorder and not self.starting and self.pages.get_visible_child_name() == "camera":
            Preferences(self).present()

    # --------------------------------------------------------- keys and close
    def _key(self, _ctl, key, _code, state):
        ctrl = bool(state & Gdk.ModifierType.CONTROL_MASK)
        if state & (Gdk.ModifierType.ALT_MASK | Gdk.ModifierType.SUPER_MASK):
            return False
        name = Gdk.keyval_name(Gdk.keyval_to_lower(key))
        if ctrl:
            action = {"comma": self.open_settings, "q": self.close, "w": self.close}.get(name)
            if name == "c" and self.viewer.active:
                action = self.viewer.copy
        elif self.viewer.active:
            action = {"Escape": self.close_viewer, "Left": lambda: self.viewer.move(-1),
                      "Right": lambda: self.viewer.move(1), "Delete": self.viewer.delete,
                      "space": self.viewer.toggle_play}.get(name)
        else:
            action = {
                "space": self.shutter, "p": self.snap_while_recording, "r": self.toggle_pause,
                "t": self.t_timer.activate, "g": self.t_grid.activate, "m": self.t_mirror.activate,
                "a": self.t_aspect.activate, "c": self.next_camera, "v": self.open_viewer,
                "f": self.t_flash.activate, "l": self.t_low.activate,
                "plus": lambda: self.zoom_to(self.stream.zoom * 1.25), "equal": lambda: self.zoom_to(self.stream.zoom * 1.25),
                "minus": lambda: self.zoom_to(self.stream.zoom / 1.25), "0": lambda: self.zoom_to(1),
                "Escape": self.cancel_countdown, "F11": self._fullscreen,
                **{str(i + 1): (lambda k=k: self.mode_btns[k].set_active(True)) for i, (k, _) in enumerate(MODES)},
            }.get(name)
            if name in ("1", "2", "3") and self.recorder:
                action = None
        if not action:
            return False
        action()
        return True

    def _fullscreen(self):
        (self.unfullscreen if self.is_fullscreen() else self.fullscreen)()

    def shut_down(self):
        """Finish the video first, then leave."""
        self.closing = True
        self.cancel_countdown()
        self.stop_burst()
        if self.recorder:
            self.stop_recording(then=self.shut_down)     # comes back here to stop the camera
        elif self.finishing or self.starting:
            GLib.timeout_add(200, lambda: self.shut_down() and False)
        else:
            self._stop_retry()
            self.stream.stop()
            self.destroy()

    def _close(self, *_):
        self.shut_down()
        return True
