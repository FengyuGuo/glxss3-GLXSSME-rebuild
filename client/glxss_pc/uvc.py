# -*- coding: utf-8 -*-
"""GLXSS G25 UVC 摄像头：描述符解析、probe/commit、16 KiB 分块收流、YUV 解码。"""

import struct
import threading
import time

import numpy as np
from PIL import Image

from .usb import (
    UVC_CLASS,
    UVC_SUBCLASS_VC,
    UVC_SUBCLASS_VS,
    DeviceGone,
    GlassesError,
    UsbTimeout,
)

UVC_GET_CUR = 0x81
UVC_GET_MIN = 0x82
UVC_GET_MAX = 0x83
UVC_GET_DEF = 0x87
UVC_SET_CUR = 0x01

VS_PROBE = 0x0100
VS_COMMIT = 0x0200

BULK_CHUNK = 16 * 1024
MAX_HDR = 12
URB_SLACK = 22
MAX_STREAM_BPS = 43_000_000.0


def _u8(data, off):
    return data[off]


def _u16(data, off):
    return data[off] | (data[off + 1] << 8)


def _u32(data, off):
    return (
        data[off]
        | (data[off + 1] << 8)
        | (data[off + 2] << 16)
        | (data[off + 3] << 24)
    )


def _put_u32(buf, off, value):
    value = int(value) & 0xFFFFFFFF
    buf[off] = value & 0xFF
    buf[off + 1] = (value >> 8) & 0xFF
    buf[off + 2] = (value >> 16) & 0xFF
    buf[off + 3] = (value >> 24) & 0xFF


def estimate_frame_bytes(mapping, w, h):
    m = (mapping or "").upper()
    if m in ("YV12", "I420", "NV12", "NV21"):
        return w * h * 3 // 2
    if m in ("YUY2", "UYVY"):
        return w * h * 2
    if m == "MJPEG":
        return w * h // 2
    return w * h * 2


class FrameDesc(object):
    def __init__(self, index, width, height, max_frame_size, default_interval, intervals):
        self.index = index
        self.width = width
        self.height = height
        self.max_frame_size = max_frame_size
        self.default_interval = default_interval
        self.intervals = list(intervals)

    @property
    def fps(self):
        if self.default_interval:
            return 10000000.0 / self.default_interval
        return 0.0


class FormatDesc(object):
    def __init__(self, index, name, mapping, bpp=0):
        self.index = index
        self.name = name
        self.mapping = mapping
        self.bpp = bpp
        self.frames = []


class StreamOption(object):
    def __init__(
        self,
        format_name,
        mapping,
        format_index,
        frame_index,
        width,
        height,
        fps,
        max_frame_size,
        interval,
        available_frame_indices=None,
    ):
        self.format_name = format_name
        self.mapping = mapping
        self.format_index = format_index
        self.frame_index = frame_index
        self.width = width
        self.height = height
        self.fps = fps
        self.max_frame_size = max_frame_size
        self.interval = interval
        self.available_frame_indices = list(available_frame_indices or [frame_index])
        self.label = "%s  %d×%d @%.1ffps" % (
            format_name,
            width,
            height,
            fps,
        )

    @property
    def frame_bytes(self):
        est = estimate_frame_bytes(self.mapping, self.width, self.height)
        return max(self.max_frame_size or 0, est)

    def __repr__(self):
        return self.label


def parse_frame_descriptor(raw, i, length):
    """解析 VS_FRAME_UNCOMPRESSED / VS_FRAME_MJPEG，兼容缺失 4B 的短描述符。"""
    if length < 22 or i + length > len(raw):
        return None

    def u8(off):
        return raw[i + off]

    def u16(off):
        return u8(off) | (u8(off + 1) << 8)

    def u32(off):
        return (
            u8(off)
            | (u8(off + 1) << 8)
            | (u8(off + 2) << 16)
            | (u8(off + 3) << 24)
        )

    def tail(n):
        return 4 * (3 if n == 0 else n)

    standard = length >= 26 and length >= 26 + tail(u8(25))
    short = (not standard) and length == 22 + tail(u8(21))
    base = 17 if short else 21
    if base + 5 > length:
        return None

    ftype = u8(base + 4)
    intervals = []
    for k in range(2 if ftype == 0 else ftype):
        off = base + 5 + 4 * k
        if off + 4 <= length:
            intervals.append(u32(off))

    return FrameDesc(
        index=u8(3),
        width=u16(5),
        height=u16(7),
        max_frame_size=0 if short else u32(17),
        default_interval=u32(base),
        intervals=intervals,
    )


