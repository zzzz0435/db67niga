# FloatRec

線上會議或講座中，對方提問時用的懸浮錄音小視窗。按一下開始、再按一下結束，**1～2 秒內**就在小視窗裡看到逐字稿（同時複製到剪貼簿），並存下：

- **mp3**：電腦播放的聲音（會議對方）＋ 麥克風（自己，可關閉）混成一軌
- **逐字稿 txt**：附時間戳的繁體中文，用本機 Whisper 轉寫，音檔不會上傳到任何地方
- **邊錄邊轉**：錄音中就在說話停頓處一段一段轉文字，按停止後只剩最後一小段要處理
  - Mac：錄音時在懸浮按鈕下方的「逐字稿」小視窗即時顯示，錄完顯示全文，可一鍵複製；小視窗上的「mp3（拖曳）」可以直接拖到聊天視窗、上傳欄位或桌面，不用打開資料夾
  - Windows：錄音中在視窗裡顯示最新兩句

檔案存在 `文件/FloatRec 會議錄音/`，檔名是開始錄音的時間，例如 `2026-12-18 23.05.12.mp3`（含秒，同一分鐘錄兩次也不會互相覆蓋）。逐字稿同時會複製到剪貼簿。

> 錄製線上會議前，請先告知其他與會者。

## 專案結構

Mac 和 Windows 各有一個原生版本，兩邊**共用同一份辨識設定**：

```
FloatRec/            Mac 版（Swift）：懸浮視窗、ScreenCaptureKit 錄音、常駐的 whisper-server（Metal GPU）
FloatRec-Windows/    Windows 版（Python）：懸浮視窗、WASAPI 錄音、whisper.cpp（Vulkan GPU）、即時字幕
  core.py            混音、mp3、轉文字、即時字幕的切段（不分平台）
  build_whisper.ps1  編譯 whisper.cpp 的 whisper-server 到 whisper/（連同 VC++ 執行環境 DLL）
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
- 麥克風打不開（被 Windows 隱私設定擋住或被別的程式佔用）時，會自動改成只錄系統聲音。
- 視窗可以拖到任何位置，下次開啟會記住位置。
- **建議先打開 App 放著。** App 一開就會把模型載入 GPU 並暖機（約 2GB 記憶體），之後第一次錄音也一樣快。Mac 版在模型準備好之前，懸浮視窗會顯示「模型載入中…」。

實測（Mac、Apple 晶片，約 1 分鐘的提問）：從按停止到逐字稿出現約 **1.2～1.8 秒**。切段時會避開說話中間，只在停頓處切，避免把一個詞切成兩半而聽錯。

## 安裝

### Mac（Apple Silicon、macOS 15 以上、Xcode）

```bash
brew install whisper-cpp ffmpeg
mkdir -p ~/Library/Application\ Support/FloatRec
curl -L -o ~/Library/Application\ Support/FloatRec/ggml-large-v3-turbo.bin \
  https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3-turbo.bin
./FloatRec/build.sh && open FloatRec/FloatRec.app
```

第一次錄音時要允許「螢幕與系統錄音」和「麥克風」權限。

**避免每次重新編譯都要重新授權（建議）**：macOS 是用簽章來辨認 App 的。用臨時簽章的話，每次編譯都會被當成新的 App。在自己的電腦上建立一次本機自簽憑證之後，`build.sh` 就會自動改用它：

```bash
cat > /tmp/fr.cfg <<'CFG'
[req]
distinguished_name=dn
x509_extensions=ext
prompt=no
[dn]
CN=FloatRec Local Signing
[ext]
basicConstraints=critical,CA:false
keyUsage=critical,digitalSignature
extendedKeyUsage=critical,codeSigning
CFG
cd /tmp && /usr/bin/openssl req -x509 -newkey rsa:2048 -nodes -keyout fr.key -out fr.pem -days 3650 -config fr.cfg
/usr/bin/openssl pkcs12 -export -inkey fr.key -in fr.pem -out fr.p12 -passout pass:floatrec -name "FloatRec Local Signing"
security import fr.p12 -k ~/Library/Keychains/login.keychain-db -P floatrec -T /usr/bin/codesign
rm fr.key fr.p12 fr.pem fr.cfg
```

憑證在鑰匙圈會顯示「不受信任」，這是正常的，不影響簽章。建好之後重新編譯，再授權最後一次就好。

### Windows（Windows 10/11）

**直接使用**：到 GitHub 的 **Actions** 分頁，打開最新一次成功的 build，下載 `FloatRec-Windows`，解壓縮後執行 `FloatRec.exe`。exe 已經包含 whisper.cpp 和需要的 Visual C++ 執行環境，不用另外安裝 Python 或編譯工具；顯示卡只要驅動支援 Vulkan 就會自動加速（近幾年的 AMD、NVIDIA、Intel 顯示卡都支援）。

**從原始碼執行**（Python 3.12）：先裝編譯工具，編譯一次 whisper.cpp，再執行。

```powershell
winget install Kitware.CMake KhronosGroup.VulkanSDK
winget install Microsoft.VisualStudio.2022.BuildTools --override "--quiet --wait --add Microsoft.VisualStudio.Workload.VCTools --includeRecommended"
cd FloatRec-Windows
./build_whisper.ps1
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python app.py
```

程式一打開就會在背景把模型載入顯示卡（第一次會先下載約 1.6GB 到 `~/.cache/FloatRec/`），載好後視窗會顯示用的是哪張顯示卡。轉文字用 whisper.cpp 的 Vulkan 版本，**AMD、NVIDIA、Intel 顯示卡都能用**；沒有可用的顯示卡就自動改用 CPU（會慢很多，即時字幕可能跟不上，但停止後還是會轉完）。

**即時字幕**：錄音時視窗會往下展開，講話一停頓（約 0.4 秒），那一段就會送去辨識並顯示在視窗裡，同時累積成逐字稿，所以按停止後幾秒內逐字稿就好了。實測 AMD RX 9060 XT：字幕在一句話講完後約 1～2 秒出現。即時字幕目前只有 Windows 版有。

如果錄音中顯示卡出錯，錄音會照常進行，停止後改成把整段重新轉一次。轉文字引擎的記錄在 `~/.cache/FloatRec/whisper-server.log`，載入失敗時可以看這裡。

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
- **改 `core.py`** → 先在本機跑自我測試（要先跑過一次 `build_whisper.ps1`）：

  ```powershell
  cd FloatRec-Windows
  .venv\Scripts\python core.py --selftest tests/system.wav tests/mic.wav --model base
  ```

  自我測試也會檢查即時字幕的切段邏輯，並印出實際用的是哪張顯示卡。

  `base` 是小模型，只用來確認流程跑得通。它的準確度比實際使用的 `large-v3-turbo` 差，偶爾會漏句子，這是正常的。

- **推送後** → GitHub Actions 會自動在 Windows 上安裝 Vulkan SDK、編譯 whisper.cpp、跑測試、打包 exe（並用 exe 再跑一次自我測試），同時編譯 Mac 版。打包失敗時，到 Actions 分頁看錯誤訊息。CI 機器沒有顯示卡，所以那裡的測試是用 CPU 跑的。
- **升級 whisper.cpp** → 改 `build_whisper.ps1` 裡的 `$ver`，刪掉 `build/whisper.cpp` 後重新執行。
- 錄音檔、逐字稿和模型都不要 commit 進 repo。
