"""A plain text report about the cameras, for finding out why one misbehaves."""
import os
import platform
import subprocess

from devices import Controls, list_cameras, users_of


def _os_name():
    try:
        with open("/etc/os-release", encoding="utf-8") as f:
            for line in f:
                if line.startswith("PRETTY_NAME="):
                    return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return platform.system()


def _lsmod():
    try:
        with open("/proc/modules", encoding="utf-8") as f:
            names = [line.split()[0] for line in f]
    except OSError:
        return "unknown"
    wanted = [n for n in names if n.startswith(("uvc", "intel_ipu", "v4l2loop", "ov", "hm", "ivsc", "usbio"))]
    return ", ".join(sorted(wanted)) or "none"


def _pictures(cam):
    """Open the camera briefly and look at what it really delivers."""
    import time

    from gi.repository import GLib

    from camera import CameraStream
    from photo import frame_array
    errors, frames = [], []
    stream = CameraStream(lambda *_: frames.append(time.monotonic()), errors.append)
    mode = cam.best_mode()
    stream.start(cam, mode)
    ctx, end = GLib.MainContext.default(), time.monotonic() + 5
    while time.monotonic() < end and not errors:
        ctx.iteration(False)
        time.sleep(0.002)
    sample = stream.latest()
    luma = frame_array(sample)[:mode.width * mode.height] if sample else None
    stream.stop()
    if errors:
        return f"FAILED ({errors[0]})"
    if luma is None:
        return "NO PICTURE arrived in 5 seconds"
    later = [t for t in frames if t > frames[0] + 1] if frames else []
    speed = (len(later) - 1) / (later[-1] - later[0]) if len(later) > 2 else 0
    text = f"{mode.label}: measured {speed:.0f} per second, brightness {luma.mean():.0f} of 255, detail {luma.std():.0f}"
    if luma.std() < 3:
        text += "  <-- blank picture: shutter closed, wrong camera or driver problem"
    return text


def report(live=False):
    lines = ["Camera report", "=============", f"System   {_os_name()}, kernel {platform.release()}"]
    try:
        with open("/sys/class/dmi/id/product_name", encoding="utf-8") as f:
            lines.append(f"Computer {f.read().strip()}")
    except OSError:
        pass
    lines += [f"Session  {os.environ.get('XDG_SESSION_TYPE', 'unknown')}", f"Modules  {_lsmod()}"]
    try:
        usb = subprocess.run(["lsusb"], capture_output=True, text=True, timeout=5).stdout.splitlines()
        lines += [f"USB      {u}" for u in usb if any(w in u.lower() for w in ("cam", "imag", "video"))]
    except (OSError, subprocess.SubprocessError):
        pass
    cams, nodes = list_cameras(with_reports=True)
    if not nodes:
        lines += ["", "No /dev/video devices exist: the kernel has not found any camera."]
    for n in nodes:
        lines += ["", f"{n['path']}  {n['name']}  driver: {n['driver'] or '?'}"]
        if n["problem"]:
            lines.append(f"  skipped: {n['problem']}")
        for fourcc, sizes in n["formats"][:8]:
            lines.append(f"  {fourcc.strip()}: " + ", ".join(f"{w}x{h}" for w, h in sizes[:12]))
        busy = users_of(n["path"])
        if busy:
            lines.append(f"  in use by: {', '.join(busy)}")
    for i, cam in enumerate(cams):
        lines += ["", f"{'Chosen' if i == 0 else 'Other'} camera: {cam.label} ({cam.path})"]
        if cam.kind == "v4l2":
            changed = [f"{c.name} is {c.value}, factory {c.default}"
                       for c in Controls(cam.path).list() if c.value != c.default]
            if changed:
                lines.append("  changed settings: " + "; ".join(changed))
        if live:
            lines.append("  live test: " + _pictures(cam))
    return "\n".join(lines)