def _mapping_of(guid, bpp):
    name = (guid or "").upper()
    if name in ("YUY2", "YUYV"):
        return "YUY2"
    if name == "YV12":
        return "YV12"
    if name in ("I420", "IYUV"):
        return "I420"
    if name == "NV12":
        return "NV12"
    if name == "NV21":
        return "NV21"
    if name == "UYVY":
        return "UYVY"
    if name == "MJPG" or name == "MJPEG":
        return "MJPEG"
    return "UNKNOWN"


def parse_uvc_formats(raw):
    """从配置描述符里解析 VS 接口（alt=0）的格式/帧描述符。"""
    raw = bytes(raw)
    if len(raw) < 4:
        return []

    i = 0
    # 保险起见先找到 CONFIGURATION 描述符（bLength 固定 9、bDescriptorType=0x02）；
    # 找不到（例如只传了部分描述符）则从 0 开始。
    start = 0
    while start + 1 < len(raw):
        if raw[start] == 9 and raw[start + 1] == 0x02:
            break
        start += 1
    if start + 1 < len(raw):
        i = start

    result = []
    cur_class = -1
    cur_sub = -1
    cur_alt = -1
    cur = None

    while i + 2 < len(raw):
        length = raw[i]
        if length < 2:
            break
        typ = raw[i + 1]
        if typ == 0x04 and i + 8 < len(raw):
            cur_alt = raw[i + 3]
            cur_class = raw[i + 5]
            cur_sub = raw[i + 6]
            cur = None
            if not (cur_class == UVC_CLASS and cur_sub == UVC_SUBCLASS_VS and cur_alt == 0):
                cur = None
        elif (
            typ == 0x24
            and cur_class == UVC_CLASS
            and cur_sub == UVC_SUBCLASS_VS
            and cur_alt == 0
            and i + 2 < len(raw)
        ):
            subtype = raw[i + 2]
            if subtype == 0x04 and i + 26 < len(raw):
                idx = raw[i + 3]
                guid = raw[i + 5 : i + 9].decode("ascii", "replace")
                bpp = raw[i + 21]
                cur = FormatDesc(idx, guid, _mapping_of(guid, bpp), bpp)
                result.append(cur)
            elif subtype == 0x06 and i + 5 < len(raw):
                idx = raw[i + 3]
                cur = FormatDesc(idx, "MJPEG", "MJPEG", 0)
                result.append(cur)
            elif subtype in (0x05, 0x07):
                if cur is not None:
                    fr = parse_frame_descriptor(raw, i, length)
                    if fr is not None:
                        # 与 Android App 一致：1080p 默认 30fps，原厂按 23fps 开
                        fps23 = 10000000 // 23
                        if fr.width == 1920 and fps23 in fr.intervals:
                            fr.default_interval = fps23
                        cur.frames.append(fr)
        i += length
    return result


