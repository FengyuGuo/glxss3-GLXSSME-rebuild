# -*- coding: utf-8 -*-
"""客户端离线测试：不依赖真实眼镜，验证帧格式、图像映射、YUV、组帧、描述符解析。"""

import os
import struct
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
CLIENT_DIR = os.path.dirname(HERE)
if CLIENT_DIR not in sys.path:
    sys.path.insert(0, CLIENT_DIR)

import numpy as np
from PIL import Image

from glxss_pc.display import (
    FRAME_H,
    FRAME_PAYLOAD,
    FRAME_TOTAL,
    FRAME_W,
    DisplaySender,
    bars_rgba,
    black_rgba,
    build_test_rgba,
    flip180_rgba,
    image_rgba,
    pack_frame,
    parse_color,
    solid_rgba,
)
from glxss_pc.usb import LcdStatus, UsbTimeout
from glxss_pc.uvc import (
    BULK_CHUNK,
    FrameAssembler,
    StreamOption,
    UvcCamera,
    decode_frame,
    default_stream_option,
    header_ok,
    parse_frame_descriptor,
    parse_uvc_formats,
    build_options,
    pick_default_option_index,
)


def _clamp(v):
    if v < 0:
        return 0
    if v > 255:
        return 255
    return v


def _ref_yuv(y, u, v):
    u -= 128
    v -= 128
    r = y + ((359 * v + 128) >> 8)
    g = y - ((88 * u + 183 * v + 128) >> 8)
    b = y + ((454 * u + 128) >> 8)
    return _clamp(r), _clamp(g), _clamp(b)


def _config_desc(total):
    b = bytearray(9)
    b[0] = 9
    b[1] = 0x02
    struct.pack_into("<H", b, 2, total)
    b[4] = 1
    b[5] = 1
    b[7] = 0x80
    b[8] = 50
    return bytes(b)


def _interface_desc(num=1, alt=0, cls=0x0E, sub=0x02):
    return bytes(bytearray([9, 0x04, num, alt, 0, cls, sub, 0, 0]))


def _format_uncompressed(fmt_index=1, guid=b"YV12", bpp=12):
    b = bytearray(27)
    b[0] = 27
    b[1] = 0x24
    b[2] = 0x04
    b[3] = fmt_index
    b[4] = 1
    b[5:21] = guid + b"\x00" * 12
    b[21] = bpp
    b[22] = 1
    return bytes(b)


def _frame_standard(idx=4, w=640, h=480, max_frame=460800, interval=333333):
    b = bytearray(30)
    b[0] = 30
    b[1] = 0x24
    b[2] = 0x05
    b[3] = idx
    struct.pack_into("<HH", b, 5, w, h)
    struct.pack_into("<II", b, 9, 0, 0)
    struct.pack_into("<I", b, 17, max_frame)
    struct.pack_into("<I", b, 21, interval)
    b[25] = 1
    struct.pack_into("<I", b, 26, interval)
    return bytes(b)


def _frame_short(idx=1, w=1280, h=960, interval=333333):
    b = bytearray(26)
    b[0] = 26
    b[1] = 0x24
    b[2] = 0x05
    b[3] = idx
    struct.pack_into("<HH", b, 5, w, h)
    struct.pack_into("<II", b, 9, 0, 0)
    # 少了 dwMaxVideoFrameBufferSize，dwDefaultFrameInterval 前移到 17
    struct.pack_into("<I", b, 17, interval)
    b[21] = 1
    struct.pack_into("<I", b, 22, interval)
    return bytes(b)


