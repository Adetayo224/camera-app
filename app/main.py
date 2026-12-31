#!/usr/bin/env python3
"""Camera: a private camera app for the Linux desktop."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import privacy  # noqa: E402

LOCKED = privacy.lock_network()      # must stay first: nothing below can go online
os.umask(0o077)                      # new files are readable by you only

import signal  # noqa: E402

import gi  # noqa: E402

for lib, version in (("Gtk", "4.0"), ("Adw", "1"), ("Gst", "1.0"), ("GstApp", "1.0"), ("GstVideo", "1.0"),
                     ("GdkPixbuf", "2.0"), ("Graphene", "1.0")):
    gi.require_version(lib, version)
from gi.repository import GLib, Gst  # noqa: E402

VERSION = "1.0.0"
APP_ID = "io.github.adetayo224.Camera"
HELP = """usage: camera-app [option]

  (no option)      open the camera
  --report         test the cameras and print what was found
  --demo [PICTURE] use a moving test picture, or a picture file, as the camera
  --version        print the version"""


def run_app(extra):
    from gi.repository import Adw, Gdk, Gtk

    from storage import Settings
    from widgets import CSS
    from window import CameraWindow

    app = Adw.Application(application_id=APP_ID)

    def startup(_app):
        Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        Gtk.IconTheme.get_for_display(Gdk.Display.get_default()).add_search_path(
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "icons"))
        Gtk.Window.set_default_icon_name(APP_ID)
        css = Gtk.CssProvider()
        css.load_from_data(CSS, -1) if Gtk.get_minor_version() < 12 else css.load_from_string(CSS)
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), css,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    def activate(_app):
        win = app.get_active_window() or CameraWindow(app, Settings(), extra)
        win.present()

    def leave():
        for win in app.get_windows():
            if isinstance(win, CameraWindow):
                win.shut_down()
        return True

    app.connect("startup", startup)
    app.connect("activate", activate)
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, leave)
    return app.run([])


def main(argv):
    GLib.set_prgname(APP_ID)
    GLib.set_application_name("Camera")
    option = argv[0] if argv else ""
    if option == "--version":
        print(VERSION)
        return 0
    if option in ("-h", "--help"):
        print(HELP)
        return 0
    if option not in ("", "--report", "--demo"):
        print(HELP, file=sys.stderr)
        return 2
    Gst.init(None)
    # Playing a video probes every video output installed on the system. Some are
    # old and crash (DirectFB) or freeze (GTK 3). We draw the picture ourselves,
    # so none of them is ever needed.
    kinds = Gst.ELEMENT_FACTORY_TYPE_SINK | Gst.ELEMENT_FACTORY_TYPE_MEDIA_VIDEO
    for factory in Gst.ElementFactory.list_get_elements(kinds, Gst.Rank.MARGINAL):
        factory.set_rank(Gst.Rank.NONE)
    if not LOCKED:
        print("camera-app: the kernel network lock is not available on this computer")
    if option == "--report":
        from diagnose import report
        print(report(live=True))
        return 0
    extra = []
    if option == "--demo":
        from devices import Camera, Mode
        modes = [Mode("", 1280, 720, 30, 1), Mode("", 640, 480, 30, 1)]
        if len(argv) > 1:
            extra = [Camera(os.path.abspath(argv[1]), "Demo picture", "demo", "", modes, kind="demo")]
        else:
            extra = [Camera("test", "Demo camera", "demo", "", modes, kind="test")]
    return run_app(extra)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
