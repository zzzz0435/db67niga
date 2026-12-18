"""FloatRec for Windows：會議錄音懸浮視窗。

按按鈕或 Ctrl+Alt+Space 開始／停止。同時錄電腦播放的聲音（WASAPI loopback，會議對方）
和麥克風（自己，可在右鍵選單關閉），結束後輸出 mp3 + 附時間戳的逐字稿 txt。
"""
import ctypes
import ctypes.wintypes as wt
import json
import os
import queue
import shutil
import threading
import time
import tkinter as tk
import wave
from datetime import datetime
from pathlib import Path

import numpy as np
import pyaudiowpatch as pyaudio

import core

APPDATA = Path(os.environ.get("APPDATA", Path.home())) / "FloatRec"
TMP = APPDATA / "tmp"
SETTINGS = APPDATA / "settings.json"
OUT_DIR = Path.home() / "Documents" / "FloatRec 會議錄音"
HOTKEY_TEXT = "Ctrl+Alt+Space"


# ---------------------------------------------------------------- 錄音

class Track:
    """一條錄音軌：轉成 16kHz 單聲道寫進 wav；沒聲音時 loopback 不送資料，要自己補靜音才不會錯位。"""

    def __init__(self, path: Path, src_rate: int, channels: int, t0: float, sink=None):
        self.path = path
        self.sink = sink  # 即時字幕：sink(樣本位置, 16kHz float 音訊)
        self.wav = wave.open(str(path), "wb")
        self.wav.setnchannels(1)
        self.wav.setsampwidth(2)
        self.wav.setframerate(core.SR)
        self.channels = channels
        self.resample = core.Resampler(src_rate)
        self.t0 = t0
        self.written = 0
        self.lock = threading.Lock()

    def push(self, data: bytes):
        x = np.frombuffer(data, np.int16).reshape(-1, self.channels).mean(axis=1)
        y = self.resample(x)
        with self.lock:
            if self.wav is None:
                return
            expected = int((time.monotonic() - self.t0) * core.SR) - len(y)
            gap = expected - self.written
            if gap > core.SR // 5:  # 落後超過 0.2 秒 → 補靜音
                self.wav.writeframes(np.zeros(gap, np.int16).tobytes())
                self.written += gap
            self.wav.writeframes(np.clip(y, -32768, 32767).astype(np.int16).tobytes())
            if self.sink:
                self.sink(self.written, y / 32768)
            self.written += len(y)

    def close(self):
        with self.lock:
            if self.wav:
                self.wav.close()
                self.wav = None


class Recorder:
    def __init__(self):
        self.pa = None
        self.streams = []
        self.tracks = []
        self.t0 = 0.0

    def start(self, include_mic: bool, sink=None):
        shutil.rmtree(TMP, ignore_errors=True)  # 上次失敗留下的 wav 不能混進這次
        TMP.mkdir(parents=True, exist_ok=True)
        try:
            self._open(include_mic, sink)
        except Exception:
            self.stop()  # 開到一半失敗：關掉已經開的串流，不然下次錄音會疊上舊的軌
            raise

    def _open(self, include_mic: bool, sink):
        self.pa = pyaudio.PyAudio()
        wasapi = self.pa.get_host_api_info_by_type(pyaudio.paWASAPI)
        speaker = self.pa.get_device_info_by_index(wasapi["defaultOutputDevice"])
        if not speaker.get("isLoopbackDevice"):
            for lb in self.pa.get_loopback_device_info_generator():
                if speaker["name"] in lb["name"]:
                    speaker = lb
                    break
            else:
                raise RuntimeError("找不到系統聲音的錄音裝置")
        devices = [("system", speaker)]
        if include_mic:
            try:
                devices.append(("mic", self.pa.get_device_info_by_index(wasapi["defaultInputDevice"])))
            except Exception:
                pass  # 沒有麥克風就只錄系統聲音
        self.t0 = t0 = time.monotonic()
        for name, dev in devices:
            rate, ch = int(dev["defaultSampleRate"]), max(1, int(dev["maxInputChannels"]))
            track = Track(TMP / f"{name}.wav", rate, ch, t0, sink)

            def callback(data, frames, info, status, track=track):
                track.push(data)
                return (None, pyaudio.paContinue)

            self.tracks.append(track)
            try:
                stream = self.pa.open(format=pyaudio.paInt16, channels=ch, rate=rate, input=True,
                                      input_device_index=dev["index"], frames_per_buffer=rate // 10,
                                      stream_callback=callback)
            except Exception:
                if name == "system":
                    raise
                continue  # 麥克風被隱私設定擋住或被佔用 → 只錄系統聲音
            self.streams.append(stream)

    def stop(self) -> list[Path]:
        for s in self.streams:
            try:
                s.stop_stream()
                s.close()
            except Exception:
                pass  # 裝置錄到一半被拔掉時會丟錯，wav 還是要收尾
        for t in self.tracks:
            t.close()
        if self.pa:
            self.pa.terminate()
        files = [t.path for t in self.tracks if t.path.exists() and t.path.stat().st_size > 44]
        self.streams, self.tracks, self.pa = [], [], None
        return files