class TestDisplayProtocol(unittest.TestCase):
    def test_frame_packet_header(self):
        pkt = pack_frame(bytes(FRAME_PAYLOAD))
        self.assertEqual(len(pkt), FRAME_TOTAL)
        self.assertEqual(pkt[0], 0x01)
        self.assertEqual(pkt[1:4], b"\x00\x00\x00")
        self.assertEqual(struct.unpack("<I", pkt[4:8])[0], FRAME_TOTAL)
        self.assertEqual(pkt[8:16], b"\x00" * 8)
        self.assertEqual(FRAME_TOTAL, 1024016)

    def test_bars_and_solid(self):
        bars = bars_rgba()
        self.assertEqual(bars.shape, (FRAME_H, FRAME_W, 4))
        self.assertEqual(bars.dtype, np.uint8)
        self.assertEqual(tuple(bars[0, 0]), (255, 0, 0, 255))
        self.assertEqual(tuple(bars[0, 80]), (0, 255, 0, 255))
        self.assertEqual(tuple(bars[399, 0]), (55, 0, 0, 255))

        solid = solid_rgba((255, 128, 0))
        self.assertEqual(tuple(solid[10, 10]), (255, 128, 0, 255))
        black = black_rgba()
        self.assertEqual(tuple(black[200, 320]), (0, 0, 0, 255))

        self.assertEqual(parse_color("#ff8000"), (255, 128, 0))
        self.assertEqual(parse_color("00ff10"), (0, 255, 16))

    def test_build_test_rgba_sizes(self):
        for source in ("彩条", "黑屏"):
            rgba, desc = build_test_rgba(source)
            self.assertEqual(len(rgba), FRAME_PAYLOAD)
            self.assertTrue(desc)

    def test_image_fit_cover_stretch_and_flip(self):
        fd, path = tempfile.mkstemp(suffix=".png")
        os.close(fd)
        try:
            Image.new("RGB", (200, 100), (255, 0, 0)).save(path)

            fit = image_rgba(path, "fit")
            self.assertEqual(tuple(fit[0, 0]), (0, 0, 0, 255))
            self.assertEqual(tuple(fit[200, 320]), (255, 0, 0, 255))
            self.assertEqual(tuple(fit[399, 0]), (0, 0, 0, 255))

            cover = image_rgba(path, "cover")
            self.assertEqual(tuple(cover[0, 0]), (255, 0, 0, 255))
            self.assertEqual(tuple(cover[399, 639]), (255, 0, 0, 255))

            stretch = image_rgba(path, "stretch")
            self.assertEqual(tuple(stretch[0, 0]), (255, 0, 0, 255))

            # 左红右蓝 -> 180° 后角点应当交换
            img = Image.new("RGB", (100, 100), (0, 0, 0))
            for y in range(100):
                for x in range(100):
                    img.putpixel((x, y), (255, 0, 0) if x < 50 else (0, 0, 255))
            img.save(path)
            arr = image_rgba(path, "stretch")
            self.assertEqual(tuple(arr[0, 0]), (255, 0, 0, 255))
            flipped = flip180_rgba(arr)
            self.assertEqual(tuple(flipped[0, 0]), (0, 0, 255, 255))
            self.assertEqual(tuple(flipped[FRAME_H - 1, FRAME_W - 1]), (255, 0, 0, 255))
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass


class TestLcdStatus(unittest.TestCase):
    def test_parse(self):
        st = LcdStatus(bytes(bytearray.fromhex("8002900101b90a00")))
        self.assertEqual(st.width, 640)
        self.assertEqual(st.height, 400)
        self.assertTrue(st.screen_open)
        self.assertEqual(st.luminance, 0xB9)
        self.assertEqual(st.roll, 10)


