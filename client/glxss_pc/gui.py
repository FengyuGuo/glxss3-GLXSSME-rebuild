# -*- coding: utf-8 -*-
"""GLXSS G25 PC 客户端桌面界面（tkinter）。"""

import queue
import threading
import time

try:
    import tkinter as tk
    from tkinter import ttk, filedialog
except ImportError:  # pragma: no cover
    tk = None
    ttk = None
    filedialog = None

from PIL import Image, ImageTk

from .display import (
    FRAME_H,
    FRAME_W,
    DisplaySender,
    build_test_rgba,
    pack_frame,
)
from .usb import GlassesDevice
from .uvc import (
    UvcCamera,
    default_stream_option,
    enumerate_uvc_options,
    pick_default_option_index,
)


class GlxssClientApp(object):
    def __init__(self, root):
        self.root = root
        self.root.title("GLXSS G25 PC 客户端")
        self.root.geometry("1080x860")
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

        self.device = None
        self.display = None
        self.uvc = None
        self.uvc_options = []

        self.ui_queue = queue.Queue()
        self.frame_queue = queue.Queue(maxsize=2)

        self.latest_image = None
        self._camera_photo = None
        self._display_photo = None
        self._last_stats = 0.0
        self._closing = False

        self._build_ui()
        self.root.after(40, self._poll)
        self._log("客户端已启动，点击「连接眼镜」开始。")

    # ------------------------------------------------------------------
    # 线程 / 日志辅助
    # ------------------------------------------------------------------
    def _ui(self, fn):
        self.ui_queue.put(fn)

    def _log(self, msg):
        text = "[%s] %s" % (time.strftime("%H:%M:%S"), msg)
        try:
            self.ui_queue.put(lambda t=text: self._append_log(t))
        except Exception:
            pass

    def _append_log(self, text):
        self.log_text.configure(state="normal")
        self.log_text.insert("end", text + "\n")
        try:
            line_count = int(self.log_text.index("end-1c").split(".")[0])
            if line_count > 1500:
                self.log_text.delete("1.0", "%d.0" % (line_count - 1499))
        except Exception:
            pass
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    @staticmethod
    def _fmt_ack(data):
        if isinstance(data, (bytes, bytearray)):
            if not data:
                return "-"
            return " ".join("%02x" % b for b in data)
        return "%s" % (data,)

    # ------------------------------------------------------------------
    # 界面构建
    # ------------------------------------------------------------------
    def _build_ui(self):
        top = ttk.Frame(self.root, padding=8)
        top.pack(fill="x")

        ttk.Label(top, text="设备:").pack(side="left")
        self.device_var = tk.StringVar(value="未连接")
        ttk.Label(top, textvariable=self.device_var, width=72).pack(
            side="left", padx=6
        )

        self.disconnect_btn = ttk.Button(
            top, text="断开", command=self.on_disconnect, state="disabled"
        )
        self.disconnect_btn.pack(side="right")

        self.connect_btn = ttk.Button(top, text="连接眼镜", command=self.on_connect)
        self.connect_btn.pack(side="right", padx=4)

        self.status_btn = ttk.Button(
            top, text="读取 LCD 状态", command=self.on_read_status, state="disabled"
        )
        self.status_btn.pack(side="right", padx=4)

        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill="both", expand=True, padx=8, pady=4)

        self.tab_display = ttk.Frame(self.notebook, padding=8)
        self.tab_camera = ttk.Frame(self.notebook, padding=8)
        self.notebook.add(self.tab_display, text="显示测试图")
        self.notebook.add(self.tab_camera, text="摄像头")

        self._build_display_tab()
        self._build_camera_tab()

        log_frame = ttk.LabelFrame(self.root, text="日志", padding=4)
        log_frame.pack(fill="x", padx=8, pady=4)
        self.log_text = tk.Text(log_frame, height=7, state="disabled", wrap="word")
        scroll = ttk.Scrollbar(
            log_frame, orient="vertical", command=self.log_text.yview
        )
        self.log_text.configure(yscrollcommand=scroll.set)
        self.log_text.pack(side="left", fill="x", expand=True)
        scroll.pack(side="right", fill="y")

    def _build_display_tab(self):
        left = ttk.Frame(self.tab_display)
        left.pack(side="left", fill="y")
        right = ttk.Frame(self.tab_display)
        right.pack(side="left", fill="both", expand=True, padx=(12, 0))

        srcf = ttk.LabelFrame(left, text="测试图", padding=8)
        srcf.pack(fill="x")

        self.source_var = tk.StringVar(value="彩条")
        ttk.Label(srcf, text="图源:").grid(row=0, column=0, sticky="w", pady=2)
        self.source_cb = ttk.Combobox(
            srcf,
            textvariable=self.source_var,
            values=["彩条", "纯色", "黑屏", "本地图片"],
            state="readonly",
            width=14,
        )
        self.source_cb.grid(row=0, column=1, sticky="w", pady=2)

        self.color_var = tk.StringVar(value="ff8000")
        ttk.Label(srcf, text="颜色(hex):").grid(row=1, column=0, sticky="w", pady=2)
        ttk.Entry(srcf, textvariable=self.color_var, width=16).grid(
            row=1, column=1, sticky="w", pady=2
        )

        self.image_path_var = tk.StringVar(value="")
        ttk.Label(srcf, text="图片:").grid(row=2, column=0, sticky="w", pady=2)
        img_row = ttk.Frame(srcf)
        img_row.grid(row=2, column=1, sticky="w", pady=2)
        ttk.Entry(img_row, textvariable=self.image_path_var, width=16).pack(
            side="left"
        )
        ttk.Button(img_row, text="浏览", width=5, command=self.on_browse).pack(
            side="left", padx=2
        )

        self.fit_var = tk.StringVar(value="fit")
        ttk.Label(srcf, text="映射:").grid(row=3, column=0, sticky="w", pady=2)
        self.fit_cb = ttk.Combobox(
            srcf,
            textvariable=self.fit_var,
            values=["fit", "cover", "stretch"],
            state="readonly",
            width=12,
        )
        self.fit_cb.grid(row=3, column=1, sticky="w", pady=2)

        self.flip_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            srcf, text="软件翻转 180°", variable=self.flip_var
        ).grid(row=4, column=1, sticky="w", pady=2)

        self.fps_var = tk.StringVar(value="10")
        ttk.Label(srcf, text="帧率 fps:").grid(row=5, column=0, sticky="w", pady=2)
        tk.Spinbox(
            srcf, from_=1, to=60, textvariable=self.fps_var, width=8
        ).grid(row=5, column=1, sticky="w", pady=2)

        btn_row = ttk.Frame(srcf)
        btn_row.grid(row=6, column=0, columnspan=2, sticky="w", pady=(6, 0))
        ttk.Button(btn_row, text="生成预览", command=self.on_preview_test).pack(
            side="left"
        )
        self.send_btn = ttk.Button(
            btn_row, text="发送到眼镜", command=self.on_send_test, state="disabled"
        )
        self.send_btn.pack(side="left", padx=4)
        self.stop_send_btn = ttk.Button(
            btn_row, text="停止发送", command=self.on_stop_send, state="disabled"
        )
        self.stop_send_btn.pack(side="left")

        self.display_status_var = tk.StringVar(value="未发送")
        ttk.Label(srcf, textvariable=self.display_status_var).grid(
            row=7, column=0, columnspan=2, sticky="w", pady=(6, 0)
        )

        lcdf = ttk.LabelFrame(left, text="屏幕控制", padding=8)
        lcdf.pack(fill="x", pady=(8, 0))

        row = ttk.Frame(lcdf)
        row.pack(fill="x")
        self.screen_on_btn = ttk.Button(
            row, text="开屏", command=lambda: self.on_screen(True), state="disabled"
        )
        self.screen_on_btn.pack(side="left")
        self.screen_off_btn = ttk.Button(
            row, text="关屏", command=lambda: self.on_screen(False), state="disabled"
        )
        self.screen_off_btn.pack(side="left", padx=4)
        self.mode_btn = ttk.Button(
            row, text="显示模式 2", command=lambda: self.on_mode(2), state="disabled"
        )
        self.mode_btn.pack(side="left", padx=4)

        row2 = ttk.Frame(lcdf)
        row2.pack(fill="x", pady=(6, 0))
        ttk.Label(row2, text="亮度:").pack(side="left")
        self.bright_var = tk.DoubleVar(value=180.0)
        self.bright_scale = ttk.Scale(
            row2,
            from_=100,
            to=254,
            variable=self.bright_var,
            orient="horizontal",
            length=140,
        )
        self.bright_scale.pack(side="left", padx=4)
        self.bright_label = ttk.Label(row2, text="180")
        self.bright_label.pack(side="left")
        self.bright_var.trace("w", self._on_bright_changed)
        self.bright_btn = ttk.Button(
            row2, text="应用", command=self.on_brightness, state="disabled"
        )
        self.bright_btn.pack(side="left", padx=4)

        self.lcd_status_var = tk.StringVar(value="LCD 状态: -")
        ttk.Label(lcdf, textvariable=self.lcd_status_var).pack(
            anchor="w", pady=(6, 0)
        )

        prevf = ttk.LabelFrame(right, text="PC 预览 (640×400)", padding=4)
        prevf.pack(fill="both", expand=True)
        # 固定像素尺寸的容器：Label 只负责显示图片，不能给 Label 设字符 width/height，
        # 否则 Tk 在显示图片时会把 50/16 当成 50×16 像素，预览就被裁成很小一块。
        self.display_preview_frame = tk.Frame(prevf, bg="black", width=640, height=400)
        self.display_preview_frame.pack()
        self.display_preview_frame.pack_propagate(False)
        self.display_preview_label = tk.Label(
            self.display_preview_frame,
            text="点击「生成预览」",
            bg="black",
            fg="white",
            bd=0,
            highlightthickness=0,
        )
        self.display_preview_label.pack(expand=True)

    def _build_camera_tab(self):
        ctrl = ttk.Frame(self.tab_camera)
        ctrl.pack(fill="x")

        ttk.Label(ctrl, text="档位:").pack(side="left")
        self.option_var = tk.StringVar(value="")
        self.option_cb = ttk.Combobox(
            ctrl, textvariable=self.option_var, state="disabled", width=34
        )
        self.option_cb.pack(side="left", padx=4)

        self.refresh_opt_btn = ttk.Button(
            ctrl, text="刷新档位", command=self.on_refresh_options, state="disabled"
        )
        self.refresh_opt_btn.pack(side="left", padx=2)

        self.camera_start_btn = ttk.Button(
            ctrl, text="启动摄像头", command=self.on_camera_start, state="disabled"
        )
        self.camera_start_btn.pack(side="left", padx=4)

        self.camera_stop_btn = ttk.Button(
            ctrl, text="停止摄像头", command=self.on_camera_stop, state="disabled"
        )
        self.camera_stop_btn.pack(side="left", padx=2)

        self.snapshot_btn = ttk.Button(
            ctrl, text="保存快照", command=self.on_snapshot, state="disabled"
        )
        self.snapshot_btn.pack(side="left", padx=4)

        self.camera_status_var = tk.StringVar(value="摄像头未启动")
        ttk.Label(self.tab_camera, textvariable=self.camera_status_var).pack(
            anchor="w", pady=(6, 0)
        )

        prevf = ttk.LabelFrame(self.tab_camera, text="摄像头预览", padding=4)
        prevf.pack(fill="both", expand=True, pady=(6, 0))
        self.camera_preview_frame = tk.Frame(prevf, bg="black", width=640, height=480)
        self.camera_preview_frame.pack()
        self.camera_preview_frame.pack_propagate(False)
        self.camera_label = tk.Label(
            self.camera_preview_frame,
            text="无画面",
            bg="black",
            fg="white",
            bd=0,
            highlightthickness=0,
        )
        self.camera_label.pack(expand=True)

    def _on_bright_changed(self, *_args):
        try:
            self.bright_label.configure(text="%d" % int(float(self.bright_var.get())))
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 轮询 UI 队列 / 帧队列
    # ------------------------------------------------------------------
    def _poll(self):
        if self._closing:
            return
        for _ in range(100):
            try:
                fn = self.ui_queue.get_nowait()
            except queue.Empty:
                break
            try:
                fn()
            except Exception as e:
                try:
                    self._append_log("[UI] 回调异常: %s" % e)
                except Exception:
                    pass

        latest = None
        while True:
            try:
                latest = self.frame_queue.get_nowait()
            except queue.Empty:
                break
        if latest is not None:
            self._show_camera_frame(latest)

        now = time.time()
        if now - self._last_stats >= 0.25:
            self._last_stats = now
            self._update_display_status()
            self._update_camera_status()

        if not self._closing:
            self.root.after(40, self._poll)

    def _update_display_status(self):
        sender = self.display
        if sender is None:
            return
        if sender.is_running():
            self.display_status_var.set(
                "发送中: %.1f fps | 已发 %d 帧 | 失败 %d"
                % (sender.fps, sender.frames, sender.fails)
            )
        elif sender.last_error:
            self.display_status_var.set("已停止: %s" % sender.last_error)

    def _update_camera_status(self):
        cam = self.uvc
        if cam is None:
            return
        if cam.is_running():
            label = cam.option.label if cam.option is not None else ""
            dropped = cam.assembler.dropped if cam.assembler is not None else 0
            self.camera_status_var.set(
                "运行中: %s | %.1f fps | 帧 %d | 丢弃 %d"
                % (label, cam.fps, cam.frames, dropped)
            )
        elif cam.last_error:
            self.camera_status_var.set("已停止: %s" % cam.last_error)

    # ------------------------------------------------------------------
    # 连接 / 断开
    # ------------------------------------------------------------------
    def on_connect(self):
        if self.device is not None:
            self._log("设备已经连接。")
            return
        self.connect_btn.configure(state="disabled")
        self.device_var.set("正在连接 ...")
        self._log("正在连接眼镜 2e09:0030 ...")

        def worker():
            dev = None
            try:
                dev = GlassesDevice(log=self._log)
                dev.open()

                status = None
                try:
                    status = dev.lcd_status()
                except Exception as e:
                    self._log("读取 LCD 状态失败: %s" % e)

                version = None
                if dev.hid_if is not None:
                    try:
                        version = dev.read_version()
                    except Exception as e:
                        self._log("读取固件版本失败: %s" % e)

                options = []
                if dev.has_uvc:
                    try:
                        options = enumerate_uvc_options(dev)
                    except Exception as e:
                        self._log("解析 UVC 描述符失败: %s" % e)
                if not options:
                    options = [default_stream_option()]

                self._ui(
                    lambda d=dev, s=status, v=version, o=options: self._on_connected(
                        d, s, v, o
                    )
                )
            except Exception as e:
                if dev is not None:
                    try:
                        dev.close()
                    except Exception:
                        pass
                self._log("连接失败: %s" % e)
                self._ui(self._on_connect_failed)

        threading.Thread(target=worker, daemon=True).start()

    def _on_connect_failed(self):
        self.connect_btn.configure(state="normal")
        self.device_var.set("未连接")

    def _on_connected(self, dev, status, version, options):
        if self._closing:
            try:
                dev.close()
            except Exception:
                pass
            return

        self.device = dev
        self.display = DisplaySender(dev, log=self._log)
        self.uvc_options = options

        parts = ["2e09:0030 已连接"]
        if version:
            parts.append("固件 " + version)
        if status is not None:
            parts.append("屏=%s 亮度=%d" % ("开" if status.screen_open else "关", status.luminance))
        if dev.has_lcd:
            parts.append("LCD if%d/EP0x%02x" % (dev.lcd_if.bInterfaceNumber, dev.lcd_ep_out))
        if dev.has_uvc:
            parts.append(
                "UVC if%d/EP0x%02x"
                % (dev.uvc_vs_if.bInterfaceNumber, dev.uvc_vs_ep_in.bEndpointAddress)
            )
        self.device_var.set(" | ".join(parts))

        self.connect_btn.configure(state="disabled")
        self.disconnect_btn.configure(state="normal")
        self.status_btn.configure(state="normal" if dev.has_lcd else "disabled")
        lcd_state = "normal" if dev.has_lcd else "disabled"
        self.send_btn.configure(state=lcd_state)
        self.stop_send_btn.configure(state=lcd_state)
        self.screen_on_btn.configure(state=lcd_state)
        self.screen_off_btn.configure(state=lcd_state)
        self.mode_btn.configure(state=lcd_state)
        self.bright_btn.configure(state=lcd_state)

        self.refresh_opt_btn.configure(state="normal" if dev.has_uvc else "disabled")
        self.option_cb.configure(state="readonly" if dev.has_uvc else "disabled")
        self.camera_start_btn.configure(state="normal" if dev.has_uvc else "disabled")

        self._populate_options(options)
        if status is not None:
            self._show_lcd_status(status)

        self._log("连接成功。")

    def _populate_options(self, options):
        self.uvc_options = options
        labels = [opt.label for opt in options]
        self.option_cb.configure(values=labels)
        idx = pick_default_option_index(options)
        if idx >= 0:
            self.option_cb.current(idx)
            self.option_var.set(labels[idx])
        else:
            self.option_var.set("")
        if labels:
            preview = ", ".join(labels[:6])
            if len(labels) > 6:
                preview += " ..."
            self._log("可用 UVC 档位 %d 个: %s" % (len(labels), preview))

    def on_disconnect(self):
        if self.device is None:
            return
        self.disconnect_btn.configure(state="disabled")
        device = self.device
        display = self.display
        uvc = self.uvc
        self.device = None
        self.display = None
        self.uvc = None
        self._log("正在断开 ...")

        def worker():
            if display is not None:
                try:
                    display.stop()
                except Exception:
                    pass
            if uvc is not None:
                try:
                    uvc.stop()
                except Exception as e:
                    self._log("停止摄像头异常: %s" % e)
            if device is not None:
                try:
                    device.close()
                except Exception as e:
                    self._log("关闭设备异常: %s" % e)
            self._ui(self._on_disconnected)

        threading.Thread(target=worker, daemon=True).start()

    def _on_disconnected(self):
        self.device_var.set("未连接")
        self.lcd_status_var.set("LCD 状态: -")
        self.display_status_var.set("未发送")
        self.camera_status_var.set("摄像头未启动")
        self.connect_btn.configure(state="normal")
        self.disconnect_btn.configure(state="disabled")
        self.status_btn.configure(state="disabled")
        for btn in (
            self.send_btn,
            self.stop_send_btn,
            self.screen_on_btn,
            self.screen_off_btn,
            self.mode_btn,
            self.bright_btn,
            self.refresh_opt_btn,
            self.camera_start_btn,
            self.camera_stop_btn,
        ):
            btn.configure(state="disabled")
        self.option_cb.configure(state="disabled", values=[])
        self.option_var.set("")
        self.uvc_options = []
        self.camera_label.configure(image="", text="无画面")
        self._camera_photo = None
        self._log("已断开。")

    # ------------------------------------------------------------------
    # LCD 控制
    # ------------------------------------------------------------------
    def on_read_status(self):
        device = self.device
        if device is None:
            self._log("请先连接眼镜。")
            return

        def worker():
            try:
                st = device.lcd_status()
                self._ui(lambda s=st: self._show_lcd_status(s))
            except Exception as e:
                self._log("读取 LCD 状态失败: %s" % e)

        threading.Thread(target=worker, daemon=True).start()

    def _show_lcd_status(self, status):
        self.lcd_status_var.set(
            "LCD: %d×%d 屏=%s 亮度=%d roll=%d (raw=%s)"
            % (
                status.width,
                status.height,
                "开" if status.screen_open else "关",
                status.luminance,
                status.roll,
                status.hex(),
            )
        )
        try:
            self.bright_var.set(float(status.luminance))
        except Exception:
            pass
        self._log("LCD 状态: %s" % status)

    def on_screen(self, on):
        device = self.device
        if device is None:
            self._log("请先连接眼镜。")
            return

        def worker():
            try:
                ack = device.set_screen(on)
                self._log("屏开关=%s ack=%s" % ("开" if on else "关", self._fmt_ack(ack)))
                st = device.lcd_status()
                self._ui(lambda s=st: self._show_lcd_status(s))
            except Exception as e:
                self._log("设置屏开关失败: %s" % e)

        threading.Thread(target=worker, daemon=True).start()

    def on_mode(self, mode):
        device = self.device
        if device is None:
            self._log("请先连接眼镜。")
            return

        def worker():
            try:
                ack = device.set_display_mode(mode)
                self._log("显示模式=%d ack=%s" % (mode, self._fmt_ack(ack)))
                st = device.lcd_status()
                self._ui(lambda s=st: self._show_lcd_status(s))
            except Exception as e:
                self._log("设置显示模式失败: %s" % e)

        threading.Thread(target=worker, daemon=True).start()

    def on_brightness(self):
        device = self.device
        if device is None:
            self._log("请先连接眼镜。")
            return
        try:
            value = int(float(self.bright_var.get()))
        except Exception:
            value = 180
        if value < 100 or value > 254:
            self._log("提示：实测有效亮度范围是 100..254，当前 %d 仍会发送。" % value)

        def worker():
            try:
                ack = device.set_brightness(value)
                self._log("设置亮度=%d ack=%s" % (value, self._fmt_ack(ack)))
                st = device.lcd_status()
                self._ui(lambda s=st: self._show_lcd_status(s))
            except Exception as e:
                self._log("设置亮度失败: %s" % e)

        threading.Thread(target=worker, daemon=True).start()

    # ------------------------------------------------------------------
    # 测试图显示
    # ------------------------------------------------------------------
    def _read_display_params(self):
        try:
            fps = float(self.fps_var.get())
        except Exception:
            raise ValueError("帧率必须是数字")
        if fps <= 0 or fps > 120:
            raise ValueError("帧率应在 0..120 之间")
        return {
            "source": self.source_var.get(),
            "color": self.color_var.get(),
            "image_path": self.image_path_var.get(),
            "fit": self.fit_var.get(),
            "flip": bool(self.flip_var.get()),
            "fps": fps,
        }

    def on_browse(self):
        path = filedialog.askopenfilename(
            title="选择测试图片",
            filetypes=[
                ("图片文件", "*.png *.jpg *.jpeg *.bmp *.gif *.webp"),
                ("所有文件", "*.*"),
            ],
        )
        if path:
            self.image_path_var.set(path)
            self.source_var.set("本地图片")
            self.on_preview_test()

    def on_preview_test(self):
        try:
            params = self._read_display_params()
        except Exception as e:
            self._log("参数错误: %s" % e)
            return

        def worker():
            try:
                rgba, desc = build_test_rgba(
                    params["source"],
                    params["color"],
                    params["image_path"],
                    params["fit"],
                    params["flip"],
                )
                self._ui(
                    lambda r=rgba, d=desc: self._on_test_preview(r, d, "预览: ")
                )
            except Exception as e:
                self._log("生成测试图失败: %s" % e)

        threading.Thread(target=worker, daemon=True).start()

    def on_send_test(self):
        device = self.device
        sender = self.display
        if device is None or sender is None:
            self._log("请先连接眼镜。")
            return
        if not device.has_lcd:
            self._log("设备没有 LCD bulk OUT 端点。")
            return
        try:
            params = self._read_display_params()
        except Exception as e:
            self._log("参数错误: %s" % e)
            return

        def worker():
            try:
                rgba, desc = build_test_rgba(
                    params["source"],
                    params["color"],
                    params["image_path"],
                    params["fit"],
                    params["flip"],
                )
                packet = pack_frame(rgba)
                device.prepare_display()
                sender.start(packet, params["fps"])
                self._log("开始发送测试图: %s @ %.1f fps" % (desc, params["fps"]))
                self._ui(lambda r=rgba, d=desc: self._on_test_preview(r, d, "发送: "))
            except Exception as e:
                self._log("发送测试图失败: %s" % e)

        threading.Thread(target=worker, daemon=True).start()

    def on_stop_send(self):
        sender = self.display
        if sender is None:
            return

        def worker():
            sender.stop()
            self._log("已停止发送测试图。")

        threading.Thread(target=worker, daemon=True).start()

    def _on_test_preview(self, rgba_bytes, desc, prefix):
        try:
            img = Image.frombytes("RGBA", (FRAME_W, FRAME_H), rgba_bytes).convert(
                "RGB"
            )
            photo = ImageTk.PhotoImage(img)
            self._display_photo = photo
            self.display_preview_label.configure(image=photo, text="")
            self.display_status_var.set(prefix + desc)
        except Exception as e:
            self._log("显示预览失败: %s" % e)

    # ------------------------------------------------------------------
    # 摄像头
    # ------------------------------------------------------------------
    def on_refresh_options(self):
        device = self.device
        if device is None or not device.has_uvc:
            return
        self.refresh_opt_btn.configure(state="disabled")

        def worker():
            try:
                options = enumerate_uvc_options(device)
                self._ui(lambda o=options: self._on_options_refreshed(o))
            except Exception as e:
                self._log("刷新摄像头档位失败: %s" % e)
                self._ui(
                    lambda: self.refresh_opt_btn.configure(
                        state="normal" if self.device is not None else "disabled"
                    )
                )

        threading.Thread(target=worker, daemon=True).start()

    def _on_options_refreshed(self, options):
        if self.device is not None:
            self.refresh_opt_btn.configure(state="normal")
            self._populate_options(options)

    def on_camera_start(self):
        device = self.device
        if device is None:
            self._log("请先连接眼镜。")
            return
        if not device.has_uvc:
            self._log("设备没有 UVC 摄像头接口。")
            return
        if self.uvc is not None and self.uvc.is_running():
            self._log("摄像头已经在运行。")
            return

        idx = self.option_cb.current()
        if idx < 0 or idx >= len(self.uvc_options):
            self._log("请先选择摄像头档位。")
            return
        option = self.uvc_options[idx]
        display_running = bool(self.display is not None and self.display.is_running())
        self.camera_start_btn.configure(state="disabled")
        self.camera_status_var.set("正在启动: %s ..." % option.label)
        self._log("正在启动摄像头: %s ..." % option.label)

        def worker():
            old = self.uvc
            self.uvc = None
            if old is not None:
                try:
                    old.stop()
                except Exception:
                    pass
            try:
                cam = UvcCamera(
                    device,
                    log=self._log,
                    on_frame=self._on_camera_frame,
                    on_error=self._on_camera_error,
                )
                cam.start(option, restore_display=display_running)
                self.uvc = cam
                self._log(
                    "摄像头已启动: %s, frameSize=%d" % (option.label, cam.frame_size)
                )
                self._ui(lambda: self._set_camera_running(True))
            except Exception as e:
                self._log("启动摄像头失败: %s" % e)
                self._ui(lambda: self._set_camera_running(False))

        threading.Thread(target=worker, daemon=True).start()

    def _set_camera_running(self, running):
        can_uvc = self.device is not None and self.device.has_uvc
        self.camera_start_btn.configure(
            state="disabled" if (running or not can_uvc) else "normal"
        )
        self.camera_stop_btn.configure(state="normal" if running else "disabled")
        self.snapshot_btn.configure(
            state="normal" if (running or self.latest_image is not None) else "disabled"
        )
        self.option_cb.configure(state="disabled" if running else "readonly")
        self.refresh_opt_btn.configure(
            state="normal" if (can_uvc and not running) else "disabled"
        )

    def on_camera_stop(self):
        cam = self.uvc
        if cam is None:
            self._set_camera_running(False)
            return
        self.camera_stop_btn.configure(state="disabled")

        def worker():
            try:
                cam.stop()
            except Exception as e:
                self._log("停止摄像头异常: %s" % e)
            self.uvc = None
            self._log("摄像头已停止。")
            self._ui(self._on_camera_stopped)

        threading.Thread(target=worker, daemon=True).start()

    def _on_camera_stopped(self):
        self._set_camera_running(False)
        self.camera_status_var.set("摄像头已停止")
        self.camera_label.configure(image="", text="无画面")
        self._camera_photo = None

    def _on_camera_frame(self, rgb, w, h, info):
        item = (rgb, w, h, info)
        try:
            self.frame_queue.put_nowait(item)
        except queue.Full:
            try:
                self.frame_queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self.frame_queue.put_nowait(item)
            except queue.Full:
                pass

    def _show_camera_frame(self, item):
        rgb, w, h, _info = item
        try:
            img = Image.fromarray(rgb, "RGB")
            self.latest_image = img

            max_w, max_h = 640, 480
            if w > max_w or h > max_h:
                scale = min(float(max_w) / w, float(max_h) / h)
                preview = img.resize(
                    (max(1, int(w * scale)), max(1, int(h * scale))),
                    Image.BILINEAR,
                )
            else:
                preview = img
            photo = ImageTk.PhotoImage(preview)
            self._camera_photo = photo
            self.camera_label.configure(image=photo, text="")
        except Exception:
            pass

    def _on_camera_error(self, msg):
        self._ui(lambda m=msg: self._on_camera_error_ui(m))

    def _on_camera_error_ui(self, msg):
        self._set_camera_running(False)
        self.camera_status_var.set("摄像头错误: %s" % msg)

    def on_snapshot(self):
        if self.latest_image is None:
            self._log("还没有摄像头画面。")
            return
        default_name = "uvc_%s.png" % time.strftime("%Y%m%d_%H%M%S")
        path = filedialog.asksaveasfilename(
            title="保存摄像头快照",
            defaultextension=".png",
            initialfile=default_name,
            filetypes=[("PNG 图片", "*.png"), ("所有文件", "*.*")],
        )
        if not path:
            return
        try:
            self.latest_image.save(path, "PNG")
            self._log("快照已保存: %s" % path)
        except Exception as e:
            self._log("保存快照失败: %s" % e)

    # ------------------------------------------------------------------
    # 关闭
    # ------------------------------------------------------------------
    def on_close(self):
        if self._closing:
            return
        self._closing = True
        try:
            if self.display is not None:
                self.display.stop()
        except Exception:
            pass
        try:
            if self.uvc is not None:
                self.uvc.stop()
        except Exception:
            pass
        try:
            if self.device is not None:
                self.device.close()
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass


def main():
    if tk is None:
        raise SystemExit("缺少 tkinter，请安装系统 python3-tk 包。")
    root = tk.Tk()
    GlxssClientApp(root)
    root.mainloop()