# ---------------------------------------------------------------- 全域快捷鍵

def hotkey_thread(events: queue.Queue):
    user32 = ctypes.windll.user32
    MOD_ALT, MOD_CONTROL, MOD_NOREPEAT, VK_SPACE, WM_HOTKEY = 0x1, 0x2, 0x4000, 0x20, 0x0312
    if not user32.RegisterHotKey(None, 1, MOD_ALT | MOD_CONTROL | MOD_NOREPEAT, VK_SPACE):
        events.put(("status", f"{HOTKEY_TEXT} 已被其他程式佔用"))
        return
    msg = wt.MSG()
    while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
        if msg.message == WM_HOTKEY:
            events.put(("toggle", None))


# ---------------------------------------------------------------- 懸浮視窗

class App:
    BG, FG = "#2b2b2e", "#f2f2f2"
    W, H = 250, 48  # 平常
    CW, CH = 400, 106  # 錄音中（含字幕）

    def __init__(self):
        self.settings = self.load_settings()
        self.events: queue.Queue = queue.Queue()
        self.recorder = Recorder()
        self.recording = False
        self.busy = False
        self.started = 0.0
        self.whisper = None  # whisper-server（模型常駐顯示卡），程式一開就在背景載入
        self.whisper_done = threading.Event()
        self.live = None
        self.live_thread = None
        self.live_error = None

        self.root = root = tk.Tk()
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        root.configure(bg=self.BG)
        x, y = self.settings.get("pos", (root.winfo_screenwidth() - 280, 40))
        root.geometry(f"{self.W}x{self.H}+{x}+{y}")

        self.btn = tk.Canvas(root, width=36, height=36, bg=self.BG, highlightthickness=0, cursor="hand2")
        self.btn.place(x=7, y=6)
        self.btn.bind("<Button-1>", lambda e: self.toggle())
        self.label = tk.Label(root, bg=self.BG, fg=self.FG, font=("Microsoft JhengHei UI", 10, "bold"), anchor="w")
        self.label.place(x=50, y=13, width=192)
        # 錄音時視窗往下展開，顯示最新兩句即時字幕
        self.caption = tk.Label(root, bg=self.BG, fg="#d8d8d8", font=("Microsoft JhengHei UI", 10),
                                anchor="nw", justify="left", wraplength=self.CW - 24)
        self.caption.place(x=12, y=self.H, width=self.CW - 24, height=self.CH - self.H - 6)

        for w in (root, self.label, self.caption):
            w.bind("<ButtonPress-1>", self.drag_start)
            w.bind("<B1-Motion>", self.drag_move)
            w.bind("<ButtonRelease-1>", lambda e: self.save_settings())
            w.bind("<Button-3>", self.show_menu)
        self.btn.bind("<Button-3>", self.show_menu)

        self.mic_var = tk.BooleanVar(value=self.settings.get("include_mic", True))
        self.menu = tk.Menu(root, tearoff=0)
        self.menu.add_command(label="打開錄音資料夾", command=self.open_folder)
        self.menu.add_checkbutton(label="同時錄我的麥克風", variable=self.mic_var, command=self.save_settings)
        self.menu.add_separator()
        self.menu.add_command(label="結束 FloatRec", command=self.quit)

        self.set_idle(f"{HOTKEY_TEXT} 開始錄會議")
        threading.Thread(target=hotkey_thread, args=(self.events,), daemon=True).start()
        threading.Thread(target=self.load_whisper, daemon=True).start()
        root.after(100, self.poll)

    def load_whisper(self):
        try:
            self.whisper = core.Whisper(status=lambda t: self.events.put(("status", t)))
            self.events.put(("ready", self.whisper.device))
        except Exception as e:
            self.events.put(("status", f"轉文字引擎載入失敗：{e}"))
        finally:
            self.whisper_done.set()

    def resize(self, w: int, h: int):
        self.root.geometry(f"{w}x{h}+{self.root.winfo_x()}+{self.root.winfo_y()}")

    # --- 設定、拖曳、選單
    def load_settings(self) -> dict:
        try:
            return json.loads(SETTINGS.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def save_settings(self):
        APPDATA.mkdir(parents=True, exist_ok=True)
        self.settings.update(pos=(self.root.winfo_x(), self.root.winfo_y()), include_mic=self.mic_var.get())
        SETTINGS.write_text(json.dumps(self.settings), encoding="utf-8")

    def drag_start(self, e):
        self._dx, self._dy = e.x_root - self.root.winfo_x(), e.y_root - self.root.winfo_y()

    def drag_move(self, e):
        self.root.geometry(f"+{e.x_root - self._dx}+{e.y_root - self._dy}")

    def show_menu(self, e):
        self.menu.tk_popup(e.x_root, e.y_root)

    def open_folder(self):
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        os.startfile(OUT_DIR)

    def quit(self):
        if self.recording:
            self.recording = False
            self.recorder.stop()
        if self.whisper:
            self.whisper.close()
        self.save_settings()
        self.root.destroy()

    # --- 狀態顯示
    def draw_button(self, kind: str):
        c = self.btn
        c.delete("all")
        color = {"idle": "#ff453a", "rec": "#ff453a", "busy": "#ff9f0a"}[kind]
        c.create_oval(2, 2, 34, 34, fill=color, outline="")
        if kind == "idle":
            c.create_oval(11, 11, 25, 25, fill="white", outline="")
        elif kind == "rec":
            c.create_rectangle(12, 12, 24, 24, fill="white", outline="")
        else:
            for i, h in enumerate((6, 12, 8)):
                x = 12 + i * 5
                c.create_line(x, 18 - h, x, 18 + h, fill="white", width=3)

    def set_idle(self, text: str, color: str = None):
        self.draw_button("idle")
        self.label.config(text=text, fg=color or self.FG)

    def set_busy(self, text: str):
        self.draw_button("busy")
        self.label.config(text=text, fg=self.FG)

    # --- 主流程
    def poll(self):
        try:
            while True:
                kind, val = self.events.get_nowait()
                if kind == "toggle":
                    self.toggle()
                elif kind == "status":
                    self.set_busy(val) if self.busy else self.set_idle(val)
                elif kind == "done":
                    self.done(*val)
                elif kind == "caption":
                    self.captions = (getattr(self, "captions", []) + [val])[-2:]
                    self.caption.config(text="\n".join(self.captions))
                elif kind == "ready":
                    if not self.recording and not self.busy:
                        self.set_idle(f"✓ 轉文字用 {val}", "#30d158")
                        self.root.after(4000, lambda: (not self.recording and not self.busy)
                                        and self.set_idle(f"{HOTKEY_TEXT} 開始錄會議"))
        except queue.Empty:
            pass
        if self.recording:
            s = int(time.monotonic() - self.started)
            self.label.config(text=f"● 錄音中 {s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}")
        self.root.after(250, self.poll)

    def toggle(self):
        if self.busy:
            return
        self.stop() if self.recording else self.start()

    def start(self):
        self.live, self.live_error, self.captions = core.Live(lambda t: self.events.put(("caption", t))), None, []
        try:
            self.recorder.start(self.mic_var.get(), sink=self.live.add)
        except Exception as e:
            self.set_idle(f"無法錄音：{e}", "#ff9f0a")
            return
        self.recording = True
        self.started = time.monotonic()
        self.caption.config(text="（字幕會在講話停頓時出現）" if self.whisper else "（模型還在載入，停止後再轉文字）")
        self.resize(self.CW, self.CH)
        self.live_thread = threading.Thread(target=self.live_loop, args=(self.live, self.recorder.t0), daemon=True)
        self.live_thread.start()
        self.stamp = datetime.now().strftime("%Y-%m-%d %H.%M.%S")  # 同一分鐘錄兩次不會互相覆蓋
        self.draw_button("rec")
        self.label.config(fg="#ff6961")

    def live_loop(self, live: core.Live, t0: float):
        """錄音中：每 0.3 秒看一次，講話一停頓就把那段送去辨識。"""
        while self.recording:
            if self.whisper and not self.live_error:
                try:
                    upto = int((time.monotonic() - t0 - 0.5) * core.SR)  # 留 0.5 秒給還在路上的音訊
                    while self.recording and live.step(upto, self.whisper):
                        pass
                except Exception as e:  # GPU 出錯：錄音照常，停止後改成整段重轉
                    self.live_error = e
                    self.events.put(("caption", f"（即時字幕中斷：{e}）"))
            time.sleep(0.3)

    def stop(self):
        self.recording = False
        self.busy = True
        self.resize(self.W, self.H)
        self.set_busy("輸出 mp3…")
        try:
            files = self.recorder.stop()
        except Exception as e:  # 不擋下來的話 busy 永遠是 True，按鈕就再也按不動
            self.done(f"停止失敗：{e}", "#ff453a", None, "")
            return
        threading.Thread(target=self.process, args=(files, self.stamp, self.live), daemon=True).start()

    def process(self, files: list[Path], stamp: str, live: core.Live):
        """在背景執行：混音 → mp3 → 把還沒轉的最後一段轉完。"""
        status = lambda t: self.events.put(("status", t))
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        mp3, txt = OUT_DIR / f"{stamp}.mp3", OUT_DIR / f"{stamp}.txt"
        mix = TMP / "mix.wav"
        try:
            if not files:
                raise RuntimeError("沒有錄到聲音")
            core.mix_to_mp3(files, mp3, mix)
        except Exception as e:
            self.events.put(("done", (f"輸出失敗：{e}", "#ff453a", None, "")))
            return
        try:
            self.live_thread.join()
            if not self.whisper_done.is_set():
                status("等模型載入…")
                self.whisper_done.wait()
            if self.whisper is None:
                raise RuntimeError("轉文字引擎沒有載入")
            status("轉文字中…")
            if self.live_error:
                text = core.transcribe(self.whisper, mix)
            else:
                text = live.finish(self.whisper)
            txt.write_text(text, encoding="utf-8")
        except Exception as e:
            self.events.put(("done", ("mp3 已存，轉文字失敗", "#ff9f0a", mp3, "")))
            return
        finally:
            shutil.rmtree(TMP, ignore_errors=True)
        msg = "✓ 完成，逐字稿已複製" if text else "✓ mp3 已存（沒聽到內容）"
        self.events.put(("done", (msg, "#30d158", txt if text else mp3, text)))

    def done(self, msg: str, color: str, reveal: Path | None, text: str):
        self.busy = False
        if text:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
        self.set_idle(msg, color)
        if reveal:
            os.system(f'explorer /select,"{reveal}"')
        self.root.after(5000, lambda: (not self.recording and not self.busy)
                        and self.set_idle(f"{HOTKEY_TEXT} 開始錄會議"))


if __name__ == "__main__":
    import sys

    if len(sys.argv) >= 3 and sys.argv[1] == "--selftest":
        # 打包後的 exe 沒有主控台，結果寫進 selftest.log（給 CI 檢查用）
        log = Path("selftest.log")
        try:
            log.write_text(core.selftest(sys.argv[2:]) + "\nSELFTEST OK\n", encoding="utf-8")
            sys.exit(0)
        except Exception as e:
            log.write_text(f"SELFTEST FAILED: {e!r}\n", encoding="utf-8")
            sys.exit(1)
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # 高解析度螢幕不模糊
    except Exception:
        pass
    App().root.mainloop()
