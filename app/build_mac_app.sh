#!/bin/bash
# Build "Crypto Buys.app" - a double-clickable Mac app for the buyer UI.
#
# Usage:  app/build_mac_app.sh [install-dir]      (default: ~/Applications)
#
# The app is a thin launcher: it runs app/buy_app.py from this repo with the
# repo's .venv, so code changes take effect without rebuilding. Rebuild only if
# you move the repo.
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
DEST_DIR="${1:-$HOME/Applications}"
APP="$DEST_DIR/Crypto Buys.app"
PY="$REPO/.venv/bin/python"

[ -x "$PY" ] || { echo "Missing $PY - create the venv first (see README)"; exit 1; }

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

echo "Rendering icon..."
ICONSET="$WORK/AppIcon.iconset"
mkdir -p "$ICONSET"
"$PY" - "$REPO/app/assets/icon.svg" "$ICONSET" "$REPO/app/assets/icon.png" <<'EOF'
import sys, tkinter as tk
svg_path, iconset, window_png = sys.argv[1:4]
root = tk.Tk(); root.withdraw()
svg = open(svg_path).read()
def render(px, path):
    tk.PhotoImage(data=svg, format=f"svg -scale {px / 1024}").write(path, format="png")
for size in (16, 32, 128, 256, 512):
    render(size, f"{iconset}/icon_{size}x{size}.png")
    render(size * 2, f"{iconset}/icon_{size}x{size}@2x.png")
render(256, window_png)
root.destroy()
EOF
iconutil -c icns "$ICONSET" -o "$WORK/AppIcon.icns"

echo "Building $APP ..."
mkdir -p "$DEST_DIR"
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp "$WORK/AppIcon.icns" "$APP/Contents/Resources/AppIcon.icns"

cat > "$APP/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>Crypto Buys</string>
  <key>CFBundleDisplayName</key><string>Crypto Buys</string>
  <key>CFBundleIdentifier</key><string>local.crypto-buys</string>
  <key>CFBundleVersion</key><string>1.0</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleExecutable</key><string>launcher</string>
  <key>CFBundleIconFile</key><string>AppIcon</string>
  <key>LSMinimumSystemVersion</key><string>12.0</string>
  <key>NSHighResolutionCapable</key><true/>
</dict>
</plist>
EOF

LOG="$HOME/Library/Logs/CryptoBuys.log"
cat > "$APP/Contents/MacOS/launcher" <<EOF
#!/bin/bash
cd "$REPO" || exit 1
exec "$PY" "$REPO/app/buy_app.py" >>"$LOG" 2>&1
EOF
chmod +x "$APP/Contents/MacOS/launcher"

# Refresh Finder/Dock icon caches for the new bundle
touch "$APP"
/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -f "$APP" >/dev/null 2>&1 || true

echo "Done: $APP"
echo "Open it from Finder (or Spotlight: 'Crypto Buys') and drag it to the Dock to keep it there."
