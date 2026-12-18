#!/bin/zsh
# 編譯並打包成 FloatRec.app
set -e
cd "$(dirname "$0")"
APP=FloatRec.app
rm -rf $APP
mkdir -p $APP/Contents/MacOS
swiftc -O -swift-version 5 main.swift -o $APP/Contents/MacOS/FloatRec
cat > $APP/Contents/Info.plist <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleIdentifier</key><string>local.floatrec</string>
  <key>CFBundleName</key><string>FloatRec</string>
  <key>CFBundleExecutable</key><string>FloatRec</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>LSMinimumSystemVersion</key><string>13.0</string>
  <key>LSUIElement</key><true/>
  <key>NSMicrophoneUsageDescription</key><string>FloatRec 需要麥克風來錄下你在會議中的聲音。</string>
</dict></plist>
PLIST
mkdir -p $APP/Contents/Resources && cp -R ../shared $APP/Contents/Resources/
# 有本機固定憑證就用它簽章（macOS 才會記得授權），沒有就用臨時簽章
if security find-identity -p codesigning | grep -q "FloatRec Local Signing"; then
  codesign --force --sign "FloatRec Local Signing" $APP
else
  codesign --force --sign - $APP
  echo "提示：使用臨時簽章，每次重新編譯後都要重新授權（見 README）"
fi
echo "Built $(pwd)/$APP"
