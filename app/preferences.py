"""The settings window."""
import os

from gi.repository import Adw, Gdk, Gio, GLib, Gtk

import privacy
import storage
from devices import Controls
from diagnose import report
from recorder import list_microphones
from widgets import in_background


def _switch(settings, key, title, subtitle, changed=None):
    row = Adw.ActionRow(title=title, subtitle=subtitle)
    sw = Gtk.Switch(active=settings[key], valign=Gtk.Align.CENTER)

    def on_change(*_):
        settings[key] = sw.get_active()
        if changed:
            changed()
    sw.connect("notify::active", on_change)
    row.add_suffix(sw)
    row.set_activatable_widget(sw)
    return row


def _combo(title, subtitle, options, current, changed):
    """options: [(value, label)]"""
    values = [v for v, _ in options]
    row = Adw.ComboRow(title=title, subtitle=subtitle, model=Gtk.StringList.new([n for _, n in options]))
    row.set_selected(values.index(current) if current in values else 0)
    row.connect("notify::selected", lambda r, _p: changed(values[r.get_selected()]))
    return row


class Preferences(Adw.PreferencesWindow):
    def __init__(self, win):
        super().__init__(transient_for=win, modal=True, title="Settings", default_width=640, default_height=640,
                         search_enabled=False)
        self.win, self.settings = win, win.settings
        self._controls_group = None
        self._saving_page()
        self._camera_page()
        self._privacy_page()

    # ----------------------------------------------------------------- saving
    def _saving_page(self):
        s = self.settings
        page = Adw.PreferencesPage(title="Saving", icon_name="folder-symbolic")
        folders = Adw.PreferencesGroup(title="Folders", description="Photos and videos are stored here, on this computer.")
        folders.add(self._folder_row("Photos", "photo_dir", storage.default_photo_dir))
        folders.add(self._folder_row("Videos", "video_dir", storage.default_video_dir))
        page.add(folders)

        photos = Adw.PreferencesGroup(title="Photos")
        photos.add(_combo("File type", "PNG keeps every detail but makes bigger files", [("jpg", "JPEG"), ("png", "PNG")],
                          s["photo_format"], lambda v: s.__setitem__("photo_format", v)))
        photos.add(_switch(s, "shutter_sound", "Shutter sound", "Play a click when a photo is taken"))
        photos.add(_switch(s, "save_mirrored", "Save mirrored", "Save selfies the way you see them on screen",
                           self.win.apply_mirror))
        page.add(photos)

        video = Adw.PreferencesGroup(title="Video")
        video.add(_combo("Quality", "Higher quality uses more space",
                         [("high", "High"), ("medium", "Medium"), ("small", "Small files")],
                         s["video_quality"], lambda v: s.__setitem__("video_quality", v)))
        video.add(_switch(s, "record_sound", "Record sound", "Use the microphone while recording video"))
        page.add(video)
        self.add(page)

        def add_mics(mics, _error):
            options = [("", "System default")] + (mics or [])
            video.add(_combo("Microphone", "", options, s["microphone"], lambda v: s.__setitem__("microphone", v)))
        in_background(list_microphones, add_mics)

    def _folder_row(self, title, key, default):
        row = Adw.ActionRow(title=title, subtitle=GLib.markup_escape_text(self.settings[key] or default()),
                            subtitle_selectable=True)
        reset = Gtk.Button(icon_name="edit-undo-symbolic", tooltip_text="Use the default folder",
                           valign=Gtk.Align.CENTER, visible=bool(self.settings[key]))
        change = Gtk.Button(label="Change", valign=Gtk.Align.CENTER)
        for b in (reset, change):
            row.add_suffix(b)

        def use(path):
            self.settings[key] = path
            row.set_subtitle(GLib.markup_escape_text(path or default()))
            reset.set_visible(bool(path))
            self.win.refresh_thumbnail()

        def choose(*_):
            dialog = Gtk.FileChooserNative(title=f"Folder for {title.lower()}", transient_for=self, modal=True,
                                           action=Gtk.FileChooserAction.SELECT_FOLDER)
            start = self.settings[key] or default()
            if os.path.isdir(start):
                dialog.set_current_folder(Gio.File.new_for_path(start))

            def done(d, response):
                self._dialog = None
                file = d.get_file() if response == Gtk.ResponseType.ACCEPT else None
                path = file.get_path() if file else None
                if path and storage.is_remote(path):
                    self.add_toast(Adw.Toast(title="That is a network folder. Choose one on this computer."))
                elif path and os.access(path, os.W_OK | os.X_OK):
                    use(path)
                elif file:
                    self.add_toast(Adw.Toast(title="That folder cannot be written to. Choose another one."))
            dialog.connect("response", done)
            self._dialog = dialog          # keep it alive while it is open
            dialog.show()
        change.connect("clicked", choose)
        reset.connect("clicked", lambda *_: use(""))
        return row

    # ----------------------------------------------------------------- camera
    def _camera_page(self):
        self.cam_page = Adw.PreferencesPage(title="Camera", icon_name="camera-photo-symbolic")
        self.add(self.cam_page)
        group = Adw.PreferencesGroup(title="Camera")
        self.cam_page.add(group)
        cams, cam = self.win.cameras, self.win.cam
        if not cam:
            group.set_description("No camera is working right now.")
        else:
            by_key = {c.key: c for c in cams}
            group.add(_combo("Device", "", [(c.key, c.label) for c in cams], cam.key,
                             lambda k: (self.win.use_camera(by_key[k]), self._rebuild_camera_page())))
            group.add(_combo("Picture size", "Smoother is often better than bigger", [(m.key, m.label) for m in cam.modes],
                             self.win.mode.key, self.win.use_resolution))
            if cam.kind == "v4l2":
                self._driver_controls(cam)
        help_group = Adw.PreferencesGroup(title="Problems with the picture?")
        row = Adw.ActionRow(title="Camera report", subtitle="Technical details about your cameras. Nothing is sent anywhere.")
        copy = Gtk.Button(label="Copy", valign=Gtk.Align.CENTER)

        def copied(text, error):
            if text:
                Gdk.Display.get_default().get_clipboard().set(text)
            self.add_toast(Adw.Toast(title="Report copied" if text else f"Could not make the report: {error}"))
        copy.connect("clicked", lambda *_: in_background(report, copied))
        row.add_suffix(copy)
        help_group.add(row)
        self.cam_page.add(help_group)

    def _rebuild_camera_page(self):
        def rebuild():
            self.remove(self.cam_page)
            self._camera_page()
            self.set_visible_page(self.cam_page)
            return False
        GLib.idle_add(rebuild)

    def _driver_controls(self, cam):
        controls = Controls(cam.path)
        items = controls.list()
        if not items:
            return
        group = Adw.PreferencesGroup(title="Camera hardware",
                                     description="These are kept inside the camera and affect every app.")
        reset = Gtk.Button(label="Factory reset", valign=Gtk.Align.CENTER, tooltip_text="Undo changes made by any app")

        def do_reset(*_):
            controls.reset()
            self.win.forget_controls()
            self._rebuild_camera_page()
        reset.connect("clicked", do_reset)
        group.set_header_suffix(reset)
        rows = {}

        def write(c, value):
            controls.set(c.id, value)
            self.win.remember_control(c.id, int(value))
            for fresh in controls.list():      # switching 'auto' off unlocks the manual slider
                if fresh.id in rows:
                    rows[fresh.id].set_sensitive(not fresh.inactive)
        for c in items:
            if c.type == "menu":
                if len(c.menu) < 2:
                    continue
                row = _combo(c.name, "", list(c.menu.items()), c.value, lambda v, c=c: write(c, v))
            else:
                row = Adw.ActionRow(title=GLib.markup_escape_text(c.name))
                if c.type == "bool":
                    w = Gtk.Switch(active=bool(c.value), valign=Gtk.Align.CENTER)
                    w.connect("notify::active", lambda sw, _p, c=c: write(c, sw.get_active()))
                    row.set_activatable_widget(w)
                else:
                    if c.min >= c.max:
                        continue
                    w = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, c.min, c.max, c.step)
                    w.set_size_request(240, -1)
                    w.set_draw_value(True)
                    w.set_value_pos(Gtk.PositionType.LEFT)
                    w.set_digits(0)
                    w.set_value(c.value)
                    w.connect("value-changed", lambda sc, c=c: write(c, round(sc.get_value())))
                row.add_suffix(w)
            row.set_sensitive(not c.inactive)
            rows[c.id] = row
            group.add(row)
        self.cam_page.add(group)

    # ---------------------------------------------------------------- privacy
    def _privacy_page(self):
        page = Adw.PreferencesPage(title="Privacy", icon_name="security-high-symbolic")
        locked = privacy.is_locked()
        group = Adw.PreferencesGroup(title="Everything stays on this computer")
        for title, text in (
            ("Internet access: " + ("blocked by the Linux kernel" if locked else "not used"),
             "This app cannot open an internet connection, even by mistake." if locked else
             "The kernel lock is not available on this computer, but the app has no code that goes online."),
            ("Camera light", "The camera is on only while the live picture is open. The microphone is on only while recording video."),
            ("Your files", "New photos and videos can only be opened by your own user account."),
            ("Hidden information", "No location, name or device details are written into photos."),
        ):
            group.add(Adw.ActionRow(title=title, subtitle=text))
        page.add(group)
        self.add(page)
