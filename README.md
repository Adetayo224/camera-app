<div align="center">

<img src="docs/icon.png" width="96" alt="Camera icon">

# Camera

**A private camera app for the Linux desktop. Photos, video and time lapse, with nothing ever leaving your computer.**

<a href="https://www.youtube.com/watch?v=mdQY2BEgvSM"><img src="docs/youtube-preview.jpg" width="760" alt="Watch the camera app demo on YouTube"></a>

**[Watch the demo on YouTube (1 minute)](https://www.youtube.com/watch?v=mdQY2BEgvSM)** · [Transcript](docs/transcript.md)

Filmed on a real laptop with this app.

</div>

---

## Features

| | |
|---|---|
| **Photos** | JPEG or PNG at full camera quality, countdown of 3, 5 or 10 seconds, hold the shutter for a burst |
| **Video** | MP4 with sound, pause and continue, take photos while recording, microphone level |
| **Time lapse** | One picture every 0.5 to 60 seconds, joined into a smooth video |
| **Low light** | Combines 16 frames into one clean photo when the room is dark |
| **Flash** | Lights up the whole screen for the photo |
| **Live look** | 8 filters, brightness, contrast, colour, zoom up to 5×, mirror, guide lines |
| **Shapes** | Full, 16:9, 4:3 and square |
| **Gallery** | Look through everything you took, play videos, copy, show in folder, move to trash |
| **Camera repair tools** | Hardware settings, factory reset, and a plain report of what is wrong |

<p align="center">
<img src="docs/screenshots/photo.png" width="49%" alt="Taking a photo with guide lines">
<img src="docs/screenshots/video.png" width="49%" alt="Recording a video">
<img src="docs/screenshots/filters.png" width="49%" alt="Choosing a filter while recording">
<img src="docs/screenshots/viewer.png" width="49%" alt="Looking at a photo in the gallery">
</p>

## Where your files go

| | Default folder |
|---|---|
| Photos | `~/Pictures/Camera` |
| Videos and time lapses | `~/Videos/Camera` |

Change either one in **Settings, Saving**. Existing files are never overwritten.

## Privacy

This is the main reason the app exists, so it is enforced and not just promised:

* **No internet, enforced by the Linux kernel.** Before anything else loads, the app installs a seccomp filter that makes the kernel refuse every internet connection it could try to open. The lock cannot be removed while the app runs. See [`app/privacy.py`](app/privacy.py).
* **No accounts, no analytics, no update checks.** There is no network code in the project.
* **Private files.** New photos and videos are readable only by your own user account.
* **No hidden information.** Photos contain no location, name or device details. Videos contain only the time they were made and the name of the encoder.
* **Camera off when not needed.** It switches off while you look at the gallery and when you close the app. The microphone is on only while you record video.
* **Network folders are refused** as a place to save.

One thing no app can control: if you choose a folder that another program syncs (Dropbox, for example), that program will upload the files.

Check it yourself while the app is open. This prints nothing, because there are no connections:

```bash
sudo ss -tunp | grep "$(pgrep -f camera-app/app/main.py)"
```

## Install

Needs Ubuntu 24.04 or newer, Debian 13, or a distro based on them (Linux Mint 22, Zorin OS 18, Pop!_OS 24.04).

```bash
git clone https://github.com/Adetayo224/camera-app.git
cd camera-app
bash install.sh
```

The installer adds missing system packages (it asks for your password), adds **Camera** to your apps menu, offers to hide the old camera app, and tests your camera. Installing the packages is the only step that uses the internet.

To remove it, run `~/.local/share/camera-app/uninstall.sh`. Your photos and videos stay. Add `--settings` to delete the settings as well.

## Keyboard

| Key | Action | Key | Action |
|---|---|---|---|
| `Space` | Take photo, start or stop video | `R` | Pause or continue recording |
| `1` `2` `3` | Photo, video, time lapse | `P` | Photo while recording |
| `T` | Countdown | `F` | Flash |
| `L` | Low light | `A` | Picture shape |
| `G` | Guide lines | `M` | Mirror |
| `+` `-` `0` | Zoom | `C` | Next camera |
| `V` | Gallery | `Ctrl` `,` | Settings |
| `F11` | Full screen | `Ctrl` `Q` | Quit |

You can also zoom with the mouse wheel or a pinch, and drag the picture to move around.

## When the picture is bad or missing

Start with the report. It tests every camera for a few seconds and prints what it finds:

```bash
~/.local/bin/camera-app --report
```

| What you see | Usual cause | What to do |
|---|---|---|
| Grey, dark or flashing picture | Another app picked the infrared face login sensor | This app always prefers the colour camera. Press `C` to switch |
| Slow, choppy picture | An uncompressed format was used | This app picks the fast format by itself. Try a smaller size in Settings |
| Flicker or moving bands | Wrong mains frequency for your lamps | Set from your time zone. Change it under Settings, Camera, Power Line Frequency |
| Strange colours, too bright or too dark | Some app changed settings inside the camera | Settings, Camera, **Factory reset** |
| Completely black | Lens slider closed, or camera key switched off | Open the slider or press the camera key |
| Camera in use | Another app holds it | The app names it. Close that app |
| "needs a driver" | Intel IPU6 camera | See below |

### Intel IPU6 cameras

Some laptops from 2021 onwards have an Intel IPU6 camera instead of a normal USB one. Linux needs extra Intel packages before **any** app can use it, and they depend on your model and kernel. Follow the [Ubuntu guide for Intel MIPI cameras](https://wiki.ubuntu.com/IntelMIPICamera). When it is set up, this app finds the camera by itself.

## For developers

Python, GTK 4, libadwaita and GStreamer. No build step.

```
app/privacy.py      kernel network lock
app/devices.py      finds cameras, reads and writes driver settings (V4L2)
app/camera.py       live picture, zoom, filters
app/recorder.py     video, sound, pause, time lapse
app/photo.py        saving photos, low light
app/player.py       video playback
app/window.py       the main window
app/viewer.py       gallery
app/preferences.py  settings window
app/diagnose.py     the camera report
```

```bash
/usr/bin/python3 app/main.py --demo              # run without a camera
sudo apt install ffmpeg                          # the tests use ffprobe
/usr/bin/python3 -m unittest discover -s tests   # run the tests
```

## Licence

[MIT](LICENSE)
