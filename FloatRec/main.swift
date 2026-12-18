// FloatRec：會議錄音懸浮視窗。按按鈕或 ⌥Space 開始/停止。
// 同時錄「電腦播放的聲音（會議對方）」和「麥克風（自己）」。
// App 一開就把 Whisper 模型載入 GPU 待命；錄音中在說話停頓處切段、邊錄邊轉，
// 按停止後只剩最後一小段，1～2 秒內就在文字小視窗顯示逐字稿並複製到剪貼簿。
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
let idleText = "⌥Space 開始錄音"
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

let SR = 16000.0  // Whisper 用的取樣率

/// 把任意取樣率的串流連續地轉成 16kHz（線性內插，跨 buffer 不斷相位）
final class Resampler {
    let ratio: Double
    var pos = 0.0
    var buf: [Float] = []
    init(src: Double) { ratio = src / SR }
    func process(_ x: [Float]) -> [Float] {
        buf += x
        let last = Double(buf.count - 1)
        guard last >= pos else { return [] }
        let n = Int((last - pos) / ratio) + 1
        var out = [Float](repeating: 0, count: n)
        for k in 0..<n {
            let idx = pos + Double(k) * ratio
            let i = Int(idx), f = Float(idx - Double(i))
            let a = buf[i], b = i + 1 < buf.count ? buf[i + 1] : a
            out[k] = a + (b - a) * f
        }
        pos += Double(n) * ratio
        let drop = min(Int(pos), buf.count)
        buf.removeFirst(drop)
        pos -= Double(drop)
        return out
    }
}

/// 把 buffer 混成單聲道 Float
func monoSamples(_ buf: AVAudioPCMBuffer) -> [Float] {
    guard let ch = buf.floatChannelData else { return [] }
    let n = Int(buf.frameLength), c = Int(buf.format.channelCount), st = buf.stride
    var out = [Float](repeating: 0, count: n)
    if buf.format.isInterleaved {
        for i in 0..<n { var v: Float = 0; for k in 0..<c { v += ch[0][i * st + k] }; out[i] = v / Float(c) }
    } else {
        for k in 0..<c { let p = ch[k]; for i in 0..<n { out[i] += p[i * st] } }
        if c > 1 { for i in 0..<n { out[i] /= Float(c) } }
    }
    return out
}

