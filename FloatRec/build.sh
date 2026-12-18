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
codesign --force --sign - $APP
echo "Built $(pwd)/$APP"
