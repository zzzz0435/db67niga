"""FloatRec 共用核心（不分平台）：混音、輸出 mp3、Whisper 轉逐字稿（含邊錄邊轉）。

轉文字用 whisper.cpp 的 whisper-server（Vulkan：AMD／NVIDIA／Intel 顯示卡都能用，沒有就用 CPU），
模型常駐在顯示卡上，所以每一小段只要零點幾秒。whisper-server 用 build_whisper.ps1 編譯到 whisper/。

自我測試：python core.py --selftest 系統聲音.wav 麥克風.wav [--model base]
"""
import io
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
import wave
from pathlib import Path

import numpy as np

SR = 16000  # 錄音、混音、轉文字一律用 16kHz 單聲道
MODEL = "large-v3-turbo"
HERE = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
# 共用設定：repo 的 shared/（打包後在 exe 旁的 _internal/shared）
SHARED = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent)) / "shared"
WHISPER_EXE = HERE / "whisper" / "whisper-server.exe"
MODEL_DIR = Path.home() / ".cache" / "FloatRec"
MODEL_URL = "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-{}.bin"


def config_lines(name: str) -> list[str]:
    try:
        text = (SHARED / name).read_text(encoding="utf-8")
    except OSError:
        return []
    return [l.strip() for l in text.splitlines() if l.strip() and not l.strip().startswith("#")]


def build_prompt() -> str:
    base = "".join(config_lines("prompt.txt")) or "以下是繁體中文的會議內容，請使用標點符號。"
    words = config_lines("hotwords.txt")
    return base + ("相關詞彙：" + "、".join(words) + "。" if words else "")


def load_corrections() -> list[tuple[str, str]]:
    pairs = []
    for line in config_lines("corrections.tsv"):
        f = line.split("\t")
        if len(f) >= 2 and f[0]:
            pairs.append((f[0], f[1]))
    return pairs


PROMPT = build_prompt()
CORRECTIONS = load_corrections()
HALLUCINATIONS = ["字幕", "Amara", "訂閱", "订阅", "點贊", "点赞", "謝謝觀看", "谢谢观看", "感謝收看"]


class Resampler:
    """把任意取樣率的串流連續地轉成 16kHz（線性內插，跨 chunk 不斷相位）。"""

    def __init__(self, src_rate: int):
        self.ratio = src_rate / SR
        self.pos = 0.0
        self.buf = np.zeros(0, np.float32)

    def __call__(self, x: np.ndarray) -> np.ndarray:
        self.buf = np.concatenate([self.buf, x.astype(np.float32)])
        last = len(self.buf) - 1
        if last < self.pos:
            return np.zeros(0, np.float32)
        n = int((last - self.pos) / self.ratio) + 1
        idx = self.pos + np.arange(n) * self.ratio
        out = np.interp(idx, np.arange(len(self.buf)), self.buf).astype(np.float32)
        self.pos = idx[-1] + self.ratio
        drop = int(self.pos)
        self.buf = self.buf[drop:]
        self.pos -= drop
        return out


def mix_to_mp3(wavs: list[Path], mp3: Path, mix_wav: Path, block: int = SR * 10) -> None:
    """把多個 16kHz 單聲道 wav 疊在一起，輸出 mp3 和給 Whisper 用的混音 wav。"""
    import lameenc

    readers = [wave.open(str(w), "rb") for w in wavs]
    enc = lameenc.Encoder()
    enc.set_bit_rate(48)
    enc.set_in_sample_rate(SR)
    enc.set_channels(1)
    enc.set_quality(2)
    try:
        with open(mp3, "wb") as out, wave.open(str(mix_wav), "wb") as mw:
            mw.setnchannels(1)
            mw.setsampwidth(2)
            mw.setframerate(SR)
            while True:
                parts = [np.frombuffer(r.readframes(block), np.int16).astype(np.int32) for r in readers]
                n = max(len(p) for p in parts)
                if n == 0:
                    break
                mix = np.zeros(n, np.int32)
                for p in parts:
                    mix[: len(p)] += p
                pcm = np.clip(mix, -31000, 31000).astype(np.int16).tobytes()
                mw.writeframes(pcm)
                out.write(enc.encode(pcm))
            out.write(enc.flush())
    finally:
        for r in readers:
            r.close()