/// 一條錄音軌，寫成 caf。系統聲音在沒聲音時不會送資料，各軌的時間戳也不同基準，
/// 所以一律用「實際收到的時間」對齊：落後超過 0.2 秒就補靜音（Windows 版同樣做法）。
final class TrackWriter {
    let url: URL
    let t0: CFAbsoluteTime
    var file: AVAudioFile?
    var written: AVAudioFramePosition = 0
    /// 同一段聲音的 16kHz 單聲道版本（從 t0 起算），給邊錄邊轉用
    var mono16: [Float] = []
    var resampler: Resampler?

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
        if resampler == nil { resampler = Resampler(src: rate) }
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
                mono16 += resampler!.process([Float](repeating: 0, count: Int(chunk)))
                written += AVAudioFramePosition(chunk)
                gap -= AVAudioFramePosition(chunk)
            }
        }
        try? file.write(from: buf)
        mono16 += resampler!.process(monoSamples(buf))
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
    var t0: CFAbsoluteTime = 0
    var onError: ((String) -> Void)?

    func start(includeMic: Bool) async throws {
        try fm.createDirectory(at: tmpDir, withIntermediateDirectories: true)
        t0 = CFAbsoluteTimeGetCurrent()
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

    /// 兩軌混好的 16kHz 聲音，從 from 開始。錄音中只給到「現在減 0.5 秒」，避免還沒送到的資料被當成靜音。
    func snapshot(from: Int, all: Bool = false) -> [Float] {
        q.sync {
            let tracks = [sys, mic].compactMap { $0 }
            let total = tracks.map(\.mono16.count).max() ?? 0
            let end = all ? total : min(total, Int((CFAbsoluteTimeGetCurrent() - t0 - 0.5) * SR))
            guard end > from else { return [] }
            var out = [Float](repeating: 0, count: end - from)
            for t in tracks {
                let hi = min(end, t.mono16.count)
                if hi > from { for i in from..<hi { out[i - from] += t.mono16[i] } }
            }
            return out
        }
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

// MARK: - 常駐的 Whisper（whisper-server）

func wavData(_ s: [Float]) -> Data {
    var d = Data()
    func u32(_ v: UInt32) { withUnsafeBytes(of: v.littleEndian) { d.append(contentsOf: $0) } }
    func u16(_ v: UInt16) { withUnsafeBytes(of: v.littleEndian) { d.append(contentsOf: $0) } }
    d.append("RIFF".data(using: .ascii)!); u32(UInt32(36 + s.count * 2))
    d.append("WAVEfmt ".data(using: .ascii)!); u32(16); u16(1); u16(1); u32(16000); u32(32000); u16(2); u16(16)
    d.append("data".data(using: .ascii)!); u32(UInt32(s.count * 2))
    let pcm = s.map { Int16(max(-1, min(1, $0)) * 32767) }
    pcm.withUnsafeBytes { d.append(contentsOf: $0) }
    return d
}

func rms(_ a: ArraySlice<Float>) -> Float {
    guard !a.isEmpty else { return 0 }
    return (a.reduce(0) { $0 + $1 * $1 } / Float(a.count)).squareRoot()
}

/// 把 Whisper 回傳的文字整理好（繁體、全形標點、去幻聽、去重複）
func cleanText(_ raw: String) -> String {
    // whisper-server 偶爾把全形標點切成兩半，變成亂碼「�」：夾在中文字之間就當逗號，其他直接去掉
    let fixed = raw.replacingOccurrences(of: "(?<=\\p{Han})\u{FFFD}+(?=\\p{Han})", with: "，", options: .regularExpression)
        .replacingOccurrences(of: "\u{FFFD}", with: "")
    var out: [String] = []
    for line in fixed.split(whereSeparator: \.isNewline) {
        let t = cleanup(String(line))
        if t.isEmpty || t == out.last { continue }
        if t.count < 30 && hallucinations.contains(where: t.contains) { continue }
        out.append(t)
    }
    return out.joined()
}

/// 把各段接成一段：段與段交界常出現「，。」這種連續標點，只留第一個
func joinChunks(_ texts: [String]) -> String {
    texts.joined().replacingOccurrences(of: "([，。、？！])[，。、？！]+", with: "$1", options: .regularExpression)
}

final class WhisperServer {
    static let port = 18178
    var proc: Process?
    private(set) var ready = false

    /// 啟動伺服器並用 1 秒靜音暖機；完成後 onReady(成功與否)，在背景執行緒呼叫
    func start(onReady: @escaping (Bool) -> Void) {
        run("/usr/bin/pkill", ["-f", "whisper-server.*--port \(Self.port)"])  // 清掉上次沒關乾淨的
        let p = Process()
        p.executableURL = URL(fileURLWithPath: tool("whisper-server"))
        p.arguments = ["-m", modelPath, "-l", "zh", "-t", "\(max(4, ProcessInfo.processInfo.activeProcessorCount - 2))",
                       "--host", "127.0.0.1", "--port", "\(Self.port)"]
        p.standardOutput = FileHandle.nullDevice
        p.standardError = FileHandle.nullDevice
        do { try p.run() } catch { onReady(false); return }
        proc = p
        DispatchQueue.global().async {
            for _ in 0..<240 {  // 最多等 2 分鐘
                guard p.isRunning else { break }
                if self.transcribe([Float](repeating: 0, count: 16000), prompt: "", timeout: 30) != nil {
                    self.ready = true
                    onReady(true)
                    return
                }
                Thread.sleep(forTimeInterval: 0.5)
            }
            onReady(false)
        }
    }

    /// 同步呼叫，請在背景執行緒用。失敗回傳 nil。
    func transcribe(_ samples: [Float], prompt: String, timeout: TimeInterval = 60) -> String? {
        var req = URLRequest(url: URL(string: "http://127.0.0.1:\(Self.port)/inference")!, timeoutInterval: timeout)
        req.httpMethod = "POST"
        let boundary = "FloatRec-\(UUID().uuidString)"
        req.setValue("multipart/form-data; boundary=\(boundary)", forHTTPHeaderField: "Content-Type")
        var body = Data()
        func field(_ name: String, _ value: String) {
            body.append("--\(boundary)\r\nContent-Disposition: form-data; name=\"\(name)\"\r\n\r\n\(value)\r\n".data(using: .utf8)!)
        }
        field("response_format", "json")
        field("temperature", "0")
        if !prompt.isEmpty { field("prompt", prompt) }
        body.append("--\(boundary)\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.wav\"\r\nContent-Type: audio/wav\r\n\r\n".data(using: .utf8)!)
        body.append(wavData(samples))
        body.append("\r\n--\(boundary)--\r\n".data(using: .utf8)!)
        req.httpBody = body
        let sem = DispatchSemaphore(value: 0)
        var result: String?
        URLSession.shared.dataTask(with: req) { data, resp, _ in
            if let data, (resp as? HTTPURLResponse)?.statusCode == 200,
               let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
                result = obj["text"] as? String ?? ""
            }
            sem.signal()
        }.resume()
        sem.wait()
        return result
    }

    func stop() { proc?.terminate() }
}

/// 邊錄邊轉：在說話停頓處切段，一段一段送給 whisper-server
final class LiveTranscriber {
    let server: WhisperServer
    let recorder: MeetingRecorder
    let q = DispatchQueue(label: "floatrec.transcribe")  // 依序處理，文字不會亂序
    var chunkStart = 0          // 下一段的開頭（16kHz 樣本數），只在主執行緒改
    var inFlight = false        // 只在主執行緒改
    var lines: [(start: Int, text: String)] = []  // 只在 q 上改
    var onUpdate: (([String]) -> Void)?

    init(server: WhisperServer, recorder: MeetingRecorder) {
        self.server = server
        self.recorder = recorder
    }

    /// 錄音中每 0.5 秒在主執行緒呼叫一次
    func tick() {
        guard server.ready, !inFlight else { return }
        let audio = recorder.snapshot(from: chunkStart)
        guard audio.count >= Int(SR * 4) else { return }
        let cut = findPause(audio) ?? (audio.count >= Int(SR * 25) ? audio.count : nil)
        guard let cut else { return }
        let start = chunkStart
        chunkStart += cut
        send(Array(audio[0..<cut]), start: start)
    }

    /// 找切點（16kHz 樣本位置），切出來的段落至少 2 秒：
    /// 先找最後一個 ≥0.4 秒的停頓；超過 10 秒時 0.25 秒的停頓也算；超過 20 秒就切在最安靜的地方。
    /// （切在字的中間會讓 Whisper 聽錯，所以不要太早硬切）
    func findPause(_ a: [Float]) -> Int? {
        let frame = 800  // 50ms
        let n = a.count / frame
        guard n > 40 else { return nil }
        let levels = (0..<n).map { rms(a[($0 * frame)..<(($0 + 1) * frame)]) }
        let thresh = max(0.004, (levels.max() ?? 0) * 0.1)
        let minFrame = 40  // 2 秒
        func lastRun(_ minLen: Int) -> Int? {
            var best: Int?, runStart: Int?
            for i in 0...n {
                if i < n && levels[i] < thresh {
                    if runStart == nil { runStart = i }
                } else if let r = runStart {
                    if i - r >= minLen, (r + i) / 2 >= minFrame { best = (r + i) / 2 * frame }
                    runStart = nil
                }
            }
            return best
        }
        let seconds = Double(a.count) / SR
        if let c = lastRun(8) { return c }
        if seconds >= 10, let c = lastRun(5) { return c }
        if seconds >= 20 {
            // 4 個 frame（0.2 秒）平均音量最低的地方
            var bestI = minFrame, bestV = Float.infinity
            for i in minFrame..<(n - 4) {
                let v = levels[i..<(i + 4)].reduce(0, +)
                if v < bestV { bestV = v; bestI = i + 2 }
            }
            return bestI * frame
        }
        return nil
    }

    func send(_ a: [Float], start: Int, completion: (([(start: Int, text: String)]) -> Void)? = nil) {
        inFlight = true
        q.async {
            // 真正有說話的時間不到 0.3 秒就不送：只有雜音時 Whisper 會幻聽，常把上一句重複一遍
            let speech = stride(from: 0, to: a.count - 800, by: 800).filter { rms(a[$0..<($0 + 800)]) > 0.03 }.count
            if speech >= 6 {
                let prev = self.lines.last?.text ?? ""
                let context = String(prev.suffix(40))
                if let raw = self.server.transcribe(a, prompt: initialPrompt + context) {
                    let t = cleanText(raw)
                    let core = t.trimmingCharacters(in: CharacterSet(charactersIn: "，。、？！,.?! "))
                    let repeated = !core.isEmpty && core.count <= 15 && prev.contains(core)
                    if !core.isEmpty && !repeated { self.lines.append((start, t)) }
                }
            }
            let snapshot = self.lines
            DispatchQueue.main.async {
                self.inFlight = false
                self.onUpdate?(snapshot.map(\.text))
                completion?(snapshot)
            }
        }
    }
}

/// 備援：伺服器沒準備好時，用 whisper-cli 一次轉完整段
func transcribeWithCLI(_ samples: [Float]) -> String? {
    let wav = tmpDir.appendingPathComponent("whisper.wav")
    guard (try? wavData(samples).write(to: wav)) != nil else { return nil }
    let (code, out) = run(tool("whisper-cli"), ["-m", modelPath, "-f", wav.path, "-l", "zh", "-nt", "--prompt", initialPrompt])
    try? fm.removeItem(at: wav)
    return code == 0 ? cleanText(out) : nil
}

// MARK: - 懸浮視窗

/// 可以直接用滑鼠拖到其他 App 的檔案小方塊（例如拖進聊天視窗或上傳欄位）
final class FileDragView: NSView, NSDraggingSource {
    let icon = NSImageView()
    let label = NSTextField(labelWithString: "")
    var url: URL? {
        didSet {
            isHidden = url == nil
            if let url {
                let img = NSWorkspace.shared.icon(forFile: url.path)
                img.size = NSSize(width: 18, height: 18)
                icon.image = img
            }
        }
    }

    init(frame: NSRect, title: String) {
        super.init(frame: frame)
        wantsLayer = true
        layer?.cornerRadius = 6
        layer?.backgroundColor = NSColor.quaternaryLabelColor.cgColor
        icon.frame = NSRect(x: 5, y: 3, width: 18, height: 18)
        addSubview(icon)
        label.stringValue = title
        label.font = .systemFont(ofSize: 12, weight: .medium)
        label.frame = NSRect(x: 26, y: 4, width: frame.width - 30, height: 16)
        addSubview(label)
        toolTip = "按住拖到其他 App 或桌面"
        isHidden = true
    }
    required init?(coder: NSCoder) { fatalError() }

    override var mouseDownCanMoveWindow: Bool { false }
    override func resetCursorRects() { addCursorRect(bounds, cursor: .openHand) }
    override func mouseDown(with event: NSEvent) {}
    override func mouseDragged(with event: NSEvent) {
        guard let url else { return }
        let item = NSDraggingItem(pasteboardWriter: url as NSURL)
        let img = NSWorkspace.shared.icon(forFile: url.path)
        img.size = NSSize(width: 40, height: 40)
        let p = convert(event.locationInWindow, from: nil)
        item.setDraggingFrame(NSRect(x: p.x - 20, y: p.y - 20, width: 40, height: 40), contents: img)
        beginDraggingSession(with: [item], event: event, source: self)
    }
    func draggingSession(_ session: NSDraggingSession, sourceOperationMaskFor context: NSDraggingContext) -> NSDragOperation {
        .copy
    }
}

final class Panel: NSPanel {
    override var canBecomeKey: Bool { false }   // 不搶會議軟體的焦點
}

final class AppDelegate: NSObject, NSApplicationDelegate {
    var panel: Panel!
    let button = NSButton()
    let label = NSTextField(labelWithString: "")
    let recorder = MeetingRecorder()
    let server = WhisperServer()
    var live: LiveTranscriber?
    // 文字小視窗
    var textPanel: Panel!
    let textView = NSTextView()
    let copyButton = NSButton(title: "複製", target: nil, action: nil)
    let mp3Drag = FileDragView(frame: NSRect(x: 70, y: 158, width: 150, height: 24), title: "mp3（拖曳）")
    var lastText = ""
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
        buildTextPanel()
        if !fm.fileExists(atPath: modelPath) {
            setIdle("找不到 Whisper 模型")
        } else {
            setBusy("模型載入中…")
            server.start { ok in
                DispatchQueue.main.async {
                    guard !self.recording, !self.busy else { return }
                    ok ? self.setIdle(idleText) : self.setIdle("模型常駐失敗，改用一般模式", color: .systemOrange)
                }
            }
        }
    }

    func applicationWillTerminate(_ n: Notification) { server.stop() }

    // MARK: 文字小視窗
    func buildTextPanel() {
        textPanel = Panel(contentRect: NSRect(x: 0, y: 0, width: 380, height: 190),
                          styleMask: [.nonactivatingPanel, .borderless], backing: .buffered, defer: false)
        textPanel.level = .floating
        textPanel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        textPanel.backgroundColor = .clear
        textPanel.isOpaque = false
        textPanel.hasShadow = true

        let bg = NSVisualEffectView(frame: NSRect(x: 0, y: 0, width: 380, height: 190))
        bg.material = .hudWindow
        bg.state = .active
        bg.wantsLayer = true
        bg.layer?.cornerRadius = 14
        bg.layer?.masksToBounds = true
        textPanel.contentView = bg

        let title = NSTextField(labelWithString: "逐字稿")
        title.font = .systemFont(ofSize: 12, weight: .semibold)
        title.textColor = .secondaryLabelColor
        title.frame = NSRect(x: 14, y: 162, width: 50, height: 18)
        bg.addSubview(title)
        bg.addSubview(mp3Drag)

        copyButton.bezelStyle = .rounded
        copyButton.controlSize = .small
        copyButton.target = self
        copyButton.action = #selector(copyText)
        copyButton.frame = NSRect(x: 268, y: 158, width: 64, height: 24)
        bg.addSubview(copyButton)

        let close = NSButton(title: "✕", target: self, action: #selector(hideText))
        close.isBordered = false
        close.font = .systemFont(ofSize: 13)
        close.frame = NSRect(x: 338, y: 158, width: 30, height: 24)
        bg.addSubview(close)

        let scroll = NSScrollView(frame: NSRect(x: 10, y: 10, width: 360, height: 144))
        scroll.hasVerticalScroller = true
        scroll.drawsBackground = false
        scroll.borderType = .noBorder
        textView.frame = scroll.contentView.bounds
        textView.autoresizingMask = [.width]
        textView.isEditable = false
        textView.isSelectable = true
        textView.drawsBackground = false
        textView.font = .systemFont(ofSize: 15)
        textView.textColor = .labelColor
        textView.textContainerInset = NSSize(width: 4, height: 4)
        scroll.documentView = textView
        bg.addSubview(scroll)

        NotificationCenter.default.addObserver(forName: NSWindow.didMoveNotification, object: panel, queue: .main) { [weak self] _ in
            self?.placeTextPanel()
        }
    }

    /// 放在懸浮按鈕正下方；太靠螢幕底部就放上方
    func placeTextPanel() {
        guard let textPanel, let screen = panel.screen?.visibleFrame else { return }
        let f = panel.frame
        var y = f.minY - 8 - textPanel.frame.height
        if y < screen.minY { y = f.maxY + 8 }
        let x = min(max(f.minX, screen.minX), screen.maxX - textPanel.frame.width)
        textPanel.setFrameOrigin(NSPoint(x: x, y: y))
    }

    func showText(_ text: String, placeholder: Bool = false) {
        textView.string = text
        textView.textColor = placeholder ? .secondaryLabelColor : .labelColor
        textView.scrollToEndOfDocument(nil)
        copyButton.isEnabled = !placeholder && !text.isEmpty
        placeTextPanel()
        textPanel.orderFrontRegardless()
    }

    @objc func hideText() { textPanel.orderOut(nil) }

    @objc func copyText() {
        guard !lastText.isEmpty else { return }
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(lastText, forType: .string)
        copyButton.title = "已複製"
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) { [weak self] in self?.copyButton.title = "複製" }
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

        setIdle(idleText)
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
                let lt = LiveTranscriber(server: server, recorder: recorder)
                lt.onUpdate = { [weak self] lines in
                    guard let self, self.recording else { return }
                    self.showText(lines.isEmpty ? "聆聽中…" : joinChunks(lines), placeholder: lines.isEmpty)
                }
                live = lt
                lastText = ""
                mp3Drag.url = nil
                showText("聆聽中…", placeholder: true)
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
        label.stringValue = String(format: "● 錄音中 %d:%02d", s / 60, s % 60)
        live?.tick()
    }

    func stop() {
        recording = false
        busy = true
        timer?.invalidate()
        setBusy("轉文字中…")
        let name = { let f = DateFormatter(); f.dateFormat = "yyyy-MM-dd HH.mm.ss"; return f.string(from: startedAt) }()
        let mp3 = outDir.appendingPathComponent(name + ".mp3")
        let txt = outDir.appendingPathComponent(name + ".txt")
        let live = self.live
        let from = live?.chunkStart ?? 0
        Task.detached { [self] in
            let files = await recorder.stop()
            let rest = recorder.snapshot(from: from, all: true)
            if let live, server.ready {
                // 只剩最後一段要轉
                await MainActor.run {
                    live.send(rest, start: from) { lines in self.finish(lines, files: files, mp3: mp3, txt: txt) }
                }
            } else {
                // 備援：模型還沒常駐好，整段用 whisper-cli 轉
                let all = recorder.snapshot(from: 0, all: true)
                let text = transcribeWithCLI(all)
                await MainActor.run {
                    self.finish(text.map { $0.isEmpty ? [] : [(0, $0)] } ?? [], files: files, mp3: mp3, txt: txt,
                                failed: text == nil)
                }
            }
        }
    }

    /// 先顯示文字（最重要），再在背景存 mp3 和 txt
    func finish(_ lines: [(start: Int, text: String)], files: [URL], mp3: URL, txt: URL, failed: Bool = false) {
        var lines = lines
        if var last = lines.last?.text {  // 整段最後的逗號、空白改成句號
            while let c = last.last, "，、, \n".contains(c) { last.removeLast() }
            if let c = last.last, !"。？！?!".contains(c) { last += "。" }
            lines[lines.count - 1].text = last
        }
        let text = joinChunks(lines.map(\.text))  // 段落是在停頓處切的，接成一段比較好讀
        lastText = text
        if failed {
            showText("轉文字失敗，錄音仍會存成 mp3。", placeholder: true)
            setBusy("存 mp3…")
        } else if text.isEmpty {
            showText("沒聽到內容", placeholder: true)
            setBusy("存 mp3…")
        } else {
            showText(text)
            NSPasteboard.general.clearContents()
            NSPasteboard.general.setString(text, forType: .string)
            setBusy("✓ 已複製，存檔中…")
        }
        let stamped = lines.map { l -> String in
            let sec = Int(Double(l.start) / SR)
            return String(format: "[%02d:%02d] ", sec / 60, sec % 60) + l.text
        }.joined(separator: "\n")
        DispatchQueue.global().async {
            if !stamped.isEmpty { try? stamped.write(to: txt, atomically: true, encoding: .utf8) }
            let ok = !files.isEmpty && makeMP3(files, to: mp3)
            files.forEach { try? fm.removeItem(at: $0) }
            DispatchQueue.main.async {
                if ok { self.mp3Drag.url = mp3 }
                if !ok { self.done("mp3 儲存失敗", .systemRed) }
                else if failed { self.done("mp3 已存，轉文字失敗", .systemOrange) }
                else { self.done(text.isEmpty ? "✓ mp3 已存" : "✓ 已複製逐字稿", .systemGreen) }
            }
        }
    }

    func done(_ msg: String, _ color: NSColor) {
        busy = false
        setIdle(msg, color: color)
        DispatchQueue.main.asyncAfter(deadline: .now() + 5) { [weak self] in
            guard let self, !self.recording, !self.busy else { return }
            self.setIdle(idleText)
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