class TestYuv(unittest.TestCase):
    def test_yv12_matches_scalar_reference(self):
        w, h = 16, 12
        rng = np.random.RandomState(7)
        y = rng.randint(0, 256, size=(h, w)).astype(np.uint8)
        u = rng.randint(0, 256, size=(h // 2, w // 2)).astype(np.uint8)
        v = rng.randint(0, 256, size=(h // 2, w // 2)).astype(np.uint8)
        buf = y.tobytes() + v.tobytes() + u.tobytes()

        rgb = decode_frame("YV12", buf, w, h)
        self.assertEqual(rgb.shape, (h, w, 3))
        for yy in range(h):
            for xx in range(w):
                exp = _ref_yuv(
                    int(y[yy, xx]),
                    int(u[yy // 2, xx // 2]),
                    int(v[yy // 2, xx // 2]),
                )
                got = tuple(int(c) for c in rgb[yy, xx])
                self.assertEqual(got, exp, "pixel (%d,%d)" % (xx, yy))

    def test_i420_plane_order(self):
        w, h = 8, 6
        y = np.full((h, w), 100, dtype=np.uint8)
        u = np.full((h // 2, w // 2), 180, dtype=np.uint8)
        v = np.full((h // 2, w // 2), 60, dtype=np.uint8)
        buf_yv12 = y.tobytes() + v.tobytes() + u.tobytes()
        buf_i420 = y.tobytes() + u.tobytes() + v.tobytes()
        rgb_yv12 = decode_frame("YV12", buf_yv12, w, h)
        rgb_i420 = decode_frame("I420", buf_i420, w, h)
        self.assertTrue(np.array_equal(rgb_yv12, rgb_i420))

    def test_full_range_white_and_black(self):
        # 2x2: Y=255, V=128, U=128 -> 白色；Y=0 -> 黑色
        white = decode_frame("YV12", bytes([255] * 4 + [128, 128]), 2, 2)
        self.assertTrue(np.all(white == 255))
        black = decode_frame("YV12", bytes([0] * 4 + [128, 128]), 2, 2)
        self.assertTrue(np.all(black == 0))

    def test_nv12_and_yuy2_shapes(self):
        w, h = 8, 6
        y = np.full((h, w), 128, dtype=np.uint8)
        uv = np.full((h // 2, w // 2, 2), 128, dtype=np.uint8)
        rgb = decode_frame("NV12", y.tobytes() + uv.tobytes(), w, h)
        self.assertEqual(rgb.shape, (h, w, 3))
        yuy2 = np.full((h, w // 2, 4), 128, dtype=np.uint8)
        rgb2 = decode_frame("YUY2", yuy2.tobytes(), w, h)
        self.assertEqual(rgb2.shape, (h, w, 3))


class TestFrameAssembler(unittest.TestCase):
    @staticmethod
    def _make_frame(payload, info=0x0F):
        pts = struct.pack("<I", 692)
        scr = pts[:2] + pts  # 6 B；前 2 字节与 PTS 一致（协议校验条件）
        header = bytes(bytearray([0x0C, info])) + pts + scr
        return header + payload

    @staticmethod
    def _payload(size):
        return (np.arange(size, dtype=np.uint32) % 251).astype(np.uint8).tobytes()

    def test_assemble_single_frame_with_16k_chunks(self):
        w, h = 640, 480
        frame_size = w * h * 3 // 2
        payload = self._payload(frame_size)
        stream = self._make_frame(payload)
        self.assertEqual(len(stream), frame_size + 12)

        asm = FrameAssembler(frame_size, BULK_CHUNK)
        result = None
        for off in range(0, len(stream), BULK_CHUNK):
            chunk = stream[off : off + BULK_CHUNK]
            result = asm.feed(chunk)
            if result is not None:
                self.assertEqual(off + len(chunk), len(stream))
        self.assertIsNotNone(result)
        self.assertEqual(len(result), frame_size)
        self.assertEqual(result[:64], payload[:64])
        self.assertEqual(result[-64:], payload[-64:])
        self.assertEqual(asm.hdr_len, 12)
        self.assertEqual(asm.hdr_info, 0x0F)
        self.assertEqual(asm.dropped, 0)

    def test_drops_garbage_short_packet_then_recovers(self):
        frame_size = 64
        payload = bytes(bytearray(range(64)))
        stream = self._make_frame(payload)
        asm = FrameAssembler(frame_size, BULK_CHUNK)
        # 一个短包（垃圾数据）应整块丢弃
        self.assertIsNone(asm.feed(b"\x00" * 10))
        self.assertGreaterEqual(asm.dropped, 1)
        # 随后完整的合法帧（小于 chunk，以短包结束）应能恢复交付
        res = asm.feed(stream)
        self.assertEqual(res, payload)

        # 正常路径用短包交付（把 chunk 调小，让最后一包短）
        asm2 = FrameAssembler(frame_size, 32)
        self.assertIsNone(asm2.feed(stream[:32]))
        res2 = asm2.feed(stream[32:64])
        self.assertIsNone(res2)
        res3 = asm2.feed(stream[64:])
        self.assertEqual(res3, payload)

    def test_bad_header_dropped(self):
        frame_size = 64
        payload = bytes(bytearray(range(64)))
        bad = self._make_frame(payload, info=0x4F)  # ERR=1
        self.assertEqual(len(bad), frame_size + 12)
        self.assertFalse(header_ok(bad, 0, bad[0]))
        asm = FrameAssembler(frame_size, 32)
        self.assertIsNone(asm.feed(bad[:32]))
        self.assertIsNone(asm.feed(bad[32:64]))
        self.assertIsNone(asm.feed(bad[64:]))  # 最后一包是短包 -> 丢弃
        self.assertGreaterEqual(asm.dropped, 1)


class TestUvcDescriptors(unittest.TestCase):
    def test_config_with_standard_frame(self):
        body = (
            _interface_desc()
            + _format_uncompressed()
            + _frame_standard(idx=4, w=640, h=480)
        )
        raw = _config_desc(9 + len(body)) + body
        formats = parse_uvc_formats(raw)
        self.assertEqual(len(formats), 1)
        fmt = formats[0]
        self.assertEqual(fmt.name, "YV12")
        self.assertEqual(fmt.mapping, "YV12")
        self.assertEqual(fmt.index, 1)
        self.assertEqual(len(fmt.frames), 1)
        fr = fmt.frames[0]
        self.assertEqual(fr.index, 4)
        self.assertEqual(fr.width, 640)
        self.assertEqual(fr.height, 480)
        self.assertEqual(fr.max_frame_size, 460800)
        self.assertEqual(fr.default_interval, 333333)
        self.assertAlmostEqual(fr.fps, 30.0, places=2)

        options = build_options(formats)
        self.assertEqual(len(options), 1)
        opt = options[0]
        self.assertEqual(opt.label, "YV12  640×480 @30.0fps")
        self.assertEqual(opt.frame_bytes, 460800)
        self.assertEqual(pick_default_option_index(options), 0)

    def test_short_frame_descriptor(self):
        raw = _interface_desc() + _format_uncompressed() + _frame_short(
            idx=1, w=1280, h=960
        )
        fr = parse_frame_descriptor(raw, len(_interface_desc()) + len(_format_uncompressed()), 26)
        self.assertIsNotNone(fr)
        self.assertEqual(fr.width, 1280)
        self.assertEqual(fr.height, 960)
        self.assertEqual(fr.max_frame_size, 0)
        self.assertEqual(fr.default_interval, 333333)
        self.assertEqual(fr.intervals, [333333])

        formats = parse_uvc_formats(raw)
        # 1280×960 YV12 @30 需要 55MB/s，会被带宽过滤掉
        self.assertEqual(build_options(formats), [])
        self.assertEqual(formats[0].frames[0].width, 1280)

    def test_fallback_default_option(self):
        opt = default_stream_option()
        self.assertEqual(opt.mapping, "YV12")
        self.assertEqual(opt.format_index, 1)
        self.assertEqual(opt.frame_index, 4)
        self.assertEqual(opt.width, 640)
        self.assertEqual(opt.height, 480)
        self.assertEqual(opt.frame_bytes, 460800)


class _FakeEp(object):
    def __init__(self, addr):
        self.bEndpointAddress = addr


class _FakeIface(object):
    def __init__(self, num, alt):
        self.bInterfaceNumber = num
        self.bAlternateSetting = alt


class _FakeLcdDevice(object):
    lcd_ep_out = 0x01

    def __init__(self):
        self.writes = 0
        self._lock = threading.Lock()

    def write_bulk(self, ep_addr, data, timeout=5000):
        with self._lock:
            self.writes += 1
        return len(data)


class _FakeUvcDevice(object):
    """只实现 UvcCamera 会用到的接口，用来跑通 start/probe/read/stop 流程。"""

    def __init__(self, frame_stream):
        self.gate = threading.RLock()
        self.uvc_vs_if = _FakeIface(1, 0)
        self.uvc_vs_ep_in = _FakeEp(0x81)
        self.claimed = set()

        self.ctrl_in_calls = []
        self.ctrl_out_calls = []
        self.set_if_calls = []
        self.clear_halt_calls = []
        self.display_modes = []

        self._stream = bytearray(frame_stream)
        self._pos = 0

    def is_claimed(self, n):
        return n in self.claimed

    def claim_interface(self, n, alt=0, label=""):
        self.claimed.add(n)
        return True

    def release_interface(self, n):
        self.claimed.discard(n)
        return True

    def set_interface(self, n, alt):
        self.set_if_calls.append((n, alt))

    def clear_halt(self, ep_addr):
        self.clear_halt_calls.append(ep_addr)

    def set_display_mode(self, mode):
        self.display_modes.append(mode)

    def ctrl_in(self, req, value, index, length, timeout=2000):
        self.ctrl_in_calls.append((req, value, index, length))
        if req == 0x81 and value == 0x0100:
            b = bytearray(34)
            struct.pack_into("<H", b, 0, 1)
            b[2] = 1
            b[3] = 4
            struct.pack_into("<I", b, 4, 333333)
            struct.pack_into("<I", b, 18, 460800)
            struct.pack_into("<I", b, 22, 16384)
            return bytes(b[:length])
        if req == 0x83 and value == 0x0100:
            b = bytearray(34)
            b[2] = 1
            b[3] = 4
            struct.pack_into("<I", b, 18, 19693440)
            struct.pack_into("<I", b, 22, 19693452)
            return bytes(b[:length])
        return bytes(length)

    def ctrl_out(self, req, value, index, data, timeout=2000):
        self.ctrl_out_calls.append((req, value, index, bytes(data)))
        return len(data)

    def read_bulk(self, ep_addr, size, timeout=1000):
        if self._pos < len(self._stream):
            chunk = bytes(self._stream[self._pos : self._pos + size])
            self._pos += len(chunk)
            return chunk
        time.sleep(0.02)
        raise UsbTimeout("fake timeout")


class TestWithFakeDevice(unittest.TestCase):
    def test_display_sender_writes_frames(self):
        dev = _FakeLcdDevice()
        sender = DisplaySender(dev)
        sender.start(bytes(bytearray(16)), fps=20.0)
        deadline = time.time() + 1.0
        while dev.writes < 1 and time.time() < deadline:
            time.sleep(0.01)
        sender.stop()
        self.assertGreaterEqual(dev.writes, 1)
        self.assertEqual(sender.fails, 0)

    def test_uvc_camera_start_receive_stop(self):
        w, h = 640, 480
        frame_size = w * h * 3 // 2
        payload = (np.arange(frame_size, dtype=np.uint32) % 251).astype(np.uint8).tobytes()
        pts = struct.pack("<I", 692)
        header = bytes(bytearray([0x0C, 0x0F])) + pts + pts[:2] + pts
        stream = header + payload

        fake = _FakeUvcDevice(stream)
        got = threading.Event()
        frames = []

        def on_frame(rgb, fw, fh, info):
            frames.append((rgb.shape, fw, fh, info))
            got.set()

        cam = UvcCamera(fake, on_frame=on_frame)
        opt = StreamOption(
            "YV12", "YV12", 1, 4, w, h, 30.0, frame_size, 333333,
            available_frame_indices=[1, 2, 3, 4],
        )
        cam.start(opt, restore_display=True)
        self.assertTrue(got.wait(3.0), "没有收到模拟摄像头帧")
        self.assertEqual(frames[0][0], (h, w, 3))
        self.assertEqual(frames[0][1], w)
        self.assertEqual(frames[0][2], h)
        cam.stop()

        # 检查关键控制序列
        out_values = [(req, value, data) for req, value, idx, data in fake.ctrl_out_calls]
        self.assertIn((0x01, 0x0D0D, b"\x01"), out_values)   # 开相机
        self.assertIn((0x01, 0x0606, b"\x00"), out_values)   # commit 后 XU
        self.assertIn((0x01, 0x0D0D, b"\x00"), out_values)   # 停流时关相机
        commit_calls = [c for c in fake.ctrl_out_calls if c[1] == 0x0200]
        self.assertTrue(commit_calls, "缺少 SET_CUR(commit)")
        self.assertIn(2, fake.display_modes)                 # restore_display
        self.assertIn(0x81, fake.clear_halt_calls)
        self.assertIn((1, 0), fake.set_if_calls)             # stop 时切回 alt0
        self.assertFalse(fake.is_claimed(1))                 # stop 释放 VS
        self.assertGreaterEqual(cam.frames, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
