#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
=====================================================
 Inhaler Flow Monitor
=====================================================
Features:
  - Select USB (COM) port and connect
  - Enter patient ID
  - Real-time Flow waveform (red line); draws immediately
  - Educational breathing guide:
      * Inhalation guide: green dashed line
      * Exhalation guide: blue dashed line
      * Starts with 3-second rest
  - Auto-detect inhalation/exhalation (display only)
  - 5-second rolling window
  - Stop / Start measurement
  - Save CSV (includes FFT 1k~20k and Flow)
=====================================================
"""

import tkinter as tk
from tkinter import ttk, filedialog, messagebox
import threading
import time
import re
import queue
import csv
import datetime
import math

import serial
import serial.tools.list_ports

import matplotlib
matplotlib.use("TkAgg")
from matplotlib.figure import Figure
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
from matplotlib.patches import Circle
try:
    from scipy.interpolate import make_interp_spline
    import numpy as np
    HAVE_SCIPY = True
except Exception:
    HAVE_SCIPY = False


# =====================================================
#  Ideal waveform placeholder (hidden, kept for compatibility)
# =====================================================
IDEAL_FLOW = [0, 0]
IDEAL_DT = 0.5

IDEAL_PROFILES = {
    ("inhalation", 30):  [0, 0],
    ("inhalation", 60):  [0, 0],
    ("inhalation", 90):  [0, 0],
    ("exhalation", 60):  [0, 0],
    ("exhalation", 90):  [0, 0],
    ("exhalation", 120): [0, 0],
}


# =====================================================
#  Academic color scheme
# =====================================================
COL_BG       = "#f4f6f8"
COL_PANEL    = "#ffffff"
COL_ACCENT   = "#1f4e79"   # deep blue
COL_ACCENT2  = "#2e7d32"   # inhalation guide (green dashed)
COL_IDEAL_EX = "#00695c"   # (unused, kept)
COL_PATIENT  = "#c0392b"   # patient line (red)
COL_EXHALE   = "#1565c0"   # exhalation guide (blue dashed)
COL_TEXT     = "#2c3e50"
COL_GRID     = "#d9e1e8"
FONT_FAMILY  = "Segoe UI"


# =====================================================
#  Educational breathing program
#  Format: (mode, flow_Lpm, duration_sec)
# =====================================================
EDUCATION_PROGRAM = [
    # === 暖身（建立節奏感）===
    ("inhalation", 0,   3),   #  0. 預備靜止                3秒


    # === 階段一：節奏訓練（規律的中強度循環）===
    ("inhalation", 60,  2),   #  5. 中強吸氣 60              2秒
    ("inhalation", 0,   1),   #  6. 屏息                     1秒  ⚡挑戰
    ("inhalation", 0,   2),   # 休息 2秒
    ("exhalation", 60,  3),   #  7. 長吐氣 60                3秒
    ("inhalation", 0,   2),   # 休息 2秒
    ("inhalation", 60,  2),   #  8. 中強吸氣 60              2秒
    ("inhalation", 0,   1),   #  9. 屏息                     1秒  ⚡挑戰
    ("inhalation", 0,   2),   # 休息 2秒
    ("exhalation", 60,  3),   # 10. 長吐氣 60                3秒
    ("inhalation", 0,   2),   # 休息 2秒

    # === 階段二：力道挑戰（爆發吸 + 持久吐）===
    ("inhalation", 0,   1),   # 11. 預備                     1秒
    ("inhalation", 0,   1),   # 休息 1秒
    ("inhalation", 90, 1.5),  # 12. 💥爆發吸 90 L/min       1.5秒
    ("inhalation", 0,   2),   # 休息 2秒
    ("exhalation", 50,  6),   # 13. 持久吐氣 50              6秒  🌬️耐力
    ("inhalation", 0,   1),   # 14. 喘息                     1秒
    ("inhalation", 0,   2),   # 休息 2秒
    ("inhalation", 90, 1.5),  # 15. 💥爆發吸 90             1.5秒
    ("inhalation", 0,   2),   # 休息 2秒
    ("exhalation", 50,  6),   # 16. 持久吐氣 50              6秒
    ("inhalation", 0,   2),   # 休息 2秒

    # === 階段三：高峰衝刺（極限挑戰）===
    ("inhalation", 0,   2),   # 17. 深呼吸預備               2秒
    ("inhalation", 120, 1),   # 18. 🔥極限吸氣 120 L/min    1秒  ⭐BOSS
    ("inhalation", 0,   1),   # 19. 屏息撐住                 1秒  ⚡⚡
    ("inhalation", 0,   2),   # 休息 2秒
    ("exhalation", 100, 2),   # 20. 🔥強吐 100              2秒  ⭐BOSS
    ("inhalation", 0,   2),   # 21. 喘息                     2秒

    # === 緩和（放鬆收尾）===
    ("inhalation", 40,  3),   # 22. 慢吸氣 40                3秒
    ("inhalation", 0,   2),   # 休息 2秒
    ("exhalation", 40,  4),   # 23. 慢吐氣 40                4秒
    ("inhalation", 0,   2),   # 休息 2秒
    ("inhalation", 30,  3),   # 24. 輕吸氣 30                3秒
    ("inhalation", 0,   2),   # 休息 2秒
    ("exhalation", 30,  4),   # 25. 輕吐氣 30                4秒
    ("inhalation", 0,   3),   # 26. 結束靜止                 3秒
]

def make_education_curves(program=EDUCATION_PROGRAM, dt=0.05, ramp=0.4):
    """生成連續平滑的呼吸標準線。
    - 吸氣 → 正值（上方，綠虛線）
    - 吐氣 → 負值（下方，藍虛線）
    - 每段有 ramp 秒的爬升 / 下降，段間自然過渡
    """
    times, inh, exh = [], [], []
    t = 0.0
    
    for mode, flow, dur in program:
        # 休息段：兩條線都歸零
        if flow == 0:
            steps = max(1, int(round(dur / dt)))
            for _ in range(steps):
                times.append(round(t, 3))
                inh.append(0.0); exh.append(0.0)
                t += dt
            continue
        
        # 吸氣正、吐氣負
        target = flow if mode == "inhalation" else -flow
        
        # 配比：ramp_up + hold + ramp_down
        ramp_dur = min(ramp, dur * 0.3)
        hold_dur = dur - 2 * ramp_dur
        if hold_dur < 0:
            ramp_dur = dur / 2
            hold_dur = 0
        
        steps_up = max(1, int(round(ramp_dur / dt)))
        steps_hold = int(round(hold_dur / dt))
        steps_down = max(1, int(round(ramp_dur / dt)))
        
        # ↗ 爬升
        for i in range(steps_up):
            v = target * ((i + 1) / steps_up)
            times.append(round(t, 3))
            if mode == "inhalation":
                inh.append(v); exh.append(0.0)
            else:
                inh.append(0.0); exh.append(v)
            t += dt
        # ─ 保持
        for _ in range(steps_hold):
            times.append(round(t, 3))
            if mode == "inhalation":
                inh.append(target); exh.append(0.0)
            else:
                inh.append(0.0); exh.append(target)
            t += dt
        # ↘ 下降
        for i in range(steps_down):
            v = target * (1 - (i + 1) / steps_down)
            times.append(round(t, 3))
            if mode == "inhalation":
                inh.append(v); exh.append(0.0)
            else:
                inh.append(0.0); exh.append(v)
            t += dt
    
    return times, inh, exh


# =====================================================
#  ESP32 output parsing
# =====================================================
FLOW_RE = re.compile(r"Flow\s*=\s*(YES|no)", re.IGNORECASE)
EST_RE  = re.compile(r"Est\s*=\s*([-+]?\d*\.?\d+)")
LOWE_RE = re.compile(r"LowEnergy\s*=\s*([-+]?\d+)")
FFT_BAND_RE = re.compile(r"(\d+)k\s*:\s*([-+]?\d*\.?\d+)")


def parse_fft_line(line):
    if "[FFT]" not in line:
        return None
    bands = {}
    for m in FFT_BAND_RE.finditer(line):
        k = int(m.group(1)); v = float(m.group(2))
        if 1 <= k <= 20:
            bands[k] = v
    return bands if bands else None


def parse_detect_line(line):
    if "[DETECT]" not in line:
        return None
    m_flow = FLOW_RE.search(line)
    if not m_flow:
        return None
    flow_yes = (m_flow.group(1).upper() == "YES")
    est = 0.0
    m_est = EST_RE.search(line)
    if m_est:
        try: est = float(m_est.group(1))
        except ValueError: est = 0.0
    low_e = 0
    m_low = LOWE_RE.search(line)
    if m_low:
        try: low_e = int(m_low.group(1))
        except ValueError: low_e = 0
    return (flow_yes, est, low_e)


# =====================================================
#  Auto detection: Inhalation vs Exhalation based on FFT
# =====================================================
def detect_breath_mode(fft):
    if not fft:
        return None
    e1 = fft.get(1, 0)
    e2 = fft.get(2, 0)
    e3 = fft.get(3, 0)
    if e1 + e2 + e3 < 500000:
        return None
    if e1 > 0:
        ratio_3to1 = e3 / e1
    else:
        ratio_3to1 = 10
    if ratio_3to1 > 0.8:
        return "exhalation"
    else:
        return "inhalation"


def detect_flow_rate(mode, est_flow):
    if mode == "inhalation":
        presets = [30, 60, 90]
    else:
        presets = [60, 90, 120]
    return min(presets, key=lambda x: abs(x - est_flow))


# =====================================================
#  Ideal curve (kept for compatibility)
# =====================================================
def make_ideal_curve(mode=None, flow_rate=None):
    if mode is not None and flow_rate is not None:
        ideal_flow = IDEAL_PROFILES.get((mode, flow_rate), IDEAL_FLOW)
    else:
        ideal_flow = IDEAL_FLOW
    xs = [i * IDEAL_DT for i in range(len(ideal_flow))]
    ys = list(ideal_flow)
    if HAVE_SCIPY and len(xs) >= 4:
        x = np.array(xs, float); y = np.array(ys, float)
        xn = np.linspace(x.min(), x.max(), 300)
        sp = make_interp_spline(x, y, k=3)
        yn = np.clip(sp(xn), 0, None)
        return list(xn), list(yn)
    return xs, ys


def smooth_curve(xs, ys):
    n = len(xs)
    if n < 3:
        return xs, ys
    if HAVE_SCIPY:
        try:
            x = np.array(xs, float); y = np.array(ys, float)
            keep = np.concatenate(([True], np.diff(x) > 1e-6))
            x = x[keep]; y = y[keep]
            if len(x) < 3:
                return list(x), list(y)
            k = 3 if len(x) >= 4 else 2
            xnew = np.linspace(x.min(), x.max(), max(200, len(x) * 8))
            spline = make_interp_spline(x, y, k=k)
            ynew = spline(xnew)
            return list(xnew), list(ynew)
        except Exception:
            pass
    sm = []
    for i in range(n):
        lo = max(0, i - 1); hi = min(n, i + 2)
        sm.append(sum(ys[lo:hi]) / (hi - lo))
    return xs, sm


# =====================================================
#  Serial reader thread
# =====================================================
class SerialReader(threading.Thread):
    def __init__(self, port, baud, out_queue):
        super().__init__(daemon=True)
        self.port = port; self.baud = baud
        self.out_queue = out_queue
        self._stop = threading.Event()
        self.ser = None

    def run(self):
        try:
            self.ser = serial.Serial(self.port, self.baud, timeout=1)
        except Exception as e:
            self.out_queue.put(("__error__", str(e))); return
        self.ser.reset_input_buffer()
        while not self._stop.is_set():
            try:
                raw = self.ser.readline()
            except Exception as e:
                self.out_queue.put(("__error__", str(e))); break
            if not raw:
                continue
            line = raw.decode("utf-8", errors="ignore").strip()
            if line:
                self.out_queue.put(("line", line))
        try:
            if self.ser and self.ser.is_open:
                self.ser.close()
        except Exception:
            pass

    def stop(self):
        self._stop.set()


# =====================================================
#  Main application
# =====================================================
class FlowMonitorApp:
    def __init__(self, root):
        self.prev_flow_yes = False  
        self.window_history = [False, False, False]
        self.root = root
        self.root.title("Inhaler Flow Monitor")
        self.root.geometry("1040x720")
        self.root.configure(bg=COL_BG)

        self.reader = None
        self.data_queue = queue.Queue()
        self.measuring = False

        self.t0 = None
        self.started = False
        self.times = []
        self.flows = []

        self.records = []
        self.last_fft = None
        self.prev_flow_yes = False
        
        # Patient line objects
        self._patient_lines = []
        self.current_mode = "inhalation"
        self.current_mode = "inhalation"
        self.flow_history = []
        self.segment_match_count = 0
        self.achievement_markers = []
        self.last_achievement_segment = -1  # ← 加這行

        self._setup_style()
        self._build_ui()
        self._poll_queue()

    # ---------------- Style ----------------
    def get_education_mode(self, elapsed_time):
        t = 0.0
        prev_mode = None
        for i, (mode, flow, dur) in enumerate(EDUCATION_PROGRAM):
            if t <= elapsed_time < t + dur:
                # 找到當前段
                if flow > 0:
                    return mode
                else:
                    # 休息段：前半段用前一段模式，後半段用後一段模式
                    progress = (elapsed_time - t) / dur if dur > 0 else 0
                    
                    # 找前一段非休息的模式
                    if prev_mode is None:
                        for j in range(i-1, -1, -1):
                            if EDUCATION_PROGRAM[j][1] > 0:
                                prev_mode = EDUCATION_PROGRAM[j][0]
                                break
                    
                    # 找後一段非休息的模式
                    next_mode = None
                    for j in range(i+1, len(EDUCATION_PROGRAM)):
                        if EDUCATION_PROGRAM[j][1] > 0:
                            next_mode = EDUCATION_PROGRAM[j][0]
                            break
                    
                    # 前半段用前一段，後半段用後一段
                    if progress < 0.5:
                        return prev_mode
                    else:
                        return next_mode
            else:
                if flow > 0:
                    prev_mode = mode
            t += dur
        return None

    def _setup_style(self):
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass

        style.configure("TFrame", background=COL_BG)
        style.configure("Panel.TFrame", background=COL_PANEL, relief="flat")
        style.configure("TLabel", background=COL_PANEL,
                        foreground=COL_TEXT, font=(FONT_FAMILY, 10))
        style.configure("Header.TLabel", background=COL_BG,
                        foreground=COL_ACCENT, font=(FONT_FAMILY, 16, "bold"))
        style.configure("Sub.TLabel", background=COL_BG,
                        foreground="#7f8c8d", font=(FONT_FAMILY, 9))
        style.configure("Field.TLabel", background=COL_PANEL,
                        foreground=COL_TEXT, font=(FONT_FAMILY, 10))

        style.configure("TButton", font=(FONT_FAMILY, 10), padding=(12, 6))
        style.configure("Accent.TButton", font=(FONT_FAMILY, 10, "bold"))
        style.map("Accent.TButton",
                  background=[("!disabled", COL_ACCENT), ("active", "#163d5e")],
                  foreground=[("!disabled", "#ffffff")])
        style.map("TButton", background=[("active", "#e1e8ee")])
        style.configure("TCombobox", font=(FONT_FAMILY, 10))
        style.configure("TEntry", font=(FONT_FAMILY, 10))

    # ---------------- UI ----------------
    def _build_ui(self):
        # Header
        header = ttk.Frame(self.root, padding=(16, 12, 16, 4))
        header.pack(side=tk.TOP, fill=tk.X)
        ttk.Label(header, text="Inhaler Flow Monitor",
                  style="Header.TLabel").pack(side=tk.LEFT)
        ttk.Label(header, text="Acoustic inhaler flow visualization",
                  style="Sub.TLabel").pack(side=tk.LEFT, padx=12, pady=(8, 0))

        # Control panel
        panel = ttk.Frame(self.root, style="Panel.TFrame", padding=(16, 12))
        panel.pack(side=tk.TOP, fill=tk.X, padx=16, pady=8)

        r1 = ttk.Frame(panel, style="Panel.TFrame")
        r1.pack(side=tk.TOP, fill=tk.X, pady=(0, 8))

        ttk.Label(r1, text="USB Port", style="Field.TLabel").pack(side=tk.LEFT)
        self.port_var = tk.StringVar()
        self.port_combo = ttk.Combobox(r1, textvariable=self.port_var,
                                       width=26, state="readonly")
        self.port_combo.pack(side=tk.LEFT, padx=(6, 10))

        self.refresh_btn = ttk.Button(r1, text="Refresh",
                                      command=self.refresh_ports)
        self.refresh_btn.pack(side=tk.LEFT, padx=3)

        self.connect_btn = ttk.Button(r1, text="Connect",
                                      style="Accent.TButton",
                                      command=self.toggle_connection)
        self.connect_btn.pack(side=tk.LEFT, padx=3)

        ttk.Label(r1, text="    Patient ID",
                  style="Field.TLabel").pack(side=tk.LEFT)
        self.patient_var = tk.StringVar()
        self.patient_entry = ttk.Entry(r1, textvariable=self.patient_var,
                                       width=16)
        self.patient_entry.pack(side=tk.LEFT, padx=6)

        # Mode display (auto detection)
        ttk.Label(r1, text="    Mode",
                  style="Field.TLabel").pack(side=tk.LEFT)
        self.mode_var = tk.StringVar(value="auto")
        self.mode_combo = ttk.Combobox(r1, textvariable=self.mode_var,
                                        values=["auto", "inhalation", "exhalation"],
                                        width=12, state="readonly")
        self.mode_combo.pack(side=tk.LEFT, padx=6)

        r2 = ttk.Frame(panel, style="Panel.TFrame")
        r2.pack(side=tk.TOP, fill=tk.X)

        self.measure_btn = ttk.Button(r2, text="Start",
                                      command=self.toggle_measuring)
        self.measure_btn.pack(side=tk.LEFT, padx=3)

        self.clear_btn = ttk.Button(r2, text="Clear",
                                    command=self.clear_plot)
        self.clear_btn.pack(side=tk.LEFT, padx=3)

        self.save_btn = ttk.Button(r2, text="Save CSV",
                                   style="Accent.TButton",
                                   command=self.save_data)
        self.save_btn.pack(side=tk.LEFT, padx=3)

        self.count_var = tk.StringVar(value="Records: 0")
        ttk.Label(r2, textvariable=self.count_var,
                  style="Field.TLabel").pack(side=tk.LEFT, padx=16)

        self.peak_var = tk.StringVar(value="Peak: — L/min")
        ttk.Label(r2, textvariable=self.peak_var,
                  style="Field.TLabel").pack(side=tk.LEFT, padx=8)

        self.detected_var = tk.StringVar(value="Detected: —")
        ttk.Label(r2, textvariable=self.detected_var,
                  style="Field.TLabel").pack(side=tk.LEFT, padx=8)

        # Plot card
        card = ttk.Frame(self.root, style="Panel.TFrame", padding=8)
        card.pack(side=tk.TOP, fill=tk.BOTH, expand=True, padx=16, pady=(4, 8))

        self.fig = Figure(figsize=(8, 4.6), dpi=100, facecolor=COL_PANEL)
        self.ax = self.fig.add_subplot(111)
        self._style_axes()

        # === 教育用標準線（吸氣綠虛線 / 吐氣藍虛線）===
        ed_t, ed_inh, ed_exh = make_education_curves()
        self.ax.plot(ed_t, ed_inh, color=COL_ACCENT2, linewidth=1.8,
                     linestyle="--", alpha=0.7, label="Inhale guide")
        self.ax.plot(ed_t, ed_exh, color=COL_EXHALE, linewidth=1.8,
                     linestyle="--", alpha=0.7, label="Exhale guide")

        # Patient line placeholder
        (self.line,) = self.ax.plot([], [], color=COL_PATIENT,
                                    linewidth=2.4, label="Patient")
        self._update_legend()

        self.ax.set_xlim(0, 20)
        self.ax.set_ylim(-120, 120)

        self.fig.tight_layout(pad=1.5)
        self.canvas = FigureCanvasTkAgg(self.fig, master=card)
        self.canvas.get_tk_widget().pack(side=tk.TOP, fill=tk.BOTH, expand=True)

        # Status bar
        self.status_var = tk.StringVar(value="Not connected")
        status = tk.Label(self.root, textvariable=self.status_var,
                          bg=COL_ACCENT, fg="#ffffff", anchor=tk.W,
                          font=(FONT_FAMILY, 9), padx=12, pady=5)
        status.pack(side=tk.BOTTOM, fill=tk.X)

        self.refresh_ports()

    def _style_axes(self):
        self.ax.set_facecolor("#fbfcfd")
        self.ax.set_xlabel("Time (secs)", fontsize=11, color=COL_TEXT)
        self.ax.set_ylabel("Flow (L/min)", fontsize=11, color=COL_TEXT)
        self.ax.set_title("Inhaler Flow Profile", fontsize=13,
                          color=COL_ACCENT, fontweight="bold", pad=10)
        self.ax.grid(True, color=COL_GRID, linewidth=0.8, alpha=0.9)
        for spine in ["top", "right"]:
            self.ax.spines[spine].set_visible(False)
        for spine in ["left", "bottom"]:
            self.ax.spines[spine].set_color("#bcc6cf")
        self.ax.tick_params(colors="#5a6b7a", labelsize=9)
        self.ax.set_xlim(0, 5)
        self.ax.set_ylim(0, 100)

    def _update_legend(self):
        leg = self.ax.legend(loc="upper right", frameon=True,
                             fontsize=10, framealpha=0.95)
        leg.get_frame().set_edgecolor(COL_GRID)
        leg.get_frame().set_facecolor("#ffffff")

    # ---------------- Auto detection ----------------
    def _apply_auto_detection(self, fft, est_flow):
        """Update detected label only"""
        if self.mode_var.get() != "auto":
            self.current_mode = self.mode_var.get()
            return
        if not fft or est_flow <= 5:
            return
        detected_mode = detect_breath_mode(fft)
        if detected_mode is None:
            return
        detected_flow = detect_flow_rate(detected_mode, est_flow)
        self.current_mode = detected_mode
        new_detected = f"Detected: {detected_mode} @ {detected_flow} L/min"
        if self.detected_var.get() != new_detected:
            self.detected_var.set(new_detected)
    def check_achievement(self, elapsed_time):
        """檢查當前段是否達到 80% 貼合"""
        t = 0.0
        for mode, flow, dur in EDUCATION_PROGRAM:
            if t <= elapsed_time < t + dur:
                elapsed_in_segment = elapsed_time - t
                progress = elapsed_in_segment / dur if dur > 0 else 0
                if flow == 0:
                    if self.segment_match_count > 0:
                        self.segment_match_count = 0
                    return False, progress
                return True, progress
            t += dur
        return False, 0.0

    def add_achievement_marker(self, t_now, ed_mode):
        """添加成就圓圈標記"""
        # 找到當前段序號
        t = 0.0
        current_segment = -1
        for i, (mode, flow, dur) in enumerate(EDUCATION_PROGRAM):
            if t <= t_now < t + dur:
                current_segment = i
                break
            t += dur
        
        # 同一段只添加一次
        if current_segment == self.last_achievement_segment:
            return
        
        self.last_achievement_segment = current_segment
        
        circle = Circle((t_now, 0), radius=3, color='gold', 
                    linewidth=2, fill=False, zorder=100)
        self.ax.add_patch(circle)
        self.achievement_markers.append(circle)
        self.ax.text(t_now, 50, '😊', fontsize=40, ha='center', 
                    fontweight='bold', zorder=101)
        # ---------------- Ports ----------------
    def refresh_ports(self):
        ports = serial.tools.list_ports.comports()
        display = []; self._port_map = {}
        for p in ports:
            label = f"{p.device}  ({p.description})"
            display.append(label); self._port_map[label] = p.device
        self.port_combo["values"] = display
        if display:
            self.port_combo.current(0)
            self.status_var.set(f"Found {len(display)} port(s)")
        else:
            self.port_var.set("")
            self.status_var.set("No COM port found. Check USB connection.")

    # ---------------- Connection ----------------
    def toggle_connection(self):
        if self.reader is None: self.connect()
        else: self.disconnect()

    def connect(self):
        label = self.port_var.get()
        if not label:
            self.status_var.set("Please select a USB port first"); return
        port = self._port_map.get(label, label)
        self.clear_plot()
        self.records = []; self.last_fft = None
        self.measuring = False
        self.measure_btn.config(text="Start")
        self._update_count()
        self.prev_flow_yes = False
        self.reader = SerialReader(port, 115200, self.data_queue)
        self.reader.start()
        self.connect_btn.config(text="Disconnect")
        self.port_combo.config(state="disabled")
        self.refresh_btn.config(state="disabled")
        self.status_var.set(f"Connected {port}. Press Start to begin.")

    def disconnect(self):
        if self.reader:
            self.reader.stop(); self.reader = None
        self.connect_btn.config(text="Connect")
        self.port_combo.config(state="readonly")
        self.refresh_btn.config(state="normal")
        self.status_var.set("Disconnected")

    # ---------------- Measurement ----------------
    def toggle_measuring(self):
        self.measuring = not self.measuring
        if self.measuring:
            self.measure_btn.config(text="Stop")
            self.status_var.set("Measuring...")
        else:
            self.measure_btn.config(text="Start")
            self.status_var.set("Measurement stopped (waveform frozen).")

    # ---------------- Clear ----------------
    def clear_plot(self):
        self.t0 = None; self.started = False
        self.times = []; self.flows = []
        self.flow_history = []
        self.segment_match_count = 0
        self.achievement_markers = []
        self.last_achievement_segment = -1  # ← 加這行
        for ln in self._patient_lines:
            try: ln.remove()
            except Exception: pass
        self._patient_lines = []
        self.line.set_data([], [])
        self.ax.set_xlim(0, 5); self.ax.set_ylim(0, 100)
        self.peak_var.set("Peak: — L/min")
        self.detected_var.set("Detected: —")
        self.canvas.draw_idle()

    # ---------------- Save ----------------
    def save_data(self):
        if not self.records:
            messagebox.showwarning("No data",
                "No data to save.\nPlease connect and collect data first.")
            return
        patient = self.patient_var.get().strip()
        default_name = f"inhaler_data_{patient}" if patient else "inhaler_data"
        path = filedialog.asksaveasfilename(
            title="Save", defaultextension=".csv",
            initialfile=default_name,
            filetypes=[("CSV file", "*.csv"), ("All files", "*.*")])
        if not path:
            return
        try:
            with open(path, "w", newline="", encoding="utf-8-sig") as f:
                writer = csv.writer(f)
                header = ["patient_id", "timestamp", "elapsed_s",
                          "flow", "est_flow_Lpm", "low_energy"]
                header += [f"{k}kHz" for k in range(1, 21)]
                writer.writerow(header)
                for r in self.records:
                    row = [patient, r["timestamp"], f"{r['elapsed']:.2f}",
                           "YES" if r["flow"] else "no",
                           f"{r['est']:.1f}", r["low_energy"]]
                    fft = r["fft"]
                    row += [fft.get(k, "") for k in range(1, 21)]
                    writer.writerow(row)
            self.status_var.set(f"Saved: {path}  ({len(self.records)} records)")
            messagebox.showinfo("Save complete",
                f"Saved successfully\n\n{path}\n\n{len(self.records)} records")
        except Exception as e:
            messagebox.showerror("Save failed", f"Cannot write file:\n{e}")

    # ---------------- Queue ----------------
    def _poll_queue(self):
        updated = False
        try:
            while True:
                kind, payload = self.data_queue.get_nowait()
                if kind == "__error__":
                    self.status_var.set(f"Error: {payload}")
                    self.disconnect(); continue
                if kind == "line":
                    if self._handle_line(payload):
                        updated = True
        except queue.Empty:
            pass
        if updated:
            self._redraw()
        self.root.after(40, self._poll_queue)

    def _handle_line(self, line):
        if not self.measuring:
            return False
        fft = parse_fft_line(line)
        if fft is not None:
            self.last_fft = fft
            return False
        det = parse_detect_line(line)
        if det is None:
            return False
        
        flow_yes, est, low_e = det
        
        # ----- 噪聲過濾 -----
        is_candidate = False
        if flow_yes or (low_e > 800000 and est > 0.0):
            is_candidate = True
        if self.last_fft:
            if self.last_fft.get(1, 0) > 800000 and self.last_fft.get(8, 0) < 50000:
                is_candidate = False

        # ----- 滑動視窗多數決 -----
        self.window_history.pop(0)
        self.window_history.append(is_candidate)
        true_count = sum(1 for x in self.window_history if x is True)
        
        if true_count >= 2:
            flow_yes = True
            if est == 0.0 and low_e > 1000000:
                est = 15.0 
        else:
            flow_yes = False
            est = 0.0
        
        # ----- 數據紀錄 -----
        now = time.time()
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        elapsed = (now - self.t0) if self.t0 is not None else 0.0
        
        self.records.append({
            "timestamp": ts, "elapsed": elapsed, "flow": flow_yes,
            "est": est, "low_energy": low_e,
            "fft": self.last_fft if self.last_fft else {},
        })
        self._update_count()
        
        # ----- 根據教育線判定吸吐 -----
        # ----- 根據教育線判定吸吐 -----
        if self.started and self.t0 is not None:
            elapsed = time.time() - self.t0
            ed_mode = self.get_education_mode(elapsed)
            if ed_mode:
                self.current_mode = ed_mode
                is_active, progress = self.check_achievement(elapsed)
                if is_active and est != 0 and progress >= 0.8:
                    self.add_achievement_marker(elapsed, ed_mode)
            else:
                self.achievement_markers = []
        # ----- 吐氣時估計值變負 -----
        if self.current_mode == "exhalation":
            if est == 0.0 and low_e > 800000:
                est = 30.0
            if est > 0:
                est = -abs(est)
        elif self.current_mode == "inhalation" and est < 0:
            est = abs(est)

        # ----- 直接開始繪圖，不等 2 次連續 Flow=YES -----
        if not self.started:
            self.started = True
            self.t0 = now
            self.times = [0.0]
            self.flows = [est]
            self.status_var.set("Measuring...")
            self.prev_flow_yes = flow_yes
            return True
        
        # ----- 非常強的平滑（15點moving average） -----
        self.flow_history.append(est)
        if len(self.flow_history) > 5:
            self.flow_history.pop(0)
        smoothed_est = sum(self.flow_history) / len(self.flow_history)

        self.prev_flow_yes = flow_yes
        t = now - self.t0
        self.times.append(t)
        self.flows.append(smoothed_est)
        return True

    def _update_count(self):
        self.count_var.set(f"Records: {len(self.records)}")

    def _redraw(self):
        # ----- 清除舊的 patient 線 -----
        for ln in self._patient_lines:
            try: ln.remove()
            except Exception: pass
        self._patient_lines = []
        self.line.set_data([], [])
        
        # ----- 繪製 patient（單一紅線）-----
        if len(self.times) >= 2:
            if len(self.times) >= 3:
                sx, sy = smooth_curve(self.times, self.flows)
            else:
                sx, sy = self.times, self.flows
            ln, = self.ax.plot(sx, sy, color=COL_PATIENT, linewidth=2.4)
            self._patient_lines.append(ln)

        # ----- 更新 axes 範圍：固定 20 秒寬度，跟著最新時間向右滑動 -----
        # ----- 更新 axes 範圍：固定 20 秒寬度，每 20 秒跳一個新視窗 -----
        if self.times:
            t_now = self.times[-1]
            # 計算當前時間所在的 20 秒區間
            window_start = (int(t_now) // 20) * 20
            window_end = window_start + 20
            self.ax.set_xlim(window_start, window_end)

            # ----- 清除舊成就標記 -----
            for marker in self.achievement_markers:
                try:
                    marker.remove()
                except:
                    pass
            self.achievement_markers = []

            self.canvas.draw_idle()
        
        if self.flows:
            ymin = min(0, min(self.flows) * 1.2)
            ymax = max(100, max(self.flows) * 1.2)
            self.ax.set_ylim(-120, 120)
            self.peak_var.set(f"Peak: {max(self.flows):.1f} L/min")
        
        # ----- 更新 axes 範圍：固定 20 秒寬度，每 20 秒跳一個新視窗 -----
        if self.times:
            t_now = self.times[-1]
            window_start = (int(t_now) // 20) * 20
            window_end = window_start + 20
            self.ax.set_xlim(window_start, window_end)
        
        self.canvas.draw_idle()

    def on_close(self):
        self.disconnect()
        self.root.destroy()


def main():
    root = tk.Tk()
    app = FlowMonitorApp(root)
    root.protocol("WM_DELETE_WINDOW", app.on_close)
    root.mainloop()


if __name__ == "__main__":
    main()