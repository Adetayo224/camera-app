"""Turns camera frames into picture files."""
import os

import numpy as np
from gi.repository import GdkPixbuf, GLib, Gst, GstVideo

from storage import reserve

LOW_LIGHT_FRAMES = 16


def frame_array(sample):
    """Copy of the frame's raw I420 bytes."""
    buf = sample.get_buffer()
    ok, info = buf.map(Gst.MapFlags.READ)
    if not ok:
        raise RuntimeError("could not read the camera frame")
    try:
        return np.frombuffer(info.data, dtype=np.uint8).copy()
    finally:
        buf.unmap(info)


def _luma_size(sample):
    info = GstVideo.VideoInfo.new_from_caps(sample.get_caps())
    return info.stride[0] * info.height


def low_light(samples):
    """Average many frames: sensor noise cancels out, then lift the dark areas."""
    total = None
    for s in samples:
        a = frame_array(s).astype(np.uint16)
        total = a if total is None else total + a
    mean = total.astype(np.float32) / len(samples)
    n = _luma_size(samples[0])
    luma = np.clip((mean[:n] - 16) / 219, 0, 1)
    middle = float(np.median(luma))
    if 0.01 < middle < 0.4:
        gamma = max(np.log(0.4) / np.log(middle), 0.55)
        lifted = luma ** gamma
        mean[:n] = lifted * 219 + 16
        # keep colours in step with the added brightness, without exaggerating them
        mean[n:] = 128 + (mean[n:] - 128) * min(1.0 + (1 - gamma) * 0.6, 1.3)
    out = Gst.Buffer.new_wrapped(np.clip(mean + 0.5, 0, 255).astype(np.uint8).tobytes())
    return Gst.Sample.new(out, samples[0].get_caps(), None, None)


def to_pixbuf(sample):
    rgb = GstVideo.video_convert_sample(sample, Gst.Caps.from_string("video/x-raw,format=RGB"),
                                        5 * Gst.SECOND)
    if isinstance(rgb, tuple):
        rgb = rgb[0]
    info = GstVideo.VideoInfo.new_from_caps(rgb.get_caps())
    buf = rgb.get_buffer()
    ok, m = buf.map(Gst.MapFlags.READ)
    if not ok:
        raise RuntimeError("could not read the converted frame")
    try:
        data = GLib.Bytes.new(m.data)
    finally:
        buf.unmap(m)
    return GdkPixbuf.Pixbuf.new_from_bytes(data, GdkPixbuf.Colorspace.RGB, False, 8,
                                           info.width, info.height, info.stride[0])


def save(sample, folder, fmt="jpg", when=None):
    """Write the frame. No location or device details are put in the file."""
    pixbuf = to_pixbuf(sample)
    path = reserve(folder, "IMG", ".png" if fmt == "png" else ".jpg", when)
    try:
        if fmt == "png":
            pixbuf.savev(path, "png", [], [])
        else:
            pixbuf.savev(path, "jpeg", ["quality"], ["95"])
    except GLib.Error:
        os.unlink(path)
        raise
    return path
