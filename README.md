# FloatRec

macOS 懸浮會議錄音工具：按 **⌥Space**（或點紅色按鈕）開始／停止，同時錄下電腦播放的聲音（會議對方）和麥克風（自己），結束後自動輸出：

- `~/Documents/FloatRec 會議錄音/<開始時間>.mp3`
- `~/Documents/FloatRec 會議錄音/<開始時間>.txt`：附時間戳的繁體中文逐字稿（本機 Whisper，不上傳）

## 安裝

需求：Apple Silicon、macOS 15 以上、Xcode。

```bash
brew install whisper-cpp ffmpeg
mkdir -p ~/Library/Application\ Support/FloatRec
curl -L -o ~/Library/Application\ Support/FloatRec/ggml-large-v3-turbo.bin \
  https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3-turbo.bin
./FloatRec/build.sh && open FloatRec/FloatRec.app
```

第一次錄音時需允許「螢幕與系統錄音」和「麥克風」權限。右鍵點視窗可打開錄音資料夾或結束程式。