def cleanup(text: str, cc) -> str:
    # whisper-server 偶爾把全形標點切成兩半變成「\ufffd」：夾在中文字之間當逗號，其他去掉
    t = re.sub(r"(?<=[\u4e00-\u9fff])\ufffd+(?=[\u4e00-\u9fff])", "，", text).replace("\ufffd", "")
    t = cc.convert(t.strip())  # 漏出的簡體字 → 繁體
    for h, f in [(",", "，"), ("?", "？"), ("!", "！"), (":", "："), (";", "；")]:
        t = re.sub(r"(?<=[\u4e00-\u9fff])" + re.escape(h) + r"\s*", f, t)
    t = re.sub(r"^[\u4e00-\u9fff]{2,4}[：:]\s*", "", t)  # Whisper 自己加的說話者標籤，如「記者：」
    for wrong, right in CORRECTIONS:
        t = t.replace(wrong, right)
    return t


def join_chunks(texts: list[str]) -> str:
    """接成一段好讀的文字；段落交界常出現「，。」這種連續標點，只留第一個。"""
    return re.sub(r"([，。、？！])[，。、？！]+", r"\1", "".join(texts))


def end_sentence(text: str) -> str:
    """整份逐字稿最後的逗號改成句號。"""
    t = text.rstrip("，、, \n")
    return t + "。" if t and t[-1] not in "。？！?!" else t


def ensure_model(name: str, status=print) -> Path:
    """模型不在就從 Hugging Face 下載（和 Mac 版用同一個 ggml 檔）。"""
    path = MODEL_DIR / f"ggml-{name}.bin"
    if path.exists():
        return path
    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(".part")
    with urllib.request.urlopen(MODEL_URL.format(name), timeout=60) as r, open(part, "wb") as f:
        total, done = int(r.headers.get("Content-Length", 0)), 0
        while chunk := r.read(1 << 20):
            f.write(chunk)
            done += len(chunk)
            if total:
                status(f"下載模型 {done * 100 // total}%")
    if total and done != total:
        raise RuntimeError("模型下載不完整")
    part.replace(path)  # 下載完才改名，中斷的話下次會重抓
    return path


def _kill_with_parent(proc: subprocess.Popen) -> None:
    """Windows：FloatRec 被強制關掉時也一起結束 whisper-server，不然會一直佔著顯示卡記憶體。"""
    if os.name != "nt":
        return
    import ctypes

    k = ctypes.windll.kernel32
    k.CreateJobObjectW.restype = ctypes.c_void_p
    job = k.CreateJobObjectW(None, None)
    info = (ctypes.c_byte * 144)()  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION（x64）
    ctypes.c_uint32.from_buffer(info, 16).value = 0x2000  # LimitFlags = KILL_ON_JOB_CLOSE
    k.SetInformationJobObject(ctypes.c_void_p(job), 9, info, ctypes.sizeof(info))
    k.AssignProcessToJobObject(ctypes.c_void_p(job), ctypes.c_void_p(int(proc._handle)))
    proc._floatrec_job = job  # job handle 不能被回收，關掉時系統才會一起收掉子程序


