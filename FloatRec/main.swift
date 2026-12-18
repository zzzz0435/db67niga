// FloatRec：會議錄音懸浮視窗。按按鈕或 ⌥Space 開始/停止。
// 同時錄「電腦播放的聲音（會議對方）」和「麥克風（自己）」，結束後輸出 mp3 + 附時間戳的逐字稿 txt。
import AppKit
import AVFoundation
import ScreenCaptureKit
import Carbon.HIToolbox

let fm = FileManager.default
let home = fm.homeDirectoryForCurrentUser
let supportDir = home.appendingPathComponent("Library/Application Support/FloatRec")
let tmpDir = supportDir.appendingPathComponent("tmp")
let outDir = home.appendingPathComponent("Documents/FloatRec 會議錄音")
let modelPath = supportDir.appendingPathComponent("ggml-large-v3-turbo.bin").path
// 共用設定（repo 的 shared/，打包時複製進 App）：提示詞、熱詞、錯字修正表
let sharedDir = Bundle.main.resourceURL!.appendingPathComponent("shared")
func configLines(_ name: String) -> [String] {
    let s = (try? String(contentsOf: sharedDir.appendingPathComponent(name), encoding: .utf8)) ?? ""
    return s.split(whereSeparator: \.isNewline).map { $0.trimmingCharacters(in: .whitespaces) }
        .filter { !$0.isEmpty && !$0.hasPrefix("#") }
}
let initialPrompt: String = {
    let base = configLines("prompt.txt").joined()
    let words = configLines("hotwords.txt")
    let p = base.isEmpty ? "以下是繁體中文的會議內容，請使用標點符號。" : base
    return words.isEmpty ? p : p + "相關詞彙：" + words.joined(separator: "、") + "。"
}()
let corrections: [(String, String)] = configLines("corrections.tsv").compactMap {
    let f = $0.components(separatedBy: "\t")
    return f.count >= 2 && !f[0].isEmpty ? (f[0], f[1]) : nil
}
let hallucinations = ["字幕", "Amara", "訂閱", "订阅", "點贊", "点赞", "謝謝觀看", "谢谢观看", "感謝收看"]

func tool(_ name: String) -> String {
    ["/opt/homebrew/bin/", "/usr/local/bin/"].map { $0 + name }.first { fm.isExecutableFile(atPath: $0) }
        ?? "/opt/homebrew/bin/" + name
}

/// 執行外部指令；stderr 每行交給 onErr（用來讀進度）。回傳 (exit code, stdout)。
@discardableResult
func run(_ path: String, _ args: [String], onErr: ((String) -> Void)? = nil) -> (Int32, String) {
    let p = Process()
    p.executableURL = URL(fileURLWithPath: path)
    p.arguments = args
    let out = Pipe(), err = Pipe()
    p.standardOutput = out
    p.standardError = err
    err.fileHandleForReading.readabilityHandler = { h in
        if let s = String(data: h.availableData, encoding: .utf8) { s.split(separator: "\n").forEach { onErr?(String($0)) } }
    }
    do { try p.run() } catch { return (-1, "") }
    let data = out.fileHandleForReading.readDataToEndOfFile()
    p.waitUntilExit()
    err.fileHandleForReading.readabilityHandler = nil
    return (p.terminationStatus, String(data: data, encoding: .utf8) ?? "")
}

// MARK: - 錄音（ScreenCaptureKit：系統聲音 + 麥克風）

/// 一條錄音軌，寫成 caf。系統聲音在沒聲音時不會送資料，各軌的時間戳也不同基準，
/// 所以一律用「實際收到的時間」對齊：落後超過 0.2 秒就補靜音（Windows 版同樣做法）。
final class TrackWriter {
    let url: URL
    let t0: CFAbsoluteTime
    var file: AVAudioFile?
    var written: AVAudioFramePosition = 0

    init(_ url: URL, t0: CFAbsoluteTime) {
        self.url = url
        self.t0 = t0
        try? fm.removeItem(at: url)
    }

