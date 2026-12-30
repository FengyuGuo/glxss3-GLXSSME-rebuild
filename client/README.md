# client/ —— GLXSS G25 PC 桌面客户端

面向 **计算机** 的 GLXSS G25（亮亮视野 AR 眼镜）客户端，当前实现基础功能：

- **显示测试图**：彩条 / 纯色 / 黑屏 / 本地图片（PNG、JPG 等），支持 `fit` / `cover` / `stretch`
  与软件 180° 翻转，按指定帧率持续发送到眼镜屏幕（640×400 RGBA，bulk OUT EP 0x01）。
- **屏幕控制**：开屏 / 关屏、显示模式 2、亮度、读取 LCD 状态。
- **读取相机图像**：UVC 1.10 摄像头（YV12 等）协商、16 KiB 分块收流、组帧、YUV→RGB 预览，
  支持多档位选择、保存 PNG 快照。

> 协议依据：`docs/ch-display.md`、`docs/ch-uvc.md`、`docs/ch-usb.md` 以及 `app/` 中的 Kotlin 实现。
> 固件加载/恢复不在本客户端的基础功能内；如果眼镜处于 `03e7:2150` 引导模式，
> 请先用 `code/glxss.py flash` 或 Android App 灌入固件，让它重枚举为 `2e09:0030`。

## 1. 安装

```bash
python3 -m pip install -r client/requirements.txt
# 等价于：pip install pyusb pillow numpy
```

- Linux 还需要 `libusb-1.0-0`，以及访问设备的权限（见下面的 udev 规则）。
- Windows 需要 `libusb-1.0.dll`，并用 Zadig 把眼镜接口绑定到 **WinUSB**。
- 依赖：Python 3.6+、`tkinter`（Linux 上通常是 `python3-tk` 包）、`pyusb`、`Pillow`、`numpy`。

### Linux udev（推荐）

`/etc/udev/rules.d/99-glxss.rules`：

```udev
SUBSYSTEM=="usb", ATTR{idVendor}=="2e09", ATTR{idProduct}=="0030", MODE="0666"
SUBSYSTEM=="usb", ATTR{idVendor}=="03e7", ATTR{idProduct}=="2150", MODE="0666"
```

```bash
sudo udevadm control --reload-rules && sudo udevadm trigger
```

客户端打开设备时会自动尝试 detach `uvcvideo` / `hid-generic` 等内核驱动；退出时尽量重新 attach。
如果接口仍被占用，请关闭 Android App、厂商 App 或其他 UVC 程序。

## 2. 运行

```bash
python3 client/glxss_client.py
```

使用步骤：

1. 插上眼镜，确认处于正常模式 `2e09:0030`，点击 **连接眼镜**。
2. 「显示测试图」页：
   - 选择图源（彩条 / 纯色 / 黑屏 / 本地图片），设置映射方式、翻转、帧率；
   - 可点 **生成预览** 先在 PC 上查看 640×400 结果；
   - 点 **发送到眼镜** 开始持续发送，**停止发送** 结束；
   - 右侧「屏幕控制」可开关屏、设显示模式 2、调亮度、读取状态。
3. 「摄像头」页：
   - 选择档位（默认 YV12 640×480 @30），点 **启动摄像头**；
   - 预览会显示在窗口中，状态栏显示实时 fps / 帧数 / 丢弃数；
   - 点 **保存快照** 保存当前画面为 PNG；
   - **停止摄像头** 会按协议做 `setInterface(alt0)`、清端点 HALT、释放 VS，并发 XU `0x0d0d=0` 关闭相机。

## 3. 协议要点（实现细节）

### 显示

- 帧 = 16 B 头 + 640×400 RGBA8888：
  `format=1`，`totalLen=1,024,016`（LE u32，含头），`extended[8]=0`。
- 控制请求（`bmRequestType=0xA1`，`wIndex=3`，`wLength=1`）：
  - `0x01` 亮度（实测有效 100..254）
  - `0x02` 屏开关（1=开，0=关）
  - `0x03` roll
  - `0x04` 读状态（8 B）
  - `0x05` 显示模式（2=只显示 RGB 投屏）
- 发帧前先 `0x02=1` + `0x05=2`，否则可能出现「帧写进去但屏不亮」。

### 摄像头（UVC）

- VC=if0，VS=if1（alt=0 即带 `0x81` bulk IN），UVC 1.10，probe 结构 34 B。
- 原厂初始化序列已按文档实现：显示模式/状态读取、XU `0x0d0d` 开相机 → probe
  （GET_CUR/MIN/MAX 两轮、热身帧档、目标档两次）→ commit → XU `0x0606` ×2 →
  CLEAR_FEATURE(ENDPOINT_HALT)。
- 主机侧单次 bulk 读 16 KiB，按「短包 = 帧边界」组帧；UVC payload header 为 12 B
  （`0C 0F` + PTS + SCR），整帧只有一个 header；长度/header 异常的帧会整帧丢弃。
- 像素顺序 YV12（Y | V | U），BT.601 **full range** 转 RGB（与 Android `Yuv.kt` 一致）。
- 支持从原始配置描述符解析 VS_FORMAT/VS_FRAME 档位，也兼容厂商缺失
  4 字节的短帧描述符；描述符解析失败时回退到 YV12 640×480 / frameIndex=4。

## 4. 代码结构

| 文件 | 说明 |
|---|---|
| `glxss_client.py` | 启动入口 |
| `glxss_pc/usb.py` | USB 设备打开、接口 claim/detach、控制传输、LCD/HID 命令、统一 I/O 闸门 |
| `glxss_pc/display.py` | 帧打包、彩条/纯色/黑屏/图片映射、180° 翻转、后台发送线程 |
| `glxss_pc/uvc.py` | 描述符解析、probe/commit、组帧器、YUV 解码、摄像头读线程 |
| `glxss_pc/gui.py` | tkinter 图形界面 |
| `tests/test_offline.py` | 无硬件离线测试 |

## 5. 离线测试

```bash
python3 -m unittest discover -s client/tests -v
```

测试覆盖：帧头字段、测试图生成、图片 fit/cover/stretch/翻转、YUV 转换与标量参考对拍、
16 KiB 分块组帧与坏帧丢弃、UVC 描述符解析（标准/短描述符）等。

> 说明：开发环境未连接真实眼镜，**硬件相关路径（USB 控制/收流）未在真机验证**；
> 协议细节全部来自仓库文档和 Android 实现的已验证结论。若真机行为有差异，
> 日志窗口会输出每一步控制请求 / 错误信息，可对照 `docs/ch-uvc.md` 排查。