def build_options(formats):
    """从描述符生成可用的视频档位（跳过 MJPEG、超带宽档位）。"""
    options = []
    rank = {
        "YV12": 0,
        "I420": 1,
        "NV12": 2,
        "NV21": 3,
        "YUY2": 4,
        "UYVY": 5,
    }
    for fmt in formats:
        if fmt.mapping in ("MJPEG", "UNKNOWN"):
            continue
        for fr in fmt.frames:
            if fr.default_interval <= 0:
                continue
            fps = 10000000.0 / fr.default_interval
            if fps < 1.0 or fr.width <= 0 or fr.height <= 0:
                continue
            frame_size = max(
                fr.max_frame_size or 0,
                estimate_frame_bytes(fmt.mapping, fr.width, fr.height),
            )
            if frame_size * fps > MAX_STREAM_BPS:
                continue
            options.append(
                StreamOption(
                    format_name=fmt.name,
                    mapping=fmt.mapping,
                    format_index=fmt.index,
                    frame_index=fr.index,
                    width=fr.width,
                    height=fr.height,
                    fps=fps,
                    max_frame_size=fr.max_frame_size,
                    interval=fr.default_interval,
                    available_frame_indices=[f.index for f in fmt.frames],
                )
            )

    options.sort(
        key=lambda opt: (
            rank.get(opt.mapping, 99),
            0 if (opt.width == 640 and opt.height == 480) else 1,
            -(opt.width * opt.height),
            -opt.fps,
        )
    )
    return options


def default_stream_option():
    return StreamOption(
        format_name="YV12",
        mapping="YV12",
        format_index=1,
        frame_index=4,
        width=640,
        height=480,
        fps=30.0,
        max_frame_size=640 * 480 * 3 // 2,
        interval=333333,
        available_frame_indices=[1, 2, 3, 4],
    )


def pick_default_option_index(options):
    for idx, opt in enumerate(options):
        if opt.width == 640 and opt.height == 480:
            return idx
    return 0 if options else -1


def read_config_descriptors(device):
    """用标准 GET_DESCRIPTOR(Configuration) 读取完整原始配置描述符。"""
    try:
        head = device.ctrl_raw(0x80, 0x06, 0x0200, 0, 9, timeout=2000)
        head = bytes(head)
        if len(head) >= 4:
            total = head[2] | (head[3] << 8)
            if total > 9 and total <= 65535:
                data = device.ctrl_raw(0x80, 0x06, 0x0200, 0, total, timeout=2000)
                return bytes(data)
        return head
    except Exception:
        return b""


def enumerate_uvc_options(device):
    raw = read_config_descriptors(device)
    formats = parse_uvc_formats(raw) if raw else []
    options = build_options(formats)
    if not options:
        options = [default_stream_option()]
    return options


def header_ok(buf, off, hdr_len):
    if hdr_len < 2 or hdr_len > MAX_HDR:
        return False
    if off + hdr_len > len(buf):
        return False
    info = buf[off + 1] & 0xFF
    if info & 0x40:      # ERR
        return False
    if not (info & 0x02):  # EOF
        return False
    if hdr_len >= 12 and (info & 0x08):
        if buf[off + 6] != buf[off + 2] or buf[off + 7] != buf[off + 3]:
            return False
    return True


class FrameAssembler(object):
    """按短包切帧的字节流组帧器（对应 Android FrameAssembler.kt）。"""

    def __init__(self, frame_size, chunk=BULK_CHUNK):
        self.frame_size = int(frame_size)
        self.chunk = int(chunk)
        self.buf = bytearray(self.frame_size + MAX_HDR + self.chunk)
        self._len = 0
        self._overflow = 0
        self._delivered = False

        self.hdr_len = 0
        self.hdr_info = 0
        self.dropped = 0
        self.dropped_bytes = 0
        self.last_drop_len = 0

    def feed(self, data):
        """喂入一次 bulk IN 数据；完整帧到达时返回净荷 bytes，否则 None。"""
        n = len(data)
        if self._delivered:
            self._len = 0
            self._delivered = False

        if self._overflow > 0 or self._len + n > len(self.buf):
            if self._overflow == 0:
                self._overflow = self._len
            self._overflow += n
            self._len = 0
        else:
            self.buf[self._len : self._len + n] = data
            self._len += n

        short_packet = n < self.chunk
        if self._overflow == 0 and self._len > 0:
            h = self.buf[0]
            if self._len == h + self.frame_size and header_ok(self.buf, 0, h):
                self.hdr_len = h
                self.hdr_info = self.buf[1] & 0xFF
                self._delivered = True
                payload = bytes(self.buf[h : h + self.frame_size])
                return payload

        if short_packet:
            total = self._overflow if self._overflow > 0 else self._len
            if total > 0:
                self.dropped += 1
                self.dropped_bytes += total
                self.last_drop_len = total
            self._len = 0
            self._overflow = 0
        return None


