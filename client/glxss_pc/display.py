# -*- coding: utf-8 -*-
"""眼镜显示：640×400 RGBA 测试图生成、映射和持续 bulk OUT 发送。"""

import struct
import threading
import time

import numpy as np
from PIL import Image, ImageOps

from .usb import DeviceGone

FRAME_W = 640
FRAME_H = 400
FRAME_HEADER_SIZE = 16
FRAME_PAYLOAD = FRAME_W * FRAME_H * 4       # 1,024,000
FRAME_TOTAL = FRAME_PAYLOAD + FRAME_HEADER_SIZE  # 1,024,016

# docs/ch-display.md §2.1：format=1，totalLen=16+payload（LE u32），扩展 8B 为 0
_FRAME_HEADER = (
    bytes(bytearray([0x01, 0x00, 0x00, 0x00]))
    + struct.pack("<I", FRAME_TOTAL)
    + b"\x00" * 8
)

BAR_COLORS = (
    (255, 0, 0),
    (0, 255, 0),
    (0, 0, 255),
    (255, 255, 255),
    (0, 0, 0),
    (255, 255, 0),
    (0, 255, 255),
    (255, 0, 255),
)


def pack_frame(rgba_bytes):
    """把 640×400 RGBA 像素打包成 1,024,016 B 的 LCD 帧。"""
    if len(rgba_bytes) != FRAME_PAYLOAD:
        raise ValueError(
            "帧像素必须是 %d 字节，实际 %d" % (FRAME_PAYLOAD, len(rgba_bytes))
        )
    return _FRAME_HEADER + bytes(rgba_bytes)


def parse_color(text):
    s = (text or "").strip()
    if s.startswith("#"):
        s = s[1:]
    if len(s) != 6:
        raise ValueError("颜色格式应为 RRGGBB，例如 ff8000")
    try:
        r = int(s[0:2], 16)
        g = int(s[2:4], 16)
        b = int(s[4:6], 16)
    except ValueError:
        raise ValueError("颜色格式应为 RRGGBB，例如 ff8000")
    return r, g, b


def solid_rgba(rgb):
    arr = np.empty((FRAME_H, FRAME_W, 4), dtype=np.uint8)
    arr[..., 0] = rgb[0]
    arr[..., 1] = rgb[1]
    arr[..., 2] = rgb[2]
    arr[..., 3] = 255
    return arr


def black_rgba():
    return solid_rgba((0, 0, 0))


