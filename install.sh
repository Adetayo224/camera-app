#!/usr/bin/env bash
# Install the camera for the current user (Ubuntu 24.04 or newer, Debian 13 and similar).
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_ID=io.github.adetayo224.Camera
DEST="${HOME:?}/.local/share/camera-app"
BIN="${HOME:?}/.local/bin/camera-app"
APPS="${HOME:?}/.local/share/applications"
ICONS="${HOME:?}/.local/share/icons/hicolor/scalable/apps"
MARK="# hidden by camera-app"
PKGS=(python3 python3-gi python3-gi-cairo python3-numpy gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-gdkpixbuf-2.0
      gir1.2-graphene-1.0 gir1.2-gstreamer-1.0 gir1.2-gst-plugins-base-1.0 gstreamer1.0-plugins-base
      gstreamer1.0-plugins-good gstreamer1.0-plugins-bad gstreamer1.0-plugins-ugly gstreamer1.0-libav
      gstreamer1.0-pulseaudio librsvg2-common sound-theme-freedesktop usbutils)

step() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }

if [ "$(id -u)" -eq 0 ]; then
    echo "Run this as your normal user, without sudo. It asks for your password only if packages are missing." >&2
    exit 1
fi

step "Checking system packages"
missing=()
for p in "${PKGS[@]}"; do
    dpkg-query -W -f='${Status}' "$p" 2>/dev/null | grep -q "install ok installed" || missing+=("$p")
done
if [ ${#missing[@]} -gt 0 ]; then
    echo "Installing: ${missing[*]}"
    sudo apt-get update
    sudo apt-get install -y "${missing[@]}"
else
    echo "Everything is already installed."
fi

step "Installing the app"
mkdir -p "$DEST" "$(dirname "$BIN")" "$APPS" "$ICONS"
rm -rf "${HOME:?}/.local/share/camera-app/app"
cp -r "$SRC/app" "$DEST/app"
install -m 755 "$SRC/uninstall.sh" "$DEST/uninstall.sh"
install -m 755 "$SRC/camera-app" "$BIN"
install -m 644 "$SRC/data/$APP_ID.svg" "$ICONS/$APP_ID.svg"
cat > "$APPS/$APP_ID.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Camera
GenericName=Camera
Comment=Take photos and record videos, privately
Exec="$BIN"
Icon=$APP_ID
Terminal=false
Categories=AudioVideo;Video;Recorder;GTK;
Keywords=camera;webcam;photo;picture;video;record;selfie;
StartupNotify=true
StartupWMClass=$APP_ID
EOF
update-desktop-database "$APPS" 2>/dev/null || true
gtk-update-icon-cache -q -t "$HOME/.local/share/icons/hicolor" 2>/dev/null || true

# Offer to hide other camera apps from the menu. They stay installed.
for id in org.gnome.Snapshot org.gnome.Cheese; do
    old="/usr/share/applications/$id.desktop"
    if [ -f "$old" ] && [ ! -e "$APPS/$id.desktop" ] && [ -t 0 ]; then
        name="$(sed -n 's/^Name=//p' "$old" | head -n 1)"
        read -r -p "Hide the old app \"$name\" from your menu so this one takes its place? [y/N] " answer
        if [[ "$answer" =~ ^[Yy] ]]; then
            printf '%s\n[Desktop Entry]\nType=Application\nName=%s\nExec=true\nNoDisplay=true\n' "$MARK" "$name" \
                > "$APPS/$id.desktop"
        fi
    fi
done

step "Looking for your camera"
"$BIN" --report || true

step "Done. Open Camera from your apps menu, or run: $BIN"