class Whisper:
    """whisper-server 子程序：模型只載入一次，常駐在顯示卡上。"""

    def __init__(self, name: str = MODEL, status=print):
        model = ensure_model(name, status)
        status("載入模型到顯示卡…")
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        MODEL_DIR.mkdir(parents=True, exist_ok=True)
        self.log = MODEL_DIR / "whisper-server.log"
        self.proc = subprocess.Popen(
            [str(WHISPER_EXE), "-m", str(model), "-l", "zh", "--host", "127.0.0.1", "--port", str(self.port),
             "-t", str(max(4, (os.cpu_count() or 8) - 2))],
            stdout=open(self.log, "wb"), stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        _kill_with_parent(self.proc)
        self.lock = threading.Lock()
        deadline = time.monotonic() + 300
        while True:
            if self.proc.poll() is not None:
                raise RuntimeError(f"whisper-server 結束了，請看 {self.log}")
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{self.port}/", timeout=2).close()
                break
            except OSError:
                if time.monotonic() > deadline:
                    self.close()
                    raise RuntimeError("whisper-server 啟動逾時")
                time.sleep(0.3)
        self.segments(np.zeros(SR, np.float32), "")  # 暖機：第一次錄音才會和之後一樣快

    @property
    def device(self) -> str:
        """從 log 找出實際用的是哪張顯示卡（給狀態列顯示）。"""
        log = self.log.read_text(encoding="utf-8", errors="replace")
        m = re.search(r"ggml_vulkan: 0 = ([^|(\n]+)", log)
        return m.group(1).strip() if m else "CPU"

    def segments(self, audio: np.ndarray, prompt: str) -> list[tuple[float, str]]:
        """送一段 16kHz float 音訊，回傳 [(開始秒數, 文字)…]。"""
        wav = io.BytesIO()
        with wave.open(wav, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(SR)
            w.writeframes((np.clip(audio, -1, 1) * 32767).astype(np.int16).tobytes())
        b = uuid.uuid4().hex
        fields = {"response_format": "verbose_json", "language": "zh", "temperature": "0.0", "prompt": prompt}
        body = b"".join(
            f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode() for k, v in fields.items()
        ) + f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="a.wav"\r\n' \
            f"Content-Type: audio/wav\r\n\r\n".encode() + wav.getvalue() + f"\r\n--{b}--\r\n".encode()
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/inference", body,
                                     {"Content-Type": f"multipart/form-data; boundary={b}"})
        with self.lock, urllib.request.urlopen(req, timeout=600) as r:
            res = json.loads(r.read().decode("utf-8", "replace"))
        if "error" in res:
            raise RuntimeError(res["error"])
        return [(s["start"], s["text"]) for s in res.get("segments", [])]

    def close(self):
        if self.proc.poll() is None:
            self.proc.terminate()


MIN_CHUNK, MAX_CHUNK, PAUSE, SHORT_PAUSE = SR * 3, SR * 20, int(SR * 0.4), int(SR * 0.25)
FRAME = SR // 50  # 20ms
SILENT = 0.004  # 約 -48 dBFS，整段都比這小就當沒聲音，不送去辨識（避免 Whisper 對著靜音亂編字幕）


def find_cut(x: np.ndarray, final: bool = False) -> int | None:
    """決定這段音訊要切在哪裡：找最後一個「說話後停頓」的中間；太長就切在最安靜處。"""
    n = len(x)
    if final and n <= MAX_CHUNK:
        return n or None
    if n < MIN_CHUNK:
        return None
    rms = np.sqrt(np.mean(x[: n // FRAME * FRAME].reshape(-1, FRAME) ** 2, axis=1))
    if (rms < SILENT).all():
        return n  # 整段都安靜：直接丟掉（有一點聲音就不能丟，可能是剛開口的第一個字）
    quiet = rms < max(SILENT, 0.15 * np.percentile(rms, 90))
    for pause in (PAUSE, SHORT_PAUSE) if n >= SR * 10 else (PAUSE,):  # 超過 10 秒，短一點的停頓也算
        need, run = pause // FRAME, 0
        for i in range(len(quiet) - 1, MIN_CHUNK // FRAME - 1, -1):  # 從後面往前找
            run = run + 1 if quiet[i] else 0
            if run >= need:
                return (i + need // 2) * FRAME
    if n >= MAX_CHUNK:
        w = SR // 5  # 太久沒停頓（一直講）：切在最後 5 秒內最安靜的 0.2 秒
        tail = rms[(n - SR * 5) // FRAME :]
        smooth = np.convolve(tail, np.ones(w // FRAME), "same")
        return n - SR * 5 + int(np.argmin(smooth)) * FRAME
    return None


class Live:
    """邊錄邊轉：各音軌依時間位置把音訊放進來（自動混音），遇到停頓就切一段送去辨識。"""

    def __init__(self, on_line=lambda text: None):
        from opencc import OpenCC

        self.cc = OpenCC("s2tw")
        self.on_line = on_line
        self.buf = np.zeros(0, np.float32)
        self.offset = 0  # buf[0] 在整場錄音中的樣本位置
        self.lines: list[tuple[int, str]] = []  # (開始秒數, 文字)
        self.last = ""  # 上一段的文字
        self.lock = threading.Lock()

    def add(self, start: int, x: np.ndarray):
        """start：這段音訊在整場錄音中的樣本位置。x：16kHz float（-1～1）。"""
        with self.lock:
            i = start - self.offset
            if i < 0:  # 這段時間已經送出去辨識了（極少見：音訊晚到太多），丟掉
                x, i = x[-i:], 0
            end = i + len(x)
            if end > len(self.buf):
                self.buf = np.concatenate([self.buf, np.zeros(end - len(self.buf), np.float32)])
            self.buf[i:end] += x

    def step(self, upto: int, whisper: "Whisper", final: bool = False) -> bool:
        """upto：到這個樣本位置為止的音訊都已經到齊。切出一段就辨識一段，回傳有沒有切。"""
        with self.lock:
            n = upto - self.offset
            if n > len(self.buf):
                self.buf = np.concatenate([self.buf, np.zeros(n - len(self.buf), np.float32)])
            cut = find_cut(self.buf[: max(n, 0)], final)
            if not cut:
                return False
            chunk, start = self.buf[:cut].copy(), self.offset
            self.buf, self.offset = self.buf[cut:], self.offset + cut
        frames = chunk[: len(chunk) // FRAME * FRAME].reshape(-1, FRAME)
        # 有聲音的時間不到 0.3 秒就不送：只有雜音時 Whisper 會幻聽。
        # Mac 版門檻是 0.03，Windows 的麥克風常比較小聲，用那個值會漏掉真的說話
        if np.count_nonzero(np.sqrt(np.mean(frames**2, axis=1)) > SILENT * 2) * FRAME < SR * 0.3:
            return True
        new: list[tuple[int, str]] = []
        for sec, text in whisper.segments(chunk, PROMPT + self.last[-60:]):  # 接上一段當上下文，斷句比較順
            text = cleanup(text, self.cc)
            if not text or (new and text == new[-1][1]):
                continue
            if len(text) < 30 and any(h in text for h in HALLUCINATIONS):
                continue
            new.append((int(start / SR + sec), text))
        chunk_text = "".join(t for _, t in new)
        core = chunk_text.strip("，。、？！,.?! ")
        if not core or (len(core) <= 15 and core in self.last):  # 短短一句又和上一段重複 → 幻聽
            return True
        self.last = chunk_text
        self.lines += new
        self.on_line(self.text())
        return True

    def text(self) -> str:
        """接成一段、不含時間戳（顯示和複製用）。"""
        return join_chunks([t for _, t in self.lines])

    def stamped(self) -> str:
        """每行「[時:分:秒] 文字」（存 txt 用）。"""
        return "\n".join(f"[{s // 3600:02d}:{s // 60 % 60:02d}:{s % 60:02d}] {t}" for s, t in self.lines)

    def finish(self, whisper: "Whisper") -> None:
        """把剩下還沒辨識的音訊全部轉完。"""
        with self.lock:
            end = self.offset + len(self.buf)
        while self.step(end, whisper, final=True):
            pass
        if self.lines:
            s, t = self.lines[-1]
            self.lines[-1] = (s, end_sentence(t))


def transcribe(whisper: Whisper, wav: Path) -> Live:
    """整個檔案轉文字（邊錄邊轉失敗時的備案，也給自我測試用）。"""
    with wave.open(str(wav), "rb") as w:
        audio = np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768
    live = Live()
    live.add(0, audio)
    pos = 0
    while pos < len(audio):  # 照錄音時的方式切段，結果和即時字幕一致
        pos = min(len(audio), pos + SR)
        while live.step(pos, whisper):
            pass
    live.finish(whisper)
    return live


def _check_find_cut():
    tone = lambda sec: (0.3 * np.sin(np.arange(int(SR * sec)) * 0.2)).astype(np.float32)
    quiet = lambda sec: np.zeros(int(SR * sec), np.float32)
    assert find_cut(tone(2)) is None, "太短不該切"
    cut = find_cut(np.concatenate([tone(4), quiet(0.6), tone(0.5)]))
    assert cut and SR * 4 <= cut <= SR * 4.6, f"應該切在停頓中間，實際 {cut / SR:.2f}s"
    assert find_cut(quiet(4)) == SR * 4, "整段靜音直接丟掉"
    assert find_cut(tone(10)) is None, "一直講但還沒到上限，繼續等"
    assert SR * 15 <= find_cut(tone(21)) <= SR * 21, "超過上限要強制切"
    assert find_cut(np.concatenate([quiet(3), tone(0.1)])) is None, "剛開口的第一個字不能丟掉"
    short = np.concatenate([tone(9), quiet(0.3), tone(1)])
    assert SR * 9 <= find_cut(short) <= SR * 9.3, "超過 10 秒，0.3 秒的停頓也要切"
    assert find_cut(short[SR * 2 :]) is None, "還沒 10 秒，0.3 秒的停頓不切"


class _FakeWhisper:
    """依序回傳準備好的文字，不用模型就能檢查文字整理。"""

    def __init__(self, *replies):
        self.replies = list(replies)

    def segments(self, audio, prompt):
        return [(0.0, self.replies.pop(0))]


def _check_live():
    tone = (0.3 * np.sin(np.arange(SR * 4) * 0.2)).astype(np.float32)
    chunk = np.concatenate([tone, np.zeros(SR, np.float32)])
    live = Live()
    fake = _FakeWhisper("今天討論預算\ufffd大家好，", "。大家好", "下週交報告，")
    for i in range(3):
        live.add(i * len(chunk), chunk)
        assert live.step((i + 1) * len(chunk), fake, final=True)
    live.finish(fake)
    # 半個標點變逗號、重複的短句丟掉、結尾變句號
    assert live.text() == "今天討論預算，大家好，下週交報告。", live.text()
    assert join_chunks(["好，", "。對"]) == "好，對"
    assert end_sentence("確認，") == "確認。" and end_sentence("好嗎？") == "好嗎？" and end_sentence("") == ""
    noise = Live()
    noise.add(0, np.concatenate([tone[: SR // 10], np.zeros(SR * 4, np.float32)]))
    noise.finish(_FakeWhisper())  # 只有 0.1 秒雜音：不該送去辨識（送了 pop 會丟例外）
    assert noise.text() == ""


def selftest(argv: list[str]) -> str:
    """argv：wav 檔路徑…［--model 名稱］。成功回傳逐字稿，失敗丟例外。"""
    import tempfile

    _check_find_cut()
    _check_live()
    model_name = MODEL
    if "--model" in argv:
        i = argv.index("--model")
        model_name = argv[i + 1]
        argv = argv[:i] + argv[i + 2 :]
    tmp = Path(tempfile.mkdtemp())
    mix_to_mp3([Path(a) for a in argv], tmp / "out.mp3", tmp / "mix.wav")
    assert (tmp / "out.mp3").stat().st_size > 1000, "mp3 太小"
    whisper = Whisper(model_name)
    try:
        t = time.monotonic()
        text = transcribe(whisper, tmp / "mix.wav").stamped()
        print(f"裝置：{whisper.device}，轉文字 {time.monotonic() - t:.1f} 秒")
    finally:
        whisper.close()
    assert text.strip(), "逐字稿是空的"
    return text


if __name__ == "__main__":
    if sys.stdout:  # Windows 主控台預設不是 UTF-8，印中文會出錯
        sys.stdout.reconfigure(encoding="utf-8")
    if len(sys.argv) >= 3 and sys.argv[1] == "--selftest":
        print(selftest(sys.argv[2:]))
        print("SELFTEST OK")
    else:
        print(__doc__)
