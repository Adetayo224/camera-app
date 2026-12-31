"""Small building blocks shared by the windows."""
import collections
import os
import threading
from concurrent.futures import ThreadPoolExecutor

from gi.repository import Gdk, GdkPixbuf, GLib, Graphene, Gst, Gtk

from storage import is_video

CSS = """
window.camera { background: #0d0e10; color: #fff; }
window.camera headerbar { background: #16181b; box-shadow: none; border: none; min-height: 42px; }
.rail { background: #16181b; }
.tool { background: none; border: none; box-shadow: none; border-radius: 12px; padding: 7px 2px 5px 2px;
        min-width: 62px; color: rgba(255,255,255,.78); }
.tool:hover { background: rgba(255,255,255,.08); }
.tool:checked, .tool.on { background: rgba(255,197,61,.18); color: #ffc53d; }
.tool label { font-size: 11px; font-weight: 600; }
.mode { background: none; border: none; box-shadow: none; border-radius: 9px; padding: 4px 12px; min-height: 26px;
        font-weight: 600; font-size: 13px; color: rgba(255,255,255,.66); }
.mode:hover { color: #fff; background: rgba(255,255,255,.06); }
.mode:checked { color: #ffc53d; background: rgba(255,197,61,.14); }
.round { border-radius: 99px; min-width: 46px; min-height: 46px; padding: 0; background: rgba(255,255,255,.10);
         border: none; box-shadow: none; }
.round:hover { background: rgba(255,255,255,.18); }
.shutter { border-radius: 99px; min-width: 76px; min-height: 76px; padding: 0; background: none;
           border: 4px solid #fff; box-shadow: none; }
.shutter .core { border-radius: 99px; margin: 5px; background: #fff; transition: all 160ms ease-out; }
.shutter:hover .core { background: #e4e6ea; }
.shutter:active .core { margin: 9px; }
.shutter.video .core { background: #e5383b; }
.shutter.busy .core { background: #e5383b; border-radius: 9px; margin: 20px; }
.shutter.counting .core { background: #ffc53d; margin: 20px; }
.shutter:disabled { opacity: .35; }
.thumb { border-radius: 14px; min-width: 60px; min-height: 60px; padding: 0; background: rgba(255,255,255,.08);
         border: 2px solid rgba(255,255,255,.28); box-shadow: none; }
.thumb image { border-radius: 12px; }
.strip .cell { border-radius: 10px; }
.pill { background: rgba(13,14,16,.72); border-radius: 99px; padding: 4px 6px; color: #fff; }
.pill button { min-width: 30px; min-height: 30px; padding: 0 6px; border-radius: 99px; background: none; border: none;
               box-shadow: none; color: #fff; font-weight: 700; }
.pill button:hover { background: rgba(255,255,255,.16); }
.pill .value { min-width: 38px; font-weight: 700; font-feature-settings: "tnum"; }
.time { padding: 6px 16px; font-weight: 700; font-size: 16px; font-feature-settings: "tnum"; }
.dot { background: #e5383b; border-radius: 99px; min-width: 11px; min-height: 11px; }
.dot.paused { background: #ffc53d; }
.time levelbar { min-width: 54px; }
.time levelbar trough { min-height: 5px; padding: 0; background: rgba(255,255,255,.2); border: none; border-radius: 9px; }
.time levelbar block { min-height: 5px; border: none; border-radius: 9px; }
.time levelbar block.filled { background: #57d9a3; }
.time levelbar block.empty { background: none; }
.count { font-size: 150px; font-weight: 800; color: #fff; text-shadow: 0 2px 18px rgba(0,0,0,.65); }
.panel { background: rgba(22,24,27,.93); border-radius: 18px; padding: 10px 12px; color: #fff; }
.panel .mode { padding: 4px 11px; }
.panel scale highlight { background: #ffc53d; }
.panel scale label { font-size: 12px; }
.retry { background: #ffc53d; color: #221a05; border-radius: 99px; padding: 8px 22px; font-weight: 700; }
.hint { background: rgba(255,197,61,.95); color: #221a05; border-radius: 12px; padding: 8px 14px; font-weight: 600; }
.whiteout { background: #fff; }
.strip { background: #16181b; padding: 6px; }
.strip row, .strip > row { padding: 3px; border-radius: 12px; background: none; }
.strip row:selected { background: #ffc53d; }
.viewerbar { background: #16181b; padding: 6px 10px; }
.report { font-family: monospace; font-size: 12px; }
"""


def icon(name, size=22):
    img = Gtk.Image.new_from_icon_name(f"cam-{name}")
    img.set_pixel_size(size)
    return img


def icon_button(name, tooltip, callback, css="round", size=22):
    b = Gtk.Button(child=icon(name, size), tooltip_text=tooltip, valign=Gtk.Align.CENTER, halign=Gtk.Align.CENTER)
    b.add_css_class(css)
    b.update_property([Gtk.AccessibleProperty.LABEL], [tooltip])
    b.connect("clicked", lambda *_: callback())
    return b


