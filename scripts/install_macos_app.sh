#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

APP_DEST="${APP_DEST:-/Applications/Turing Screen.app}"
BIND_HOST="${BIND_HOST:-0.0.0.0}"
WEB_PORT="${WEB_PORT:-8765}"
MAX_LOG_BYTES="${MAX_LOG_BYTES:-500000}"
BUNDLE_ID="com.turing.screen.launcher"

PYTHON_BIN="$REPO_ROOT/.venv/bin/python"
SWIFT_SRC="$REPO_ROOT/deploy/macos/TuringScreenApp.swift"

if [[ ! -x "$PYTHON_BIN" ]]; then
  echo "ERROR: Missing virtual environment Python at $PYTHON_BIN" >&2
  exit 1
fi
if [[ ! -f "$SWIFT_SRC" ]]; then
  echo "ERROR: Missing Swift launcher source at $SWIFT_SRC" >&2
  exit 1
fi
for tool in /usr/bin/swiftc /usr/bin/iconutil /usr/bin/codesign; do
  if [[ ! -x "$tool" ]]; then
    echo "ERROR: Missing required macOS tool: $tool" >&2
    exit 1
  fi
done

WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/turing-app-build.XXXXXX")"
cleanup() {
  rm -rf "$WORK_DIR"
}
trap cleanup EXIT

STAGING_APP="$WORK_DIR/Turing Screen.app"
CONTENTS_DIR="$STAGING_APP/Contents"
MACOS_DIR="$CONTENTS_DIR/MacOS"
RESOURCES_DIR="$CONTENTS_DIR/Resources"
ICONSET_DIR="$WORK_DIR/AppIcon.iconset"

mkdir -p "$MACOS_DIR" "$RESOURCES_DIR" "$ICONSET_DIR"

echo "[1/4] Generating AppIcon.icns..."
"$PYTHON_BIN" - "$ICONSET_DIR" <<'PYEOF'
import sys
from pathlib import Path
from PIL import Image, ImageDraw

iconset = Path(sys.argv[1])
size = 1024
img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
draw = ImageDraw.Draw(img)

# Rounded squircle chassis
draw.rounded_rectangle((48, 48, size - 48, size - 48), radius=210, fill="#0D111C", outline="#26324E", width=16)

# Inner bezel & 3.5-inch screen silhouette (480x320 aspect)
sx0, sy0, sx1, sy1 = 156, 250, size - 156, size - 250
draw.rounded_rectangle((sx0 - 18, sy0 - 18, sx1 + 18, sy1 + 18), radius=46, fill="#151B2B", outline="#334155", width=8)
draw.rounded_rectangle((sx0, sy0, sx1, sy1), radius=28, fill="#0F172A")

# Top cyan accent bar & two sleek dashboard cards
draw.rounded_rectangle((sx0 + 26, sy0 + 26, sx1 - 26, sy0 + 44), radius=9, fill="#38BDF8")
draw.rounded_rectangle((sx0 + 26, sy0 + 68, 560, sy1 - 92), radius=22, fill="#151B2B", outline="#26324E", width=5)
draw.rounded_rectangle((584, sy0 + 68, sx1 - 26, sy1 - 92), radius=22, fill="#151B2B", outline="#38BDF8", width=5)

# Big minimal clock bars on left card
draw.rounded_rectangle((sx0 + 64, sy0 + 118, 336, sy0 + 258), radius=18, fill="#F8FAFC")
draw.rounded_rectangle((366, sy0 + 118, 522, sy0 + 258), radius=18, fill="#38BDF8")

# Weather / metric bars on right card
draw.rounded_rectangle((616, sy0 + 106, sx1 - 58, sy0 + 148), radius=14, fill="#F8FAFC")
draw.rounded_rectangle((616, sy0 + 178, sx1 - 94, sy0 + 206), radius=10, fill="#94A3B8")
draw.rounded_rectangle((616, sy0 + 228, sx1 - 74, sy0 + 256), radius=10, fill="#34D399")