    func append(_ sb: CMSampleBuffer) {
        guard let desc = sb.formatDescription,
              var asbd = CMAudioFormatDescriptionGetStreamBasicDescription(desc)?.pointee,
              let fmt = AVAudioFormat(streamDescription: &asbd) else { return }
        let n = AVAudioFrameCount(sb.numSamples)
        guard let buf = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: n) else { return }
        buf.frameLength = n
        guard CMSampleBufferCopyPCMDataIntoAudioBufferList(sb, at: 0, frameCount: Int32(n),
                                                           into: buf.mutableAudioBufferList) == noErr else { return }
        if file == nil {
            let settings: [String: Any] = [
                AVFormatIDKey: kAudioFormatLinearPCM, AVSampleRateKey: fmt.sampleRate,
                AVNumberOfChannelsKey: fmt.channelCount, AVLinearPCMBitDepthKey: 32, AVLinearPCMIsFloatKey: true,
            ]
            file = try? AVAudioFile(forWriting: url, settings: settings,
                                    commonFormat: fmt.commonFormat, interleaved: fmt.isInterleaved)
        }
        guard let file else { return }
        let rate = fmt.sampleRate
        let expected = AVAudioFramePosition((CFAbsoluteTimeGetCurrent() - t0) * rate) - AVAudioFramePosition(n)
        var gap = expected - written
        if gap > AVAudioFramePosition(rate * 0.2) {
            while gap > 0 {
                let chunk = AVAudioFrameCount(min(gap, AVAudioFramePosition(rate * 10)))
                guard let z = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: chunk) else { break }
                z.frameLength = chunk
                for b in UnsafeMutableAudioBufferListPointer(z.mutableAudioBufferList) {
                    if let d = b.mData { memset(d, 0, Int(b.mDataByteSize)) }
                }
                try? file.write(from: z)
                written += AVAudioFramePosition(chunk)
                gap -= AVAudioFramePosition(chunk)
            }
        }
        try? file.write(from: buf)
        written += AVAudioFramePosition(n)
    }

    /// 關檔，回傳有內容的檔案
    func finish() -> URL? {
        file = nil
        return written > 0 ? url : nil
    }
}

final class MeetingRecorder: NSObject, SCStreamOutput, SCStreamDelegate {
    var stream: SCStream?
    var sys: TrackWriter!
    var mic: TrackWriter!
    let q = DispatchQueue(label: "floatrec.capture")
    var onError: ((String) -> Void)?

    func start(includeMic: Bool) async throws {
        try fm.createDirectory(at: tmpDir, withIntermediateDirectories: true)
        let t0 = CFAbsoluteTimeGetCurrent()
        sys = TrackWriter(tmpDir.appendingPathComponent("system.caf"), t0: t0)
        mic = TrackWriter(tmpDir.appendingPathComponent("mic.caf"), t0: t0)
        let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
        guard let display = content.displays.first else { throw NSError(domain: "FloatRec", code: 1) }
        let cfg = SCStreamConfiguration()
        cfg.capturesAudio = true
        cfg.excludesCurrentProcessAudio = true
        cfg.captureMicrophone = includeMic
        cfg.sampleRate = 48000
        cfg.channelCount = 2
        cfg.width = 2; cfg.height = 2                       // 不需要畫面，給最小值省資源
        cfg.minimumFrameInterval = CMTime(value: 1, timescale: 1)
        let s = SCStream(filter: SCContentFilter(display: display, excludingWindows: []), configuration: cfg, delegate: self)
        try s.addStreamOutput(self, type: .screen, sampleHandlerQueue: q)
        try s.addStreamOutput(self, type: .audio, sampleHandlerQueue: q)
        if includeMic { try s.addStreamOutput(self, type: .microphone, sampleHandlerQueue: q) }
        try await s.startCapture()
        stream = s
    }

    func stream(_ s: SCStream, didOutputSampleBuffer sb: CMSampleBuffer, of type: SCStreamOutputType) {
        guard type != .screen, sb.isValid, sb.numSamples > 0 else { return }
        (type == .audio ? sys : mic).append(sb)
    }

    func stream(_ s: SCStream, didStopWithError error: Error) {
        onError?(error.localizedDescription)
    }

    func stop() async -> [URL] {
        try? await stream?.stopCapture()
        stream = nil
        q.sync {}  // 等最後的 buffer 寫完
        var files: [URL] = []
        q.sync {
            if let u = sys.finish() { files.append(u) }
            if let u = mic.finish() { files.append(u) }
        }
        return files
    }
}

// MARK: - 後製：mp3 + 逐字稿

func makeMP3(_ inputs: [URL], to mp3: URL) -> Bool {
    var args = ["-y", "-hide_banner", "-loglevel", "error"]
    inputs.forEach { args += ["-i", $0.path] }
    if inputs.count > 1 {
        args += ["-filter_complex", "amix=inputs=\(inputs.count):duration=longest:normalize=0,alimiter=limit=0.95"]
    }
    args += ["-ac", "1", "-c:a", "libmp3lame", "-b:a", "64k", mp3.path]
    return run(tool("ffmpeg"), args).0 == 0
}

func cleanup(_ s: String) -> String {
    var t = s.trimmingCharacters(in: .whitespaces)
    t = t.applyingTransform(StringTransform("Hans-Hant"), reverse: false) ?? t
    for (h, f) in [(",", "，"), ("?", "？"), ("!", "！"), (":", "："), (";", "；")] {
        t = t.replacingOccurrences(of: "(?<=[\\p{Han}])\\" + h + "\\s*", with: f, options: .regularExpression)
    }
    t = t.replacingOccurrences(of: "^\\p{Han}{2,4}[：:]\\s*", with: "", options: .regularExpression)
    for (wrong, right) in corrections { t = t.replacingOccurrences(of: wrong, with: right) }
    return t
}