def _yuv_to_rgb(y, u, v):
    """BT.601 full range（和 Android Yuv.kt 一致，y/u/v 为 int32）。"""
    u = u - 128
    v = v - 128
    r = y + ((359 * v + 128) >> 8)
    g = y - ((88 * u + 183 * v + 128) >> 8)
    b = y + ((454 * u + 128) >> 8)
    out = np.empty(y.shape + (3,), dtype=np.uint8)
    out[..., 0] = np.clip(r, 0, 255).astype(np.uint8)
    out[..., 1] = np.clip(g, 0, 255).astype(np.uint8)
    out[..., 2] = np.clip(b, 0, 255).astype(np.uint8)
    return out


def _upsample_chroma(c, w, h):
    c = np.repeat(np.repeat(c, 2, axis=0), 2, axis=1)
    if c.shape[0] != h or c.shape[1] != w:
        c = c[:h, :w]
    return c


def decode_frame(mapping, raw, w, h):
    """把一帧 YUV 净荷转成 H×W×3 的 RGB uint8 ndarray。"""
    if w <= 0 or h <= 0:
        raise ValueError("无效尺寸")
    m = (mapping or "").upper()
    arr = np.frombuffer(raw, dtype=np.uint8)

    if m in ("YV12", "I420"):
        y_size = w * h
        c_size = y_size // 4
        if len(arr) < y_size + 2 * c_size:
            raise ValueError(
                "%s 数据不足：需要 %d B，实际 %d B"
                % (m, y_size + 2 * c_size, len(arr))
            )
        y = arr[:y_size].reshape(h, w).astype(np.int32)
        if m == "YV12":
            v = arr[y_size : y_size + c_size].reshape(h // 2, w // 2).astype(np.int32)
            u = arr[y_size + c_size : y_size + 2 * c_size].reshape(h // 2, w // 2).astype(np.int32)
        else:
            u = arr[y_size : y_size + c_size].reshape(h // 2, w // 2).astype(np.int32)
            v = arr[y_size + c_size : y_size + 2 * c_size].reshape(h // 2, w // 2).astype(np.int32)
        return _yuv_to_rgb(y, _upsample_chroma(u, w, h), _upsample_chroma(v, w, h))

    if m in ("NV12", "NV21"):
        y_size = w * h
        c_size = y_size // 2
        if len(arr) < y_size + c_size:
            raise ValueError("%s 数据不足：需要 %d B，实际 %d B" % (m, y_size + c_size, len(arr)))
        y = arr[:y_size].reshape(h, w).astype(np.int32)
        uv = arr[y_size : y_size + c_size].reshape(h // 2, w // 2, 2).astype(np.int32)
        if m == "NV12":
            u = uv[..., 0]
            v = uv[..., 1]
        else:
            v = uv[..., 0]
            u = uv[..., 1]
        return _yuv_to_rgb(y, _upsample_chroma(u, w, h), _upsample_chroma(v, w, h))

    if m in ("YUY2", "UYVY"):
        y_size = w * h
        if len(arr) < y_size * 2:
            raise ValueError("%s 数据不足：需要 %d B，实际 %d B" % (m, y_size * 2, len(arr)))
        pairs = arr[: y_size * 2].reshape(h, w // 2, 4).astype(np.int32)
        if m == "YUY2":
            y0 = pairs[..., 0]
            u = pairs[..., 1]
            y1 = pairs[..., 2]
            v = pairs[..., 3]
        else:
            u = pairs[..., 0]
            y0 = pairs[..., 1]
            v = pairs[..., 2]
            y1 = pairs[..., 3]
        y = np.empty((h, w), dtype=np.int32)
        y[:, 0::2] = y0
        y[:, 1::2] = y1
        u = np.repeat(u, 2, axis=1)[:h, :w]
        v = np.repeat(v, 2, axis=1)[:h, :w]
        return _yuv_to_rgb(y, u, v)

    if m == "MJPEG":
        im = Image.open(__import__("io").BytesIO(bytes(raw))).convert("RGB")
        if im.size != (w, h):
            im = im.resize((w, h))
        return np.asarray(im, dtype=np.uint8)

    raise ValueError("不支持的像素格式: %s" % mapping)


class UvcCamera(object):
    """一次摄像头采集会话。start() 负责协商并启动读线程，stop() 优雅停流。"""

    def __init__(self, device, log=None, on_frame=None, on_error=None):
        self.device = device
        self._log = log or (lambda msg: None)
        self.on_frame = on_frame
        self.on_error = on_error

        self.option = None
        self.frame_size = 0
        self.assembler = None
        self.frames = 0
        self.fps = 0.0
        self.last_error = None

        self._stop = threading.Event()
        self._thread = None
        self._running = False

        self._vs_if = device.uvc_vs_if
        self._ep_in = device.uvc_vs_ep_in
        self._vs_claimed = False
        self._alt_selected = False

    def is_running(self):
        t = self._thread
        return bool(self._running and t is not None and t.is_alive())

    def start(self, option, restore_display=False):
        if self.is_running():
            raise GlassesError("摄像头已经在运行")
        if self._vs_if is None or self._ep_in is None:
            raise GlassesError("设备没有 UVC VideoStreaming 接口 / bulk IN 端点")

        vs_num = self._vs_if.bInterfaceNumber
        if not self.device.is_claimed(vs_num):
            ok = self.device.claim_interface(
                vs_num, self._vs_if.bAlternateSetting, "UVC VS"
            )
            if not ok:
                raise GlassesError("claim UVC VS 接口失败")
        self._vs_claimed = True
        self.option = option
        self.last_error = None

        try:
            # 把整段初始化放进 USB 闸门：原厂要求 XU 通电到 commit 的时间窗口很短，
            # 期间不能让 1 MB 的投屏帧插队。
            with self.device.gate:
                if not self._alt_selected:
                    try:
                        self.device.set_interface(
                            vs_num, self._vs_if.bAlternateSetting
                        )
                    except Exception as e:
                        self._log(
                            "set_interface(if%d alt=%d) 失败（继续）: %s"
                            % (vs_num, self._vs_if.bAlternateSetting, e)
                        )
                    self._alt_selected = True

                self._vendor_pre_probe(restore_display)
                self._probe_and_commit(option)
                self._vendor_post_commit()
                self._clear_halt()
        except Exception as e:
            self.last_error = str(e)
            try:
                self.device.ctrl_out(0x01, 0x0D0D, 0x0400, b"\x00")
            except Exception:
                pass
            self._release_vs()
            raise

        self.frame_size = option.frame_bytes
        self.assembler = FrameAssembler(self.frame_size, BULK_CHUNK)
        self.frames = 0
        self.fps = 0.0
        self._stop.clear()
        self._running = True
        t = threading.Thread(target=self._read_loop, name="UvcReader")
        t.daemon = True
        self._thread = t
        t.start()

    def stop(self):
        self._stop.set()
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=3.0)
        self._thread = None
        self._running = False

        try:
            with self.device.gate:
                if self._vs_if is not None:
                    if self._alt_selected:
                        try:
                            self.device.set_interface(self._vs_if.bInterfaceNumber, 0)
                        except Exception:
                            pass
                    if self._ep_in is not None:
                        try:
                            self.device.clear_halt(self._ep_in.bEndpointAddress)
                        except Exception:
                            pass
                self._release_vs()
                try:
                    self.device.ctrl_out(0x01, 0x0D0D, 0x0400, b"\x00")
                except Exception:
                    pass
        except Exception as e:
            self._log("停止摄像头清理异常: %s" % e)

    def _release_vs(self):
        if self._vs_if is not None:
            try:
                self.device.release_interface(self._vs_if.bInterfaceNumber)
            except Exception:
                pass
        self._vs_claimed = False
        self._alt_selected = False

    def _clear_halt(self):
        try:
            self.device.clear_halt(self._ep_in.bEndpointAddress)
        except Exception as e:
            self._log("清 EP 0x%02x HALT 失败: %s" % (self._ep_in.bEndpointAddress, e))

    def _vendor_pre_probe(self, restore_display=False):
        """原厂 UVC 前置：显示模式/状态读 + （可选恢复投屏）+ XU 0x0d0d 相机开关。"""
        try:
            self.device.ctrl_in(0x05, 1, 3, 1)
        except Exception as e:
            self._log("UVC 前置：读显示模式失败: %s" % e)
        try:
            self.device.ctrl_in(0x04, 0, 3, 8)
        except Exception as e:
            self._log("UVC 前置：读 LCD 状态失败: %s" % e)
        try:
            self.device.ctrl_in(0x05, 1, 3, 1)
        except Exception as e:
            self._log("UVC 前置：读显示模式#2 失败: %s" % e)
        # 原厂在 XU 通电前恢复投屏显示模式（通电到 commit 之间不能插 1 MB 帧）
        if restore_display:
            try:
                self.device.set_display_mode(2)
            except Exception as e:
                self._log("恢复显示模式 2 失败: %s" % e)
        try:
            self.device.ctrl_out(0x01, 0x0D0D, 0x0400, b"\x01")
        except Exception as e:
            self._log("UVC 前置：XU 0x0d0d 开相机失败: %s" % e)

    def _vendor_post_commit(self):
        for _ in range(2):
            try:
                self.device.ctrl_out(0x01, 0x0606, 0x0400, b"\x00")
            except Exception as e:
                self._log("UVC 后置：XU 0x0606 失败: %s" % e)

    def _probe_and_commit(self, option):
        iface = self._vs_if.bInterfaceNumber

        def get_probe(req, length=34):
            try:
                return bytes(
                    self.device.ctrl_in(req, VS_PROBE, iface, length, timeout=2000)
                )
            except Exception as e:
                self._log("UVC GET 0x%02x 失败: %s" % (req, e))
                return b""

        def set_cur(value, data):
            data = bytes(data)
            try:
                self.device.ctrl_out(UVC_SET_CUR, value, iface, data, timeout=2000)
                return True
            except Exception as e:
                if len(data) > 26:
                    try:
                        self.device.ctrl_out(
                            UVC_SET_CUR, value, iface, data[:26], timeout=2000
                        )
                        return True
                    except Exception as e2:
                        self._log("UVC SET 0x%04x (26B) 失败: %s" % (value, e2))
                        return False
                self._log("UVC SET 0x%04x (%dB) 失败: %s" % (value, len(data), e))
                return False

        base = bytearray(34)
        cur = get_probe(UVC_GET_CUR)
        if len(cur) < 26:
            cur = get_probe(UVC_GET_DEF)
        if len(cur) >= 26:
            base[: min(34, len(cur))] = cur[:34]

        max_frame = _u32(base, 18)
        max_payload = _u32(base, 22)

        # 原厂会 GET_CUR/GET_MIN/GET_MAX 来回读两轮，并用 GET_MAX 的全局上限覆盖 18..25
        for _ in range(2):
            get_probe(UVC_GET_CUR)
            get_probe(UVC_GET_MIN)
            dmax = get_probe(UVC_GET_MAX)
            if len(dmax) >= 26:
                mf = _u32(dmax, 18)
                mp = _u32(dmax, 22)
                if mf > 0 and mp > 0:
                    max_frame, max_payload = mf, mp

        _put_u32(base, 18, max_frame)
        _put_u32(base, 22, max_payload)

        def build_probe(frame_index):
            b = bytearray(base)
            b[0] = 0x01
            b[1] = 0x00
            b[2] = option.format_index & 0xFF
            b[3] = frame_index & 0xFF
            _put_u32(b, 4, option.interval & 0xFFFFFFFF)
            return b

        def read_round():
            get_probe(UVC_GET_CUR)
            get_probe(UVC_GET_CUR)
            get_probe(UVC_GET_MIN)
            get_probe(UVC_GET_MAX)

        def set_probe_frame(frame_index):
            return set_cur(VS_PROBE, build_probe(frame_index))

        avail = option.available_frame_indices or [option.frame_index]
        warm = 3 if (3 in avail and 3 != option.frame_index) else None
        if warm is None:
            for idx in avail:
                if idx != option.frame_index:
                    warm = idx
                    break

        if warm is not None:
            if not set_probe_frame(warm):
                raise GlassesError("SET_CUR(probe warm frame=%d) 失败" % warm)
            read_round()
            read_round()

        if not set_probe_frame(option.frame_index):
            raise GlassesError("SET_CUR(probe frame=%d) 失败" % option.frame_index)
        read_round()
        read_round()
        if not set_probe_frame(option.frame_index):
            raise GlassesError("SET_CUR(probe frame=%d final) 失败" % option.frame_index)

        back = get_probe(UVC_GET_CUR)
        commit_src = back if len(back) >= 26 else bytes(build_probe(option.frame_index))
        if not set_cur(VS_COMMIT, commit_src):
            raise GlassesError("SET_CUR(commit) 失败")

        self._log(
            "UVC probe/commit 完成: %s (fmt=%d frame=%d interval=%d)"
            % (
                option.label,
                option.format_index,
                option.frame_index,
                option.interval,
            )
        )

    def _set_error(self, message):
        self.last_error = message
        self._log("摄像头错误: %s" % message)
        if self.on_error is not None:
            try:
                self.on_error(message)
            except Exception:
                pass

    def _read_loop(self):
        ep_addr = self._ep_in.bEndpointAddress
        timeouts = 0
        fast_fails = 0
        last_timeout_log = 0.0
        window_start = time.time()
        window_frames = 0
        total_frames = 0

        try:
            while not self._stop.is_set():
                t0 = time.time()
                try:
                    data = self.device.read_bulk(ep_addr, BULK_CHUNK, timeout=1000)
                except UsbTimeout:
                    timeouts += 1
                    now = time.time()
                    if timeouts == 3 and now - last_timeout_log >= 2.0:
                        self._log(
                            "摄像头 3 秒没有数据（设备空闲/接口被占用/固件媒体流水线卡死？）"
                        )
                        last_timeout_log = now
                    continue
                except DeviceGone as e:
                    self._set_error("设备已断开: %s" % e)
                    break
                except Exception as e:
                    dt = time.time() - t0
                    if dt < 0.5:
                        fast_fails += 1
                    else:
                        fast_fails = 0
                    if fast_fails >= 5:
                        self._set_error("USB 传输连续快速失败: %s" % e)
                        break
                    time.sleep(0.02)
                    continue

                timeouts = 0
                fast_fails = 0
                if not data:
                    continue

                try:
                    frame = self.assembler.feed(data)
                except Exception as e:
                    self._log("组帧异常: %s" % e)
                    continue
                if frame is None:
                    continue

                total_frames += 1
                window_frames += 1
                self.frames = total_frames
                now = time.time()
                if now - window_start >= 1.0:
                    self.fps = window_frames / (now - window_start)
                    window_frames = 0
                    window_start = now

                try:
                    rgb = decode_frame(
                        self.option.mapping,
                        frame,
                        self.option.width,
                        self.option.height,
                    )
                except Exception as e:
                    self._log("YUV 解码失败: %s" % e)
                    continue

                if self.on_frame is not None:
                    try:
                        self.on_frame(
                            rgb,
                            self.option.width,
                            self.option.height,
                            {
                                "fps": self.fps,
                                "frames": total_frames,
                                "dropped": self.assembler.dropped,
                                "mapping": self.option.mapping,
                                "hdr_len": self.assembler.hdr_len,
                                "hdr_info": self.assembler.hdr_info,
                            },
                        )
                    except Exception:
                        pass
        finally:
            self._running = False
            self.fps = 0.0