def tool(name, caption, tooltip, toggle=False):
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
    label = Gtk.Label(label=caption)
    box.append(icon(name))
    box.append(label)
    b = (Gtk.ToggleButton if toggle else Gtk.Button)(child=box, tooltip_text=tooltip)
    b.add_css_class("tool")
    b.caption = label
    return b


def in_background(func, done=None):
    """Run func() in a thread, then done(result, error) on the GTK thread."""
    def work():
        try:
            result, error = func(), None
        except Exception as e:          # noqa: BLE001 - reported to the user by 'done'
            result, error = None, e
            print(f"camera-app: {type(e).__name__}: {e}")
        if done:
            GLib.idle_add(lambda: done(result, error) and False)
    thread = threading.Thread(target=work)
    thread.start()
    return thread


class Viewfinder(Gtk.Widget):
    """Draws the live picture, the grid and the capture blink."""

    def __init__(self):
        super().__init__(hexpand=True, vexpand=True, overflow=Gtk.Overflow.HIDDEN)
        self.texture = None
        self.grid = False
        self.blink = 0.0

    def show_frame(self, data, w, h):
        self.texture = Gdk.MemoryTexture.new(w, h, Gdk.MemoryFormat.B8G8R8A8_PREMULTIPLIED, data, w * 4)
        self.queue_draw()

    def clear(self):
        self.texture = None
        self.queue_draw()

    def set_grid(self, on):
        self.grid = on
        self.queue_draw()

    def picture_box(self):
        W, H = self.get_width(), self.get_height()
        if not self.texture or not W or not H:
            return 0, 0, W, H
        tw, th = self.texture.get_width(), self.texture.get_height()
        s = min(W / tw, H / th)
        return (W - tw * s) / 2, (H - th * s) / 2, tw * s, th * s

    def do_snapshot(self, snap):
        if not self.texture:
            return
        x, y, w, h = self.picture_box()
        snap.append_texture(self.texture, _rect(x, y, w, h))
        if self.grid:
            line = _rgba(1, 1, 1, 0.45)
            for i in (1, 2):
                snap.append_color(line, _rect(x + w * i / 3, y, 1, h))
                snap.append_color(line, _rect(x, y + h * i / 3, w, 1))
        if self.blink > 0:
            snap.append_color(_rgba(0, 0, 0, self.blink), _rect(x, y, w, h))

    def do_blink(self):
        self.blink = 0.85

        def fade():
            self.blink -= 0.17
            self.queue_draw()
            return self.blink > 0
        GLib.timeout_add(25, fade)


def _rect(x, y, w, h):
    return Graphene.Rect().init(x, y, w, h)


def _rgba(r, g, b, a):
    c = Gdk.RGBA()
    c.red, c.green, c.blue, c.alpha = r, g, b, a
    return c


# ----------------------------------------------------------------- thumbnails
_pool = ThreadPoolExecutor(2)
_cache = collections.OrderedDict()


def _square(pix, size):
    w, h = pix.get_width(), pix.get_height()
    side = min(w, h)
    return pix.new_subpixbuf((w - side) // 2, (h - side) // 2, side, side).scale_simple(
        size, size, GdkPixbuf.InterpType.BILINEAR)


def _video_frame(path):
    pipe = Gst.parse_launch("filesrc name=src ! decodebin ! videoconvert ! videoscale ! "
                            "video/x-raw,format=RGB,width=320,pixel-aspect-ratio=1/1 ! appsink name=out sync=false")
    pipe.get_by_name("src").set_property("location", path)
    pipe.set_state(Gst.State.PAUSED)
    try:
        sample = pipe.get_by_name("out").emit("try-pull-preroll", 5 * Gst.SECOND)
        if not sample:
            raise ValueError("this video has no readable picture")
        s, buf = sample.get_caps().get_structure(0), sample.get_buffer()
        w, h = s.get_value("width"), s.get_value("height")
        data = GLib.Bytes.new(buf.extract_dup(0, buf.get_size()))
        return GdkPixbuf.Pixbuf.new_from_bytes(data, GdkPixbuf.Colorspace.RGB, False, 8, w, h, (w * 3 + 3) // 4 * 4)
    finally:
        pipe.set_state(Gst.State.NULL)


def load_thumbnail(path, callback, size=120):
    """callback(texture or None) on the GTK thread."""
    try:
        key = (path, os.stat(path).st_mtime_ns)
    except OSError:
        callback(None)
        return
    if key in _cache:
        _cache.move_to_end(key)
        callback(_cache[key])
        return

    def work():
        try:
            pix = _video_frame(path) if is_video(path) else GdkPixbuf.Pixbuf.new_from_file_at_scale(path, 320, 320, True)
            pix = _square(pix, size)
        except (GLib.Error, ValueError):
            pix = None

        def finish():
            tex = Gdk.Texture.new_for_pixbuf(pix) if pix else None
            _cache[key] = tex
            while len(_cache) > 300:
                _cache.popitem(last=False)
            callback(tex)
            return False
        GLib.idle_add(finish)
    _pool.submit(work)