/// 回傳逐字稿（每行 [時:分:秒] 文字），失敗回傳 nil
func transcribe(_ mp3: URL, progress: @escaping (Int) -> Void) -> String? {
    let wav = tmpDir.appendingPathComponent("whisper.wav")
    guard run(tool("ffmpeg"), ["-y", "-hide_banner", "-loglevel", "error", "-i", mp3.path,
                               "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", wav.path]).0 == 0 else { return nil }
    let threads = max(4, ProcessInfo.processInfo.activeProcessorCount - 2)
    let (code, out) = run(tool("whisper-cli"),
                          ["-m", modelPath, "-f", wav.path, "-l", "zh", "-t", "\(threads)", "-pp",
                           "--prompt", initialPrompt]) { line in
        if let r = line.range(of: #"progress =\s*(\d+)%"#, options: .regularExpression),
           let n = Int(line[r].filter(\.isNumber)) { progress(n) }
    }
    try? fm.removeItem(at: wav)
    guard code == 0 else { return nil }
    var lines: [String] = []
    var last = ""
    for line in out.split(separator: "\n") {
        // [00:01:23.450 --> 00:01:27.000]   文字
        guard let m = line.firstMatch(of: #/^\[(\d+:\d+:\d+)\.\d+ --> [^\]]+\]\s*(.*)$/#) else { continue }
        let text = cleanup(String(m.2))
        if text.isEmpty || text == last { continue }                       // 去掉空行與重複
        if text.count < 30 && hallucinations.contains(where: text.contains) { continue }
        last = text
        lines.append("[\(m.1)] \(text)")
    }
    return lines.joined(separator: "\n")
}

// MARK: - 懸浮視窗

final class Panel: NSPanel {
    override var canBecomeKey: Bool { false }   // 不搶會議軟體的焦點
}

final class AppDelegate: NSObject, NSApplicationDelegate {
    var panel: Panel!
    let button = NSButton()
    let label = NSTextField(labelWithString: "")
    let recorder = MeetingRecorder()
    var includeMic = UserDefaults.standard.object(forKey: "includeMic") as? Bool ?? true
    var recording = false
    var busy = false
    var timer: Timer?
    var startedAt = Date()
    var hotKeyRef: EventHotKeyRef?

    func applicationDidFinishLaunching(_ n: Notification) {
        try? fm.createDirectory(at: outDir, withIntermediateDirectories: true)
        buildPanel()
        registerHotKey()
        recorder.onError = { [weak self] msg in
            DispatchQueue.main.async { if self?.recording == true { self?.stop() } }
            NSLog("FloatRec stream error: \(msg)")
        }
        if !fm.fileExists(atPath: modelPath) { setIdle("找不到 Whisper 模型") }
    }

    func buildPanel() {
        panel = Panel(contentRect: NSRect(x: 0, y: 0, width: 220, height: 52),
                      styleMask: [.nonactivatingPanel, .borderless], backing: .buffered, defer: false)
        panel.level = .floating
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        panel.isMovableByWindowBackground = true
        panel.backgroundColor = .clear
        panel.isOpaque = false
        panel.hasShadow = true

        let bg = NSVisualEffectView(frame: panel.contentRect(forFrameRect: panel.frame))
        bg.material = .hudWindow
        bg.state = .active
        bg.wantsLayer = true
        bg.layer?.cornerRadius = 26
        bg.layer?.masksToBounds = true
        panel.contentView = bg

        button.frame = NSRect(x: 8, y: 8, width: 36, height: 36)
        button.isBordered = false
        button.imageScaling = .scaleProportionallyUpOrDown
        button.target = self
        button.action = #selector(toggle)
        bg.addSubview(button)

        label.frame = NSRect(x: 52, y: 16, width: 160, height: 20)
        label.font = .monospacedDigitSystemFont(ofSize: 13, weight: .medium)
        label.lineBreakMode = .byTruncatingTail
        bg.addSubview(label)

        let menu = NSMenu()
        let open = NSMenuItem(title: "打開錄音資料夾", action: #selector(openFolder), keyEquivalent: "")
        open.target = self
        menu.addItem(open)
        let micItem = NSMenuItem(title: "同時錄我的麥克風", action: #selector(toggleMic(_:)), keyEquivalent: "")
        micItem.target = self
        micItem.state = includeMic ? .on : .off
        menu.addItem(micItem)
        let quit = NSMenuItem(title: "結束 FloatRec", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "")
        quit.target = NSApp
        menu.addItem(quit)
        bg.menu = menu

        setIdle("⌥Space 開始錄會議")
        panel.setFrameAutosaveName("FloatRecPanel")
        if !panel.setFrameUsingName("FloatRecPanel"), let s = NSScreen.main?.visibleFrame {
            panel.setFrameOrigin(NSPoint(x: s.maxX - 240, y: s.maxY - 80))
        }
        panel.orderFrontRegardless()
    }

    func symbol(_ name: String, _ color: NSColor) -> NSImage? {
        let cfg = NSImage.SymbolConfiguration(pointSize: 30, weight: .regular).applying(.init(paletteColors: [color]))
        return NSImage(systemSymbolName: name, accessibilityDescription: nil)?.withSymbolConfiguration(cfg)
    }

    func setIdle(_ text: String, color: NSColor = .labelColor) {
        button.image = symbol("record.circle.fill", .systemRed)
        label.stringValue = text
        label.textColor = color
    }

    func setBusy(_ text: String) {
        button.image = symbol("waveform.circle.fill", .systemOrange)
        label.textColor = .labelColor
        label.stringValue = text
    }

    @objc func toggleMic(_ item: NSMenuItem) {
        includeMic.toggle()
        item.state = includeMic ? .on : .off
        UserDefaults.standard.set(includeMic, forKey: "includeMic")
    }

    @objc func openFolder() { NSWorkspace.shared.open(outDir) }

    @objc func toggle() {
        if busy { return }
        recording ? stop() : start()
    }

    func start() {
        busy = true
        Task { @MainActor in
            do {
                try await recorder.start(includeMic: includeMic)
                busy = false
                recording = true
                startedAt = Date()
                button.image = symbol("stop.circle.fill", .systemRed)
                label.textColor = .systemRed
                tick()
                timer = Timer.scheduledTimer(withTimeInterval: 0.5, repeats: true) { [weak self] _ in self?.tick() }
            } catch {
                busy = false
                setIdle("請允許「螢幕與系統錄音」", color: .systemOrange)
                NSWorkspace.shared.open(URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture")!)
            }
        }
    }

    func tick() {
        let s = Int(Date().timeIntervalSince(startedAt))
        label.stringValue = String(format: "● 錄音中 %d:%02d:%02d", s / 3600, s / 60 % 60, s % 60)
    }

    func stop() {
        recording = false
        busy = true
        timer?.invalidate()
        setBusy("輸出 mp3…")
        let name = { let f = DateFormatter(); f.dateFormat = "yyyy-MM-dd HH.mm.ss"; return f.string(from: startedAt) }()
        let mp3 = outDir.appendingPathComponent(name + ".mp3")
        let txt = outDir.appendingPathComponent(name + ".txt")
        Task.detached { [self] in
            let files = await recorder.stop()
            guard !files.isEmpty, makeMP3(files, to: mp3) else {
                await MainActor.run { self.done("輸出失敗", .systemRed, reveal: nil) }
                return
            }
            files.forEach { try? fm.removeItem(at: $0) }
            await MainActor.run { self.setBusy("轉文字中 0%") }
            let text = transcribe(mp3) { p in DispatchQueue.main.async { self.setBusy("轉文字中 \(p)%") } }
            guard let text else {
                await MainActor.run { self.done("mp3 已存，轉文字失敗", .systemOrange, reveal: mp3) }
                return
            }
            try? text.write(to: txt, atomically: true, encoding: .utf8)
            await MainActor.run {
                NSPasteboard.general.clearContents()
                NSPasteboard.general.setString(text, forType: .string)
                self.done(text.isEmpty ? "✓ mp3 已存（沒聽到內容）" : "✓ 完成，逐字稿已複製", .systemGreen, reveal: txt)
            }
        }
    }

    func done(_ msg: String, _ color: NSColor, reveal: URL?) {
        busy = false
        setIdle(msg, color: color)
        if let reveal { NSWorkspace.shared.activateFileViewerSelecting([reveal]) }
        DispatchQueue.main.asyncAfter(deadline: .now() + 5) { [weak self] in
            guard let self, !self.recording, !self.busy else { return }
            self.setIdle("⌥Space 開始錄會議")
        }
    }

    func registerHotKey() {
        var spec = EventTypeSpec(eventClass: OSType(kEventClassKeyboard), eventKind: UInt32(kEventHotKeyPressed))
        InstallEventHandler(GetApplicationEventTarget(), { _, _, ctx in
            let me = Unmanaged<AppDelegate>.fromOpaque(ctx!).takeUnretainedValue()
            DispatchQueue.main.async { me.toggle() }
            return noErr
        }, 1, &spec, Unmanaged.passUnretained(self).toOpaque(), nil)
        let id = EventHotKeyID(signature: OSType(0x46524543), id: 1)
        RegisterEventHotKey(UInt32(kVK_Space), UInt32(optionKey), id, GetApplicationEventTarget(), 0, &hotKeyRef)
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.accessory)
app.run()
