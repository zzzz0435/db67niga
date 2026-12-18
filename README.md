# FloatRec

線上會議錄音用的懸浮小視窗。按一下開始、再按一下結束，錄完自動輸出：

- **mp3**：電腦播放的聲音（會議對方）＋ 麥克風（自己，可關閉）混成一軌
- **逐字稿 txt**：附時間戳的繁體中文，用本機 Whisper 轉寫，音檔不會上傳到任何地方

檔案存在 `文件/FloatRec 會議錄音/`，檔名是開始錄音的時間，例如 `2026-12-18 23.05.mp3`。逐字稿同時會複製到剪貼簿。

> 錄製線上會議前，請先告知其他與會者。

## 專案結構

Mac 和 Windows 各有一個原生版本，兩邊**共用同一份辨識設定**：

```
FloatRec/            Mac 版（Swift）：懸浮視窗、ScreenCaptureKit 錄音、whisper.cpp（Metal GPU）
FloatRec-Windows/    Windows 版（Python）：懸浮視窗、WASAPI 錄音、faster-whisper
  core.py            混音、mp3、轉文字（不分平台，可在 Mac 上測試）
  app.py             視窗、錄音、快捷鍵（只能在 Windows 執行）
  tests/             自我測試用的音檔
shared/              兩個版本共用的辨識設定（見下方「提升準確度」）
.github/workflows/   每次推送自動測試並打包 Windows exe 和 Mac app
```

為什麼不做成一套通用程式：Mac 原生版能用 Apple 晶片的 GPU（轉文字快 3～5 倍）、能浮在全螢幕的會議視窗上，權限處理也比較穩。提升準確度的部分都是 `shared/` 裡的文字檔，兩邊共用，不需要重複維護。

## 使用方式

| | Mac | Windows |
|---|---|---|
| 開始／停止 | **⌥Space**，或點紅色按鈕 | **Ctrl+Alt+Space**，或點紅色按鈕 |
| 右鍵選單 | 打開錄音資料夾、同時錄我的麥克風、結束 | 同左 |

- **只想錄對方（例如專門錄某位講者）**：右鍵取消「同時錄我的麥克風」，可以避免自己這邊的雜音混進去。
- 視窗可以拖到任何位置，下次開啟會記住位置。

## 安裝

### Mac（Apple Silicon、macOS 15 以上、Xcode）

```bash
brew install whisper-cpp ffmpeg
mkdir -p ~/Library/Application\ Support/FloatRec
curl -L -o ~/Library/Application\ Support/FloatRec/ggml-large-v3-turbo.bin \
  https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3-turbo.bin
./FloatRec/build.sh && open FloatRec/FloatRec.app
```

第一次錄音時要允許「螢幕與系統錄音」和「麥克風」權限。每次重新編譯後，macOS 可能會要求重新授權。

### Windows（Windows 10/11）

**直接使用**：到 GitHub 的 **Actions** 分頁，打開最新一次成功的 build，下載 `FloatRec-Windows`，解壓縮後執行 `FloatRec.exe`。

**從原始碼執行**（Python 3.12）：

```bash
cd FloatRec-Windows
pip install -r requirements.txt
python app.py
```

第一次轉文字時會自動下載模型（約 1.6GB）。有 NVIDIA 顯示卡會自動用 GPU，沒有的話用 CPU：一小時的會議大約要轉 10～20 分鐘。

## 提升準確度（針對特定講者）

如果主要錄的是同一位講者，最有效的做法是調整 `shared/` 裡的三個檔案。改完後 Mac 版要重新執行 `build.sh`，Windows 版要重新打包（或直接重跑 `python app.py`）。

| 檔案 | 用途 | 範例 |
|---|---|---|
| `shared/prompt.txt` | 給 Whisper 的提示詞，描述內容的類型和語氣 | `以下是繁體中文的投資講座內容…` |
| `shared/hotwords.txt` | 講者常說的人名、公司名、術語，一行一個（建議 50 個以內） | `台積電`、`ETF` |
| `shared/corrections.tsv` | 錯字修正表，轉完後自動替換（錯的寫法 ↹ 正確寫法） | `超之	超支` |

建議流程：

1. 用講者過去的影片或錄音先轉一次逐字稿
2. 從逐字稿整理出他常講的專有名詞，加進 `hotwords.txt`
3. 把反覆出現的錯字加進 `corrections.tsv`，只放「一定是錯」的組合，避免誤改正常句子
4. 再轉一次，比對有沒有改善

真正「訓練」（微調）Whisper 需要大量人工校對過的逐字稿和 GPU，對單一講者的效果通常有限，所以優先用上面的方式。

## 協作須知

- **改辨識效果** → 只改 `shared/`，兩個版本都會套用。
- **改功能**（例如新增選單項目、改輸出格式）→ Mac 版和 Windows 版**都要改**，並保持兩邊行為一致。
- **改 `core.py`** → 先在本機跑自我測試：

  ```bash
  cd FloatRec-Windows
  python core.py --selftest tests/system.wav tests/mic.wav --model base
  ```

  `base` 是小模型，只用來確認流程跑得通。它的準確度比實際使用的 `large-v3-turbo` 差，偶爾會漏句子，這是正常的。

- **推送後** → GitHub Actions 會自動在 Windows 上跑測試、打包 exe（並用 exe 再跑一次自我測試），同時編譯 Mac 版。打包失敗時，到 Actions 分頁看錯誤訊息。
- 錄音檔、逐字稿和模型都不要 commit 進 repo。
