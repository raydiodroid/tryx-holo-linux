# tryx-holo-linux（`holo-ctl`）

[English](README.md) | **简体中文**

适用于 **TRYX HOLO 360** 全息水冷头（`USB 391a:1051`）的零依赖 Linux 命令行工具，支持自定义视频/动图/图片上传、秒切已上传素材与原厂预设，以及屏幕背光亮度调节。

![tryx-holo-linux 功能展示](docs/assets/demo-showcase.png)

- **零第三方 Python 依赖**：仅使用 Python 标准库通过 `ctypes` 直接调用系统 `libusb-1.0.so.0`（仅在自动转码 `.mp4`/`.gif`/图片时需要系统 `ffmpeg`）。
- **彻底修复 HOLO 360 自定义视频卡死第 0 帧的问题**：编码并上传**纯裸 Annex-B H.264 码流**（`640×480 @ 60 fps`，41 字节 `AUD+SPS+PPS` 与原厂预设逐字节一致，**不加 69 字节 `MXHD` 封装头**），避免 CV181x 硬件解码器停在首帧不动。
- **兼容静默 `UserConfiguration (200)` 应答并无损保留 `LightConfig`**：采用无损原始 Protobuf TLV 读改写，切换素材或调亮度时不会破坏水冷头装饰灯（`LightConfig`）及开机/待机配置。
- **自动衔接 `tryx-panorama.service`**：如果本机运行了 [`DXVSI/Tryx-Linux-GUI`](https://github.com/DXVSI/Tryx-Linux-GUI) 的后台保活服务（`tryx-panorama.service`），`holo-ctl` 会在操作 USB 前自动暂停该服务、执行完毕后自动恢复，避免端口占用冲突。

实机抓包协议细节与 45° 佩珀尔幻象分光镜素材制作建议见 [`docs/PROTOCOL.md`](docs/PROTOCOL.md)。

## 环境要求

- Linux + `libusb-1.0`（Debian/Ubuntu 包名为 `libusb-1.0-0`）
- Python 3.10+
- `ffmpeg`（可选 —— 仅在直接上传 `.mp4`、`.gif`、`.png`、`.jpg` 等文件自动转码时需要；上传已编码好的裸 Annex-B `.h264` 文件无需 `ffmpeg`）

## 安装

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

### 配置 udev 规则（免 root 权限）

```bash
sudo cp udev/71-tryx-holo.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules
sudo udevadm trigger --subsystem-match=usb
```

请确保当前用户位于 `plugdev` 用户组（或在本地桌面会话中通过 `uaccess` 自动获得权限）。

## 快速上手（`holo-ctl`）

```bash
# 1. 查看当前播放素材、屏幕亮度、已上传数量与原厂预设数
holo-ctl status

# 2. 列出所有自定义素材（[u1]..[uN]）与 21 个原厂预设（[p01]..[p21]）
holo-ctl list

# 3. 上传任意视频、GIF、静态图片或裸 Annex-B .h264 并立即切换播放
holo-ctl upload ./my_loop.mp4 --name my_loop
holo-ctl upload ./clip.gif --name my_gif --mode fill      # fill=铺满裁剪 4:3，fit=纯黑留边居中（默认）
holo-ctl upload ./avatar.png --name my_still             # 自动生成 1 秒 60fps 裸 H.264 循环流

# 4. 秒切已上传素材或原厂预设（支持模糊短名或编号）
holo-ctl use my_loop
holo-ctl use u1
holo-ctl use p06           # B00 / CHI
holo-ctl use sally         # default_01

# 5. 在自定义素材间循环切换（方便绑定桌面快捷键）
holo-ctl next
holo-ctl prev

# 6. 调节屏幕背光亮度（0..100、on 或 off）
holo-ctl brightness 100
holo-ctl brightness off

# 7. 删除指定自定义素材（内置保护：禁止删除原厂预设或正在播放的素材）
holo-ctl delete my_loop
```

如果未安装 `tryx-panorama.service` 或希望自行管理后台服务，可附加 `--no-service` 参数。

## 运行单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

## 开源协议

MIT License — 详见 [`LICENSE`](LICENSE)。
