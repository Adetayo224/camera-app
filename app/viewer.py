"""Looks through the photos and videos that were taken."""
import os

from gi.repository import Gdk, Gio, GLib, GObject, Gtk, Pango

import storage
from player import Player
from widgets import icon_button, load_thumbnail


class Item(GObject.Object):
    def __init__(self, path):
        super().__init__()
        self.path = path


class Viewer(Gtk.Box):
    def __init__(self, settings, on_back, toast):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.settings, self.on_back, self.toast = settings, on_back, toast
        self.store = Gio.ListStore(item_type=Item)
        self.model = Gtk.SingleSelection(model=self.store, autoselect=True)
        self.model.connect("notify::selected-item", lambda *_: self._show())
        self.active = False

        bar = Gtk.CenterBox()
        bar.add_css_class("viewerbar")
        bar.set_start_widget(icon_button("back", "Back to camera (Esc)", on_back))
        self.name = Gtk.Label(ellipsize=Pango.EllipsizeMode.MIDDLE)
        bar.set_center_widget(self.name)
        actions = Gtk.Box(spacing=8)
        self.copy_btn = icon_button("copy", "Copy picture (Ctrl+C)", self.copy)
        actions.append(self.copy_btn)
        actions.append(icon_button("folder", "Show in folder", self.reveal))
        actions.append(icon_button("trash", "Move to trash (Delete)", self.delete))
        bar.set_end_widget(actions)
        self.append(bar)

        self.picture = Gtk.Picture(content_fit=Gtk.ContentFit.SCALE_DOWN)
        self.video = Player(lambda: self.stack.set_visible_child_name("broken"))
        self.broken = Gtk.Label(label="This file cannot be shown.")
        self.stack = Gtk.Stack(vexpand=True, hexpand=True)
        for w, n in ((self.picture, "photo"), (self.video, "video"), (self.broken, "broken")):
            self.stack.add_named(w, n)
        body = Gtk.Overlay(child=self.stack)
        for name, tip, step, side in (("back", "Newer (Left)", -1, Gtk.Align.START), ("next", "Older (Right)", 1, Gtk.Align.END)):
            b = icon_button(name, tip, lambda s=step: self.move(s))
            b.set_halign(side)
            b.set_margin_start(14)
            b.set_margin_end(14)
            body.add_overlay(b)
        self.append(body)

        factory = Gtk.SignalListItemFactory()
        factory.connect("setup", lambda _f, li: li.set_child(self._cell()))
        factory.connect("bind", self._bind)
        self.strip = Gtk.ListView(model=self.model, factory=factory, orientation=Gtk.Orientation.HORIZONTAL)
        self.strip.add_css_class("strip")
        self.append(Gtk.ScrolledWindow(child=self.strip, vscrollbar_policy=Gtk.PolicyType.NEVER, height_request=88))

    @staticmethod
    def _cell():
        over = Gtk.Overlay(child=Gtk.Image(pixel_size=64), overflow=Gtk.Overflow.HIDDEN)
        over.add_css_class("cell")
        badge = Gtk.Image(icon_name="cam-play", pixel_size=22, halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        over.add_overlay(badge)
        over.badge = badge
        return over

    @staticmethod
    def _bind(_factory, li):
        path, cell = li.get_item().path, li.get_child()
        cell.badge.set_visible(storage.is_video(path))
        cell.path = path
        cell.get_child().clear()
        load_thumbnail(path, lambda tex: cell.path == path and cell.get_child().set_from_paintable(tex))

    # ---------------------------------------------------------------- actions
    def open(self):
        """Returns False when there is nothing to look at."""
        paths = storage.captures(self.settings)
        if not paths:
            return False
        self.active = True
        self.store.splice(0, self.store.get_n_items(), [Item(p) for p in paths])
        self.model.set_selected(0)
        self._show()
        return True

    def close(self):
        self.active = False
        self.video.close()
        self.picture.set_paintable(None)

    def current(self):
        item = self.model.get_selected_item()
        return item.path if item else None

    def _show(self):
        path = self.current()
        if not self.active or not path:
            return
        self.name.set_label(os.path.basename(path))
        self.copy_btn.set_visible(not storage.is_video(path))
        self.video.close()
        self.picture.set_paintable(None)
        if storage.is_video(path):
            self.video.open(path)
            self.stack.set_visible_child_name("video")
            return
        try:
            self.picture.set_paintable(Gdk.Texture.new_from_filename(path))
            self.stack.set_visible_child_name("photo")
        except GLib.Error:
            self.stack.set_visible_child_name("broken")

    def move(self, step):
        i = self.model.get_selected() + step
        if 0 <= i < self.store.get_n_items():
            self.model.set_selected(i)
            self.strip.activate_action("list.scroll-to-item", GLib.Variant("u", i))

    def toggle_play(self):
        self.video.toggle()

    def copy(self):
        tex = self.picture.get_paintable()
        if tex:
            self.get_clipboard().set(tex)
            self.toast("Picture copied")

    def delete(self):
        path = self.current()
        if not path:
            return
        self.video.close()
        try:
            storage.trash(path)
        except GLib.Error as e:
            self.toast(f"Could not move it to the trash: {e.message}")
            return
        self.toast("Moved to trash")
        self.store.remove(self.model.get_selected())
        if not self.store.get_n_items():
            self.on_back()

    def reveal(self):
        """Ask the file manager over D-Bus, so it is not started inside our network lock."""
        uri = Gio.File.new_for_path(self.current()).get_uri()
        Gio.bus_get_sync(Gio.BusType.SESSION).call(
            "org.freedesktop.FileManager1", "/org/freedesktop/FileManager1", "org.freedesktop.FileManager1",
            "ShowItems", GLib.Variant("(ass)", ([uri], "")), None, Gio.DBusCallFlags.NONE, 5000, None, self._revealed)

    def _revealed(self, bus, result):
        try:
            bus.call_finish(result)
        except GLib.Error:
            self.toast(f"Saved in {os.path.dirname(self.current() or '')}")
