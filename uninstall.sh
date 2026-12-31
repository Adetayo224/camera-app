#!/usr/bin/env bash
# Remove the camera app. Your photos and videos are never touched.
set -euo pipefail

rm -rf "${HOME:?}/.local/share/camera-app"
rm -f "${HOME:?}/.local/bin/camera-app"
rm -f "${HOME:?}/.local/share/applications/io.github.adetayo224.Camera.desktop"
rm -f "${HOME:?}/.local/share/icons/hicolor/scalable/apps/io.github.adetayo224.Camera.svg"
for id in org.gnome.Snapshot org.gnome.Cheese; do      # bring hidden camera apps back
    entry="${HOME:?}/.local/share/applications/${id:?}.desktop"
    if grep -qs "^# hidden by camera-app" "$entry"; then
        rm -f "${HOME:?}/.local/share/applications/${id:?}.desktop"
    fi
done
if [ "${1:-}" = "--settings" ]; then
    rm -rf "${HOME:?}/.config/camera-app"
fi
update-desktop-database "$HOME/.local/share/applications" 2>/dev/null || true
echo "Camera removed. Your photos and videos are still in their folders."