# Bottom environment bar
draw.rounded_rectangle((sx0 + 26, sy1 - 68, sx1 - 26, sy1 - 24), radius=14, fill="#1E293B")
draw.rounded_rectangle((sx0 + 48, sy1 - 54, sx0 + 210, sy1 - 38), radius=8, fill="#38BDF8")
draw.rounded_rectangle((sx0 + 240, sy1 - 54, sx1 - 48, sy1 - 38), radius=8, fill="#34D399")

specs = [
    ("icon_16x16.png", 16),
    ("icon_16x16@2x.png", 32),
    ("icon_32x32.png", 32),
    ("icon_32x32@2x.png", 64),
    ("icon_128x128.png", 128),
    ("icon_128x128@2x.png", 256),
    ("icon_256x256.png", 256),
    ("icon_256x256@2x.png", 512),
    ("icon_512x512.png", 512),
    ("icon_512x512@2x.png", 1024),
]
for name, dim in specs:
    img.resize((dim, dim), Image.Resampling.LANCZOS).save(iconset / name)
PYEOF
/usr/bin/iconutil -c icns "$ICONSET_DIR" -o "$RESOURCES_DIR/AppIcon.icns"

echo "[2/4] Compiling TuringScreenApp.swift..."
/usr/bin/swiftc -O -framework Cocoa "$SWIFT_SRC" -o "$MACOS_DIR/TuringScreen"

cat > "$CONTENTS_DIR/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleDevelopmentRegion</key>
  <string>zh_CN</string>
  <key>CFBundleExecutable</key>
  <string>TuringScreen</string>
  <key>CFBundleIconFile</key>
  <string>AppIcon</string>
  <key>CFBundleIdentifier</key>
  <string>${BUNDLE_ID}</string>
  <key>CFBundleInfoDictionaryVersion</key>
  <string>6.0</string>
  <key>CFBundleName</key>
  <string>Turing Screen</string>
  <key>CFBundleDisplayName</key>
  <string>Turing Screen</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleShortVersionString</key>
  <string>1.0.0</string>
  <key>CFBundleVersion</key>
  <string>1</string>
  <key>LSMinimumSystemVersion</key>
  <string>13.0</string>
  <key>LSUIElement</key>
  <true/>
  <key>NSHighResolutionCapable</key>
  <true/>
  <key>NSMicrophoneUsageDescription</key>
  <string>Turing Screen 需要访问麦克风以通过 Stream Deck 触发 Home Assistant 语音交互。</string>
  <key>TuringRepoPath</key>
  <string>${REPO_ROOT}</string>
  <key>TuringBindHost</key>
  <string>${BIND_HOST}</string>
  <key>TuringWebPort</key>
  <string>${WEB_PORT}</string>
  <key>TuringMaxLogBytes</key>
  <integer>${MAX_LOG_BYTES}</integer>
</dict>
</plist>
EOF

echo "[3/4] Signing staging bundle..."
/usr/bin/codesign --force --deep --sign - --identifier "$BUNDLE_ID" "$STAGING_APP"

echo "[4/4] Stopping any active instance and installing to $APP_DEST..."
/usr/bin/pkill -TERM -x TuringScreen 2>/dev/null || true
/usr/bin/pkill -TERM -f "scripts/run_preview.py" 2>/dev/null || true
for _ in $(seq 1 25); do
  if ! /usr/bin/pgrep -x TuringScreen >/dev/null 2>&1 && ! /usr/bin/pgrep -f "scripts/run_preview.py" >/dev/null 2>&1; then
    break
  fi
  sleep 0.1
done
/usr/bin/pkill -KILL -x TuringScreen 2>/dev/null || true
/usr/bin/pkill -KILL -f "scripts/run_preview.py" 2>/dev/null || true

mkdir -p "$(dirname "$APP_DEST")"
rm -rf "$APP_DEST"
mv "$STAGING_APP" "$APP_DEST"

/usr/bin/codesign --verify --deep --strict "$APP_DEST"
echo "Installed: $APP_DEST"
echo "  RepoPath:    $REPO_ROOT"
echo "  Listen:      ${BIND_HOST}:${WEB_PORT}"
echo "  MaxLogBytes: ${MAX_LOG_BYTES}"