def bars_rgba():
    """竖色条 + 纵向渐变，和 Android App 的 LcdProtocol.bars() 一致。"""
    n = len(BAR_COLORS)
    xs = np.arange(FRAME_W, dtype=np.int32)
    ys = np.arange(FRAME_H, dtype=np.int32)

    color_idx = (xs * n) // FRAME_W
    palette = np.array(BAR_COLORS, dtype=np.int32)
    base = palette[color_idx]  # (W, 3)

    shade = 255 - (200 * ys // (FRAME_H - 1))  # (H,)
    rgb = (base[None, :, :] * shade[:, None, None] // 255).astype(np.uint8)

    out = np.empty((FRAME_H, FRAME_W, 4), dtype=np.uint8)
    out[..., :3] = rgb
    out[..., 3] = 255
    return out


def flip180_rgba(arr):
    """RGBA 画面软件 180° 翻转（扫描顺序反转）。"""
    return np.ascontiguousarray(arr[::-1, ::-1, :])


def _resample_filter():
    return getattr(Image, "LANCZOS", Image.BICUBIC)


def image_rgba(path, fit="fit"):
    """加载本地图片，映射为 640×400 RGBA（透明像素合成到黑底）。"""
    if not path:
        raise ValueError("未选择图片文件")
    try:
        im = Image.open(path)
    except Exception as e:
        raise ValueError("无法打开图片 %s: %s" % (path, e))

    try:
        try:
            im = ImageOps.exif_transpose(im)
        except Exception:
            pass
        im = im.convert("RGBA")
        black = Image.new("RGBA", im.size, (0, 0, 0, 255))
        im = Image.alpha_composite(black, im).convert("RGB")

        sw, sh = im.size
        if sw <= 0 or sh <= 0:
            raise ValueError("图片尺寸无效: %dx%d" % (sw, sh))

        resample = _resample_filter()
        if fit == "stretch":
            im = im.resize((FRAME_W, FRAME_H), resample)
        elif fit == "cover":
            scale = max(float(FRAME_W) / sw, float(FRAME_H) / sh)
            cw = max(1, min(sw, int(round(FRAME_W / scale))))
            ch = max(1, min(sh, int(round(FRAME_H / scale))))
            left = (sw - cw) // 2
            top = (sh - ch) // 2
            im = im.crop((left, top, left + cw, top + ch)).resize(
                (FRAME_W, FRAME_H), resample
            )
        else:  # fit
            scale = min(float(FRAME_W) / sw, float(FRAME_H) / sh)
            dw = max(1, min(FRAME_W, int(round(sw * scale))))
            dh = max(1, min(FRAME_H, int(round(sh * scale))))
            resized = im.resize((dw, dh), resample)
            canvas = Image.new("RGB", (FRAME_W, FRAME_H), (0, 0, 0))
            canvas.paste(resized, ((FRAME_W - dw) // 2, (FRAME_H - dh) // 2))
            im = canvas

        rgb = np.asarray(im.convert("RGB"), dtype=np.uint8)
        out = np.empty((FRAME_H, FRAME_W, 4), dtype=np.uint8)
        out[..., :3] = rgb
        out[..., 3] = 255
        return out
    finally:
        try:
            im.close()
        except Exception:
            pass


def build_test_rgba(source, color="ff8000", image_path="", fit="fit", flip180=False):
    """返回 (rgba_bytes, 描述)。"""
    if source in ("彩条", "bars"):
        arr = bars_rgba()
        desc = "彩条 640×400"
    elif source in ("纯色", "solid"):
        rgb = parse_color(color)
        arr = solid_rgba(rgb)
        desc = "纯色 #%02x%02x%02x" % rgb
    elif source in ("黑屏", "black"):
        arr = black_rgba()
        desc = "黑屏"
    elif source in ("本地图片", "图片", "image"):
        arr = image_rgba(image_path, fit)
        desc = "图片 %s (%s)" % (image_path, fit)
    else:
        raise ValueError("未知图源: %r" % (source,))

    if flip180:
        arr = flip180_rgba(arr)
        desc += " + 180°"
    return arr.tobytes(), desc


class DisplaySender(object):
    """后台线程按固定帧率向眼镜 bulk OUT 写当前帧。"""

    def __init__(self, device, log=None):
        self.device = device
        self._log = log or (lambda msg: None)

        self._lock = threading.Lock()
        self._packet = None
        self._fps = 10.0
        self._stop = threading.Event()
        self._thread = None

        self.frames = 0
        self.fails = 0
        self.last_error = None

    def is_running(self):
        t = self._thread
        return t is not None and t.is_alive()

    @property
    def fps(self):
        with self._lock:
            return self._fps

    def set_packet(self, packet, fps=None):
        with self._lock:
            self._packet = packet
            if fps is not None:
                self._fps = max(0.1, float(fps))

    def start(self, packet, fps=10.0):
        with self._lock:
            self._packet = packet
            self._fps = max(0.1, float(fps))
            already_running = self._thread is not None and self._thread.is_alive()
        if already_running:
            return
        with self._lock:
            self.frames = 0
            self.fails = 0
            self.last_error = None
        self._stop.clear()
        t = threading.Thread(target=self._run, name="DisplaySender")
        t.daemon = True
        with self._lock:
            self._thread = t
        t.start()

    def stop(self, join_timeout=5.5):
        self._stop.set()
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=join_timeout)
        with self._lock:
            if self._thread is t and not (t is not None and t.is_alive()):
                self._thread = None

    def _run(self):
        consecutive = 0
        try:
            while not self._stop.is_set():
                with self._lock:
                    packet = self._packet
                    fps = self._fps
                if packet is None:
                    if self._stop.wait(0.05):
                        break
                    continue

                t0 = time.perf_counter()
                try:
                    self.device.write_bulk(
                        self.device.lcd_ep_out, packet, timeout=5000
                    )
                    self.frames += 1
                    consecutive = 0
                except Exception as e:
                    if isinstance(e, DeviceGone):
                        self.last_error = str(e)
                        self._log("投屏停止：%s" % e)
                        break
                    self.fails += 1
                    consecutive += 1
                    self.last_error = str(e)
                    self._log("发送帧失败（连续 %d/3）：%s" % (consecutive, e))
                    if consecutive >= 3:
                        break
                    if self._stop.wait(0.1):
                        break
                    continue

                dt = time.perf_counter() - t0
                period = (1.0 / fps) if fps > 0 else 0.0
                if period > dt:
                    if self._stop.wait(period - dt):
                        break
        finally:
            self._stop.set()
