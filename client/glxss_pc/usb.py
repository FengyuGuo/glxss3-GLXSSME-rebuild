# -*- coding: utf-8 -*-
"""GLXSS G25（2e09:0030）USB 基础层。

一个设备句柄、一个 fd：LCD(if3)、UVC(if0/if1)、HID(if2) 全部复用。
所有控制传输、接口 claim/release、setInterface、LCD bulk OUT 都走同一把
可重入锁（对应 Android App 的 UsbGate），避免 1 MB 的 LCD 帧中间插入控制请求；
UVC bulk IN 读流不占用这把锁，以便投屏和摄像头并发。
"""

import threading
import time

try:
    import usb.core
    import usb.util
    from usb.core import USBError, USBTimeoutError
    PYUSB_AVAILABLE = True
except Exception:  # pragma: no cover - 取决于运行环境
    usb = None
    PYUSB_AVAILABLE = False

    class USBError(Exception):
        pass

    class USBTimeoutError(USBError):
        pass


VID_NORMAL = 0x2E09
PID_NORMAL = 0x0030
VID_BOOT = 0x03E7
PID_BOOT = 0x2150

IFACE_LCD = 3
IFACE_HID = 2

UVC_CLASS = 0x0E
UVC_SUBCLASS_VC = 0x01
UVC_SUBCLASS_VS = 0x02

# 与 Android App 的 UsbGate 等价：跨线程互斥，同线程可重入。
USB_IO_LOCK = threading.RLock()


class GlassesError(Exception):
    """可以直接展示给用户的错误。"""


class DeviceGone(GlassesError):
    """设备断开或重新枚举。"""


class UsbTimeout(GlassesError):
    """USB 传输超时（通常表示设备在线，但当前没有数据）。"""


def _errno_of(error):
    n = getattr(error, "errno", None)
    if n is None:
        n = getattr(error, "backend_error_code", None)
    try:
        return int(n)
    except Exception:
        return None


def _err_text(error):
    try:
        return "%s" % error
    except Exception:
        return "USB error"


def is_timeout(error):
    if isinstance(error, USBTimeoutError):
        return True
    n = _errno_of(error)
    text = _err_text(error).lower()
    return n in (-7, 60, 110) or "timeout" in text or "timed out" in text


def is_no_device(error):
    n = _errno_of(error)
    text = _err_text(error).lower()
    return (
        n in (-4, 19)
        or "no such device" in text
        or "device disconnected" in text
        or ("no device" in text and "backend" not in text)
    )


def usb_error_message(error, doing=""):
    n = _errno_of(error)
    text = _err_text(error).lower()
    hints = []
    if is_timeout(error):
        hints.append("超时：设备没有在时限内响应。检查是否被其他程序占用，或固件媒体流水线是否卡死。")
    elif is_no_device(error):
        hints.append("设备已断开/重新枚举：拔插眼镜后重试。")
    elif n in (-13, 13) or "access" in text or "permission" in text:
        hints.append("权限不足：Linux 配置 udev 规则或用 sudo；Windows 用 Zadig 把接口绑定到 WinUSB。")
    elif n in (-16, 16, -6) or "busy" in text or "claimed" in text:
        hints.append("接口忙：关闭厂商 App/其他占用程序；Linux 会自动尝试 detach 内核驱动。")
    elif "not supported" in text or "not implemented" in text:
        hints.append("当前驱动/后端不支持该操作：Windows 需要 WinUSB/libusb 驱动。")
    elif "no backend" in text or "libusb" in text:
        hints.append("找不到 libusb 后端：Linux 安装 libusb-1.0-0；Windows 提供 libusb-1.0.dll。")
    base = ("%s失败: %s" % (doing, error)) if doing else _err_text(error)
    if hints:
        return base + "\n提示：" + " ".join(hints)
    return base


def _u16le(data, off=0):
    return data[off] | (data[off + 1] << 8)


def _u32le(data, off=0):
    return (
        data[off]
        | (data[off + 1] << 8)
        | (data[off + 2] << 16)
        | (data[off + 3] << 24)
    )


class LcdStatus(object):
    """0xA1/0x04 返回的 8 字节 LCD 状态。"""

    def __init__(self, raw):
        self.raw = bytes(raw[:8])
        self.width = _u16le(self.raw, 0)
        self.height = _u16le(self.raw, 2)
        self.screen_open = self.raw[4] != 0
        self.luminance = self.raw[5]
        self.roll = _u16le(self.raw, 6)

    def hex(self):
        return "".join("%02x" % b for b in self.raw)

    def __str__(self):
        return "%d×%d 屏=%s 亮度=%d roll=%d (raw=%s)" % (
            self.width,
            self.height,
            "开" if self.screen_open else "关",
            self.luminance,
            self.roll,
            self.hex(),
        )


