"""FloatRec for Windows：會議錄音懸浮視窗。

按按鈕或 Ctrl+Alt+Space 開始／停止。同時錄電腦播放的聲音（WASAPI loopback，會議對方）
和麥克風（自己，可在右鍵選單關閉）。錄音中逐字稿即時顯示在下方的小視窗，停止後自動複製，
並存成 mp3 + 附時間戳的 txt。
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
import uuid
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


# ---------------------------------------------------------------- Windows 視窗與拖曳

def no_activate(win):
    """點視窗時不搶會議軟體的焦點。"""
    u = ctypes.windll.user32
    win.update_idletasks()
    hwnd = wt.HWND(u.GetAncestor(wt.HWND(win.winfo_id()), 2))  # GA_ROOT
    u.SetWindowLongW(hwnd, -20, u.GetWindowLongW(hwnd, -20) | 0x08000000)  # WS_EX_NOACTIVATE


def work_area(win) -> tuple[int, int, int, int]:
    """視窗所在螢幕的可用範圍（扣掉工作列）：左、上、右、下。"""
    class MonitorInfo(ctypes.Structure):
        _fields_ = [("size", wt.DWORD), ("monitor", wt.RECT), ("work", wt.RECT), ("flags", wt.DWORD)]

    u = ctypes.windll.user32
    u.MonitorFromWindow.restype = wt.HMONITOR
    info = MonitorInfo(size=ctypes.sizeof(MonitorInfo))
    u.GetMonitorInfoW(wt.HMONITOR(u.MonitorFromWindow(wt.HWND(win.winfo_id()), 2)), ctypes.byref(info))
    return info.work.left, info.work.top, info.work.right, info.work.bottom


def drag_file(win, path: Path):
    """用 Windows Shell 把檔案拖到其他程式（只允許複製），放開滑鼠才返回。"""
    guid = lambda g: (ctypes.c_byte * 16).from_buffer_copy(uuid.UUID(g).bytes_le)
    ole, shell = ctypes.OleDLL("ole32"), ctypes.OleDLL("shell32")
    release = lambda p: ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(
        ctypes.cast(ctypes.cast(p, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))[2])(p)
    ole.OleInitialize(None)
    item, data = ctypes.c_void_p(), ctypes.c_void_p()
    try:
        shell.SHCreateItemFromParsingName(ctypes.c_wchar_p(str(path)), None,
                                          guid("43826d1e-e718-42ee-bc55-a1e261c37bfe"), ctypes.byref(item))
        vtable = ctypes.cast(ctypes.cast(item, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))
        # IShellItem::BindToHandler(BHID_DataObject) → IDataObject
        ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                           ctypes.c_void_p)(vtable[3])(
            item, None, guid("b8c0bd9f-ed24-455c-83e6-d5390c4fe8c4"),
            guid("0000010e-0000-0000-c000-000000000046"), ctypes.addressof(data))
        ctypes.windll.user32.ReleaseCapture()  # Tk 按下滑鼠時抓著游標，要先放掉
        shell.SHDoDragDrop(wt.HWND(win.winfo_id()), data, None, 1, ctypes.byref(wt.DWORD()))  # 1 = 複製
    finally:
        for p in (data, item):
            if p:
                release(p)
        ole.OleUninitialize()


# ---------------------------------------------------------------- 懸浮視窗

class App:
    BG, FG = "#2b2b2e", "#f2f2f2"
    W, H = 250, 48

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

        for w in (root, self.label):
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

        self.build_text_panel()
        root.bind("<Map>", lambda e: no_activate(root))  # 太早設會在視窗出現時被 Tk 重設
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

    # --- 逐字稿小視窗
    def build_text_panel(self):
        self.last_text, self.mp3 = "", None
        self.panel = panel = tk.Toplevel(self.root, bg=self.BG)
        panel.withdraw()
        panel.overrideredirect(True)
        panel.attributes("-topmost", True)
        font = ("Microsoft JhengHei UI", 9)
        style = dict(bg="#46464a", fg=self.FG, font=font, padx=8, pady=2)
        button = dict(style, relief="flat", bd=0, activebackground="#5a5a5f", activeforeground=self.FG,
                      disabledforeground="#8a8a8e", takefocus=0)
        head = tk.Frame(panel, bg=self.BG)
        head.pack(fill="x", padx=10, pady=(8, 4))
        tk.Label(head, text="逐字稿", bg=self.BG, fg="#a8a8ac", font=font).pack(side="left")
        self.mp3_drag = tk.Label(head, text="♪ mp3（拖曳）", cursor="hand2", **style)  # 存好 mp3 才顯示
        self.mp3_drag.bind("<B1-Motion>", self.drag_mp3)
        tk.Button(head, text="✕", command=panel.withdraw, **button).pack(side="right")
        self.copy_btn = tk.Button(head, text="複製", command=self.copy_text, **button)
        self.copy_btn.pack(side="right", padx=6)
        body = tk.Frame(panel, bg=self.BG)
        body.pack(fill="both", expand=True, padx=(10, 4), pady=(0, 8))
        bar = tk.Scrollbar(body)
        bar.pack(side="right", fill="y")
        self.text = tk.Text(body, bg=self.BG, fg=self.FG, font=("Microsoft JhengHei UI", 11), wrap="char", bd=0,
                            highlightthickness=0, state="disabled", cursor="arrow", yscrollcommand=bar.set,
                            width=1, height=1)
        self.text.pack(side="left", fill="both", expand=True)
        bar.config(command=self.text.yview)
        no_activate(panel)

    def place_text_panel(self):
        """放在懸浮按鈕正下方；太靠螢幕底部就放上方。"""
        scale = self.root.winfo_fpixels("1i") / 96
        w, h = int(380 * scale), int(190 * scale)
        left, top, right, bottom = work_area(self.root)
        x, y = self.root.winfo_x(), self.root.winfo_y()
        below = y + self.H + 8
        self.panel.geometry(f"{w}x{h}+{max(left, min(x, right - w))}+{below if below + h <= bottom else y - 8 - h}")

    def show_text(self, text: str, placeholder: bool = False):
        self.text.config(state="normal", fg="#a8a8ac" if placeholder else self.FG)
        self.text.delete("1.0", "end")
        self.text.insert("1.0", text)
        self.text.config(state="disabled")
        self.text.see("end")
        self.last_text = "" if placeholder else text
        self.copy_btn.config(state="normal" if self.last_text else "disabled")
        self.place_text_panel()
        self.panel.deiconify()

    def set_clipboard(self, text: str):
        self.root.clipboard_clear()
        self.root.clipboard_append(text)

    def copy_text(self):
        self.set_clipboard(self.last_text)
        self.copy_btn.config(text="已複製")
        self.root.after(1500, lambda: self.copy_btn.config(text="複製"))

    def set_mp3(self, path: Path | None):
        self.mp3 = path
        self.mp3_drag.pack(side="left", padx=8) if path else self.mp3_drag.pack_forget()

    def drag_mp3(self, e):
        if not self.mp3:
            return
        try:
            drag_file(self.mp3_drag, self.mp3)
        except OSError:  # 例如檔案已經被刪掉或搬走
            self.set_idle("找不到 mp3 檔", "#ff9f0a")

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
        if self.panel.winfo_viewable():
            self.root.update_idletasks()
            self.place_text_panel()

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
        self.whisper_done.set()  # 正在存檔的話不要再等模型，存完 mp3 就結束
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
                    if not self.recording:
                        self.set_busy(val) if self.busy else self.set_idle(val)
                elif kind == "done":
                    self.done(*val)
                elif kind == "caption":
                    if self.recording:
                        self.show_text(*val)
                elif kind == "text":  # 停止後的全文：先給文字，mp3 還在背景存
                    if val:
                        self.show_text(val)
                        self.set_clipboard(val)
                        self.set_busy("✓ 已複製，存檔中…")
                    else:
                        self.show_text("沒聽到內容" if val == "" else "轉文字失敗，錄音仍會存成 mp3。", True)
                        self.set_busy("存 mp3…")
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
        self.live, self.live_error = core.Live(lambda t: self.events.put(("caption", (t,)))), None
        try:
            self.recorder.start(self.mic_var.get(), sink=self.live.add)
        except Exception as e:
            self.set_idle(f"無法錄音：{e}", "#ff9f0a")
            return
        self.recording = True
        self.started = time.monotonic()
        self.set_mp3(None)
        self.show_text("聆聽中…" if self.whisper else "模型載入中，載好後會自動開始轉文字…", True)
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
                    self.events.put(("caption", ("即時轉文字中斷，停止後會整段重轉。", True)))
            time.sleep(0.3)

    def stop(self):
        self.recording = False
        self.busy = True
        self.set_busy("轉文字中…")
        try:
            files = self.recorder.stop()
        except Exception as e:  # 不擋下來的話 busy 永遠是 True，按鈕就再也按不動
            self.done(f"停止失敗：{e}", "#ff453a", None)
            return
        # 不是 daemon：這時按「結束」也會先把 mp3 存完
        threading.Thread(target=self.process, args=(files, self.stamp, self.live)).start()

    def process(self, files: list[Path], stamp: str, live: core.Live):
        """在背景執行：先把剩下的最後一段轉完、顯示文字，再存 mp3 和 txt。"""
        put = self.events.put
        mp3, txt, mix = OUT_DIR / f"{stamp}.mp3", OUT_DIR / f"{stamp}.txt", TMP / "mix.wav"
        text, saved = None, False
        try:
            self.live_thread.join()
            if not self.whisper_done.is_set():
                put(("status", "等模型載入…"))
                self.whisper_done.wait()
            if self.whisper is None:
                raise RuntimeError("轉文字引擎沒有載入")
            if not self.live_error:
                try:
                    live.finish(self.whisper)
                except Exception as e:
                    self.live_error = e
            if self.live_error:  # 備案：先存好 mp3，再整段重轉
                OUT_DIR.mkdir(parents=True, exist_ok=True)
                core.mix_to_mp3(files, mp3, mix)
                saved = True
                live = core.transcribe(self.whisper, mix)
            text = live.text()
        except Exception:
            pass  # text 保持 None，下面顯示「轉文字失敗」
        put(("text", text))
        try:
            OUT_DIR.mkdir(parents=True, exist_ok=True)
            if text:
                txt.write_text(live.stamped(), encoding="utf-8")
            if not files:
                raise RuntimeError("沒有錄到聲音")
            if not saved:
                core.mix_to_mp3(files, mp3, mix)
        except Exception as e:  # 不刪暫存的 wav，下次錄音前還救得回來
            put(("done", (f"存檔失敗：{e}", "#ff453a", None)))
            return
        shutil.rmtree(TMP, ignore_errors=True)
        msg, color = ("mp3 已存，轉文字失敗", "#ff9f0a") if text is None else \
            ("✓ 已複製逐字稿" if text else "✓ mp3 已存", "#30d158")
        put(("done", (msg, color, mp3)))

    def done(self, msg: str, color: str, mp3: Path | None):
        self.busy = False
        self.set_mp3(mp3)
        self.set_idle(msg, color)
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
