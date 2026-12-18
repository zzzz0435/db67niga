"""FloatRec 共用核心（不分平台）：混音、輸出 mp3、Whisper 轉逐字稿。

自我測試：python core.py --selftest 系統聲音.wav 麥克風.wav [--model base]
"""
import re
import sys
import wave
from pathlib import Path

import numpy as np

SR = 16000  # 錄音、混音、轉文字一律用 16kHz 單聲道
MODEL = "large-v3-turbo"
# 共用設定：repo 的 shared/（打包後在 exe 旁的 _internal/shared）
SHARED = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent)) / "shared"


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
    t = cc.convert(text.strip())  # 漏出的簡體字 → 繁體
    for h, f in [(",", "，"), ("?", "？"), ("!", "！"), (":", "："), (";", "；")]:
        t = re.sub(r"(?<=[\u4e00-\u9fff])" + re.escape(h) + r"\s*", f, t)
    for wrong, right in CORRECTIONS:
        t = t.replace(wrong, right)
    return t


def load_model(name: str = MODEL, status=print):
    """有 NVIDIA 顯示卡就用 GPU，否則用 CPU（int8）。第一次會自動下載模型。"""
    from faster_whisper import WhisperModel

    status("載入模型（第一次會下載）…")
    try:
        import ctranslate2

        if ctranslate2.get_cuda_device_count() > 0:
            return WhisperModel(name, device="cuda", compute_type="float16")
    except Exception:
        pass
    return WhisperModel(name, device="cpu", compute_type="int8")


def transcribe(model, wav: Path, progress=lambda pct: None) -> str:
    """回傳逐字稿，每行「[時:分:秒] 文字」。"""
    from opencc import OpenCC

    cc = OpenCC("s2tw")
    with wave.open(str(wav), "rb") as w:  # 自己讀 16kHz wav，不靠 PyAV 解碼
        audio = np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768
    segments, info = model.transcribe(
        audio, language="zh", initial_prompt=PROMPT, vad_filter=True, beam_size=5,
    )
    lines, last = [], ""
    for seg in segments:
        if info.duration:
            progress(min(99, int(seg.end / info.duration * 100)))
        text = cleanup(seg.text, cc)
        if not text or text == last:
            continue
        if len(text) < 30 and any(h in text for h in HALLUCINATIONS):
            continue
        last = text
        s = int(seg.start)
        lines.append(f"[{s // 3600:02d}:{s // 60 % 60:02d}:{s % 60:02d}] {text}")
    progress(100)
    return "\n".join(lines)


def selftest(argv: list[str]) -> str:
    """argv：wav 檔路徑…［--model 名稱］。成功回傳逐字稿，失敗丟例外。"""
    import tempfile

    model_name = MODEL
    if "--model" in argv:
        i = argv.index("--model")
        model_name = argv[i + 1]
        argv = argv[:i] + argv[i + 2 :]
    tmp = Path(tempfile.mkdtemp())
    mix_to_mp3([Path(a) for a in argv], tmp / "out.mp3", tmp / "mix.wav")
    assert (tmp / "out.mp3").stat().st_size > 1000, "mp3 太小"
    text = transcribe(load_model(model_name), tmp / "mix.wav")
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