class GlassesDevice(object):
    """打开并持有 GLXSS G25 正常模式设备。"""

    def __init__(self, log=None):
        self._log = log or (lambda msg: None)
        self.dev = None
        self.is_open = False

        self.claimed = []      # interface numbers
        self.detached = []     # interface numbers whose kernel driver we detached

        self.lcd_if = None
        self.lcd_ep_out = None
        self.uvc_vc_if = None
        self.uvc_vs_if = None
        self.uvc_vs_ep_in = None
        self.hid_if = None

        self._gate = USB_IO_LOCK

    @property
    def gate(self):
        return self._gate

    @property
    def has_lcd(self):
        return self.dev is not None and self.lcd_ep_out is not None

    @property
    def has_uvc(self):
        return self.dev is not None and self.uvc_vs_ep_in is not None

    # ------------------------------------------------------------------
    # 打开 / 扫描 / claim
    # ------------------------------------------------------------------
    def open(self):
        if not PYUSB_AVAILABLE:
            raise GlassesError(
                "缺少 pyusb。请先安装：\n"
                "  python3 -m pip install pyusb\n"
                "Linux 还需要 libusb-1.0-0；Windows 需要 libusb-1.0.dll 并用 Zadig 绑定 WinUSB。"
            )
        try:
            dev = usb.core.find(idVendor=VID_NORMAL, idProduct=PID_NORMAL)
        except Exception as e:
            raise GlassesError(usb_error_message(e, "枚举 USB 设备"))
        if dev is None:
            try:
                boot = usb.core.find(idVendor=VID_BOOT, idProduct=PID_BOOT)
            except Exception:
                boot = None
            if boot is not None:
                raise GlassesError(
                    "检测到眼镜处于引导模式 03e7:2150（Myriad ROM boot）。\n"
                    "请先用 Android App 或 `python code/glxss.py flash <固件> --yes` 灌入固件，\n"
                    "等它重新枚举为 2e09:0030 后再连接本客户端。"
                )
            raise GlassesError(
                "未找到 GLXSS G25 正常模式设备 2e09:0030。\n"
                "  * 确认眼镜已连接、不是引导模式 03e7:2150；\n"
                "  * Linux 检查 udev 权限；Windows 请用 Zadig 绑定 WinUSB。"
            )

        self.dev = dev
        try:
            self._ensure_configuration()
            self._scan_interfaces()
            self._log(
                "发现设备 2e09:0030 bus=%s addr=%s：LCD=%s UVC_VC=%s UVC_VS=%s HID=%s"
                % (
                    getattr(dev, "bus", "?"),
                    getattr(dev, "address", "?"),
                    self._iface_desc(self.lcd_if),
                    self._iface_desc(self.uvc_vc_if),
                    self._iface_desc(self.uvc_vs_if),
                    self._iface_desc(self.hid_if),
                )
            )
            self._claim_all()
        except Exception:
            self.close()
            raise
        self.is_open = True
        return self

    @staticmethod
    def _iface_desc(intf):
        if intf is None:
            return "-"
        return "if%d/alt%d/0x%02x" % (
            intf.bInterfaceNumber,
            intf.bAlternateSetting,
            intf.bInterfaceClass,
        )

    def _ensure_configuration(self):
        try:
            self.dev.get_active_configuration()
            return
        except Exception:
            pass
        try:
            self.dev.set_configuration()
        except Exception as e:
            self._log("set_configuration 失败（继续尝试）: %s" % e)

    def _scan_interfaces(self):
        lcd_cands = []
        vs_cands = []
        vc_if = None
        hid_if = None

        for cfg in list(self.dev):
            for intf in cfg:
                cls = intf.bInterfaceClass
                sub = intf.bInterfaceSubClass
                num = intf.bInterfaceNumber
                alt = intf.bAlternateSetting
                eps = list(intf)

                if cls == 0xFF:
                    for ep in eps:
                        addr = ep.bEndpointAddress
                        attrs = ep.bmAttributes & 0x03
                        if attrs != 0x02 or (addr & 0x80):
                            continue
                        score = 0
                        if addr == 0x01:
                            score += 50
                        if num == IFACE_LCD:
                            score += 20
                        if alt == 0:
                            score += 1
                        lcd_cands.append((score, intf, ep))

                elif cls == UVC_CLASS and sub == UVC_SUBCLASS_VC:
                    if vc_if is None or alt == 0:
                        vc_if = intf

                elif cls == UVC_CLASS and sub == UVC_SUBCLASS_VS:
                    for ep in eps:
                        addr = ep.bEndpointAddress
                        attrs = ep.bmAttributes & 0x03
                        if attrs == 0x02 and (addr & 0x80):
                            # 优先 alt=0（GLXSS 的 alt=0 就带 0x81），其次接口号/alt 最小
                            vs_cands.append((0 if alt == 0 else 1, num, alt, intf, ep))
                            break

                elif cls == 0x03:  # HID
                    if hid_if is None or alt == 0:
                        hid_if = intf

        if lcd_cands:
            lcd_cands.sort(key=lambda item: -item[0])
            self.lcd_if = lcd_cands[0][1]
            self.lcd_ep_out = lcd_cands[0][2].bEndpointAddress

        if vs_cands:
            vs_cands.sort(key=lambda item: (item[0], item[1], item[2]))
            self.uvc_vs_if = vs_cands[0][3]
            self.uvc_vs_ep_in = vs_cands[0][4]

        self.uvc_vc_if = vc_if
        self.hid_if = hid_if

    def _claim_all(self):
        # 顺序与 Android App 一致：LCD -> UVC VC -> HID -> UVC VS
        if self.lcd_if is not None:
            self.claim_interface(
                self.lcd_if.bInterfaceNumber, self.lcd_if.bAlternateSetting, "LCD"
            )
        if self.uvc_vc_if is not None:
            self.claim_interface(
                self.uvc_vc_if.bInterfaceNumber,
                self.uvc_vc_if.bAlternateSetting,
                "UVC VC",
            )
        if self.hid_if is not None:
            self.claim_interface(
                self.hid_if.bInterfaceNumber, self.hid_if.bAlternateSetting, "HID"
            )
        if self.uvc_vs_if is not None:
            self.claim_interface(
                self.uvc_vs_if.bInterfaceNumber,
                self.uvc_vs_if.bAlternateSetting,
                "UVC VS",
            )

    def is_claimed(self, if_num):
        return if_num in self.claimed

    def claim_interface(self, if_num, alt=0, label=""):
        if self.dev is None:
            return False
        if if_num in self.claimed:
            return True
        name = label or ("interface %d" % if_num)

        # 摘掉内核驱动（Linux: uvcvideo / hid-generic 等）
        try:
            self.dev.detach_kernel_driver(if_num)
            if if_num not in self.detached:
                self.detached.append(if_num)
            self._log("已 detach 内核驱动: %s (if%d)" % (name, if_num))
        except Exception:
            # 没有内核驱动、平台不支持（Windows）或本来就没绑定，都无妨
            pass

        try:
            with self._gate:
                usb.util.claim_interface(self.dev, if_num)
                if alt:
                    self.dev.set_interface(if_num, alt)
            self.claimed.append(if_num)
            self._log("claim %s (if%d alt%d) 成功" % (name, if_num, alt))
            return True
        except Exception as e:
            self._log(
                "claim %s (if%d) 失败: %s\n"
                "  * 关闭厂商 App/其他占用 USB 的程序；\n"
                "  * Linux 检查 udev 权限；Windows 用 Zadig 绑定 WinUSB。"
                % (name, if_num, e)
            )
            return False

    def release_interface(self, if_num):
        if self.dev is None:
            return False
        try:
            with self._gate:
                usb.util.release_interface(self.dev, if_num)
        except Exception as e:
            self._log("release interface %d 失败: %s" % (if_num, e))
            return False
        if if_num in self.claimed:
            self.claimed.remove(if_num)
        return True

    def close(self):
        dev = self.dev
        if dev is None:
            return
        with self._gate:
            for num in list(reversed(self.claimed)):
                try:
                    usb.util.release_interface(dev, num)
                except Exception:
                    pass
            self.claimed = []
            for num in list(self.detached):
                try:
                    dev.attach_kernel_driver(num)
                except Exception:
                    pass
            self.detached = []
            try:
                usb.util.dispose_resources(dev)
            except Exception:
                pass
        self.dev = None
        self.is_open = False
        self.lcd_if = None
        self.lcd_ep_out = None
        self.uvc_vc_if = None
        self.uvc_vs_if = None
        self.uvc_vs_ep_in = None
        self.hid_if = None
        self._log("设备已断开")

    # ------------------------------------------------------------------
    # 控制传输 / 端点 / bulk
    # ------------------------------------------------------------------
    def _make_error(self, error, doing):
        if is_no_device(error):
            return DeviceGone(usb_error_message(error, doing))
        if is_timeout(error):
            return UsbTimeout(usb_error_message(error, doing))
        return GlassesError(usb_error_message(error, doing))

    def ctrl_raw(self, bm_request_type, request, value, index, data_or_length, timeout=2000):
        if self.dev is None:
            raise GlassesError("设备未连接")
        try:
            with self._gate:
                ret = self.dev.ctrl_transfer(
                    bm_request_type,
                    request,
                    value,
                    index,
                    data_or_length,
                    timeout=timeout,
                )
        except Exception as e:
            raise self._make_error(e, "控制传输 0x%02x/0x%02x" % (bm_request_type, request))
        if isinstance(ret, (bytes, bytearray)):
            return bytes(ret)
        if isinstance(ret, int):
            return ret
        return bytes(ret)

    def ctrl_in(self, request, value, index, length, timeout=2000):
        """0xA1（Device-to-Host | Class | Interface），返回 bytes。"""
        return self.ctrl_raw(0xA1, request, value, index, length, timeout=timeout)

    def ctrl_out(self, request, value, index, data, timeout=2000):
        """0x21（Host-to-Device | Class | Interface），返回写入字节数。"""
        return self.ctrl_raw(0x21, request, value, index, bytes(data), timeout=timeout)

    def clear_halt(self, ep_address):
        return self.ctrl_raw(0x02, 0x01, 0x0000, ep_address, 0, timeout=2000)

    def set_interface(self, if_num, alt):
        if self.dev is None:
            raise GlassesError("设备未连接")
        try:
            with self._gate:
                self.dev.set_interface(if_num, alt)
        except Exception as e:
            raise self._make_error(e, "setInterface(if%d alt=%d)" % (if_num, alt))

    def write_bulk(self, ep_addr, data, timeout=5000, attempts=3):
        if self.dev is None:
            raise GlassesError("设备未连接")
        data = bytes(data)
        total = len(data)
        off = 0
        failures = 0

        with self._gate:
            while off < total:
                chunk = data if off == 0 else data[off:]
                try:
                    n = self.dev.write(ep_addr, chunk, timeout=timeout)
                except Exception as e:
                    if is_no_device(e):
                        raise DeviceGone(usb_error_message(e, "bulk OUT 0x%02x" % ep_addr))
                    failures += 1
                    if failures >= attempts:
                        raise self._make_error(
                            e, "bulk OUT 0x%02x（已写 %d/%d B）" % (ep_addr, off, total)
                        )
                    time.sleep(0.05)
                    continue
                if not n:
                    failures += 1
                    if failures >= attempts:
                        raise GlassesError(
                            "bulk OUT 0x%02x 连续返回 0 字节（offset %d/%d）"
                            % (ep_addr, off, total)
                        )
                    time.sleep(0.05)
                    continue
                off += int(n)
                failures = 0
        return off

    def read_bulk(self, ep_addr, size, timeout=1000):
        if self.dev is None:
            raise GlassesError("设备未连接")
        try:
            data = self.dev.read(ep_addr, size, timeout=timeout)
            return bytes(data)
        except USBTimeoutError:
            raise UsbTimeout("bulk IN 0x%02x 超时" % ep_addr)
        except Exception as e:
            if is_timeout(e):
                raise UsbTimeout("bulk IN 0x%02x 超时" % ep_addr)
            if is_no_device(e):
                raise DeviceGone(usb_error_message(e, "bulk IN 0x%02x" % ep_addr))
            raise GlassesError(usb_error_message(e, "bulk IN 0x%02x" % ep_addr))

    # ------------------------------------------------------------------
    # LCD 控制（docs/ch-display.md §3；注意 0x02=屏开关，0x03=roll）
    # ------------------------------------------------------------------
    def lcd_status(self):
        raw = self.ctrl_in(0x04, 0, IFACE_LCD, 8)
        if len(raw) < 8:
            raise GlassesError("LCD 状态只返回 %d 字节（预期 8）" % len(raw))
        return LcdStatus(raw)

    def set_brightness(self, value):
        value = int(value)
        if value < 0 or value > 255:
            raise GlassesError("亮度必须在 0..255（实测有效范围 100..254）")
        return self.ctrl_in(0x01, value, IFACE_LCD, 1)

    def set_screen(self, on):
        return self.ctrl_in(0x02, 1 if on else 0, IFACE_LCD, 1)

    def set_roll(self, roll):
        return self.ctrl_in(0x03, int(roll) & 0xFF, IFACE_LCD, 1)

    def set_display_mode(self, mode):
        mode = int(mode)
        if mode < 0 or mode > 2:
            raise GlassesError("显示模式必须在 0..2（1=待机/logo，2=投屏）")
        return self.ctrl_in(0x05, mode, IFACE_LCD, 1)

    def prepare_display(self):
        """开屏 + 切投屏模式（docs/ch-display.md §3.3）。"""
        self.set_screen(True)
        self.set_display_mode(2)

    # ------------------------------------------------------------------
    # HID 版本（可选）
    # ------------------------------------------------------------------
    def read_version(self):
        if self.dev is None:
            return None
        data = self.ctrl_in(0x17, 0, IFACE_HID, 24)
        if len(data) < 16:
            return None
        raw = data[:16].split(b"\x00", 1)[0]
        try:
            text = raw.decode("ascii", "replace").strip()
        except Exception:
            text = ""
        return text or None
