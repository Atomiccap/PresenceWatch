# PresenceWatch

离开自动熄屏、回来秒亮 —— 给「笔记本合盖接显示器 + 双屏 + USB-C 一线供电」场景的 Windows 小工具。

Windows 原生做不到这个组合：人走了两块屏一起灭，但显示器继续给笔记本供电，USB 键鼠和视频信号链路全部保持；人回来碰一下键鼠立刻亮。

## 工作原理

- **键鼠优先**：6 秒内有键盘或鼠标输入，直接判定「人在」，摄像头根本不打开。低头敲字不会误熄。
- **双速扫描**：人在时（CALM）每 2 分钟扫一次人脸，摄像头占用接近零；停手 30 秒宽限后进入 ALERT，每 15 秒扫一次，连续 3 次无人脸才熄屏。起身到熄屏约 60-70 秒，短暂停手不误熄。
- **全局关屏**：广播 `SC_MONITORPOWER` 关掉**所有**显示器。面板断电，但 USB-C PD 供电、USB Hub、视频信号链路不受影响。
- **键鼠唤醒**：熄屏期间摄像头**不打开**（避免 Intel 显卡驱动在黑屏读帧时崩溃），任何键鼠活动立即亮屏，0.3 秒轮询。
- **插电 / 电池分流**（v9）：
  - 插电熄屏时持有 `SystemRequired`，阻止 Windows 新型待机（S0ix）冻结后台进程，保证 WorkBuddy 等常驻应用的连接不中断（手机端不掉线）。屏幕仍是黑的——SystemRequired 只锁系统、不锁屏幕。
  - 用电池时不持有，让 Windows 正常进 S0ix 待机省电。中途插拔电源会即时切换策略。
  - `ExecutionRequired` 全程持有，只保活本进程不被冻，不影响屏幕和其他程序。
- **纯本地**：不联网、不上传、不存图片。日志只记录状态和时间。

## 依赖

- Windows 10 / 11
- Python 3.9+（安装时勾选 Add Python to PATH）
- `opencv-python-headless<5`

```powershell
python -m pip install "opencv-python-headless<5"
```

不要装 OpenCV 5.x：`CascadeClassifier` 在该版本中不可用，脚本会直接报错退出。

## 安装

1. 把所有文件放到一个**可写**目录，例如 `%USERPROFILE%\PresenceWatch`。不要放 `C:\Program Files`，日志会写不进去。
2. 先找到**能看见你人脸**的摄像头索引：

   ```powershell
   python probe_cameras.py
   python probe_faces.py
   ```

   把 `PresenceWatch.py` 顶部的 `CAMERA_INDEX` 改成那个数字。优先选显示器上的 RGB 摄像头；笔记本内置 IR 摄像头画面接近全黑，通常不适合这里的人脸检测。
3. 安装登录自启（无需管理员权限、无 UAC、无窗口）：

   ```powershell
   powershell -ExecutionPolicy Bypass -File "Install-PresenceWatch.ps1"
   ```

安装脚本会自动定位 `pythonw.exe`、检查 OpenCV 是否可用，并注册一个当前用户交互会话下的计划任务。任务配置了 12 次崩溃自动重启。

## 日常管理

```powershell
powershell -ExecutionPolicy Bypass -File "Install-PresenceWatch.ps1" -Status      # 状态 + 最近日志
powershell -ExecutionPolicy Bypass -File "Install-PresenceWatch.ps1" -Stop        # 暂停
powershell -ExecutionPolicy Bypass -File "Install-PresenceWatch.ps1" -Start       # 恢复
powershell -ExecutionPolicy Bypass -File "Install-PresenceWatch.ps1" -Uninstall   # 卸载
```

## 可调参数

在 `PresenceWatch.py` 顶部：

| 参数 | 默认 | 说明 |
|---|---|---|
| `CAMERA_INDEX` | `0` | OpenCV 摄像头编号，必须自己探测确认 |
| `SCAN_CALM` | `120.0` | 人在时两次扫描间隔（秒） |
| `GRACE_IDLE` | `30.0` | 停手后到首次确认扫描的宽限（秒） |
| `SCAN_ALERT` | `15.0` | ALERT 态确认扫描间隔（秒） |
| `SCAN_DURATION` | `2.0` | 每次摄像头开启时长（秒） |
| `ABSENT_SCANS` | `3` | 连续几次无人脸才熄屏 |
| `INPUT_ACTIVE_WINDOW` | `6.0` | 键鼠活动后多少秒内完全不扫描 |

起身到熄屏 ≈ `GRACE_IDLE + SCAN_ALERT × (ABSENT_SCANS-1) + 扫描耗时`，默认约 60-70 秒。

## 必看的前提和坑

- **显示器 OSD 的节能/智能亮度功能必须关掉**。否则它和脚本抢屏幕控制权，会出现「只暗不黑」或两台屏不同步。
- **Windows 电源设置**：插电时睡眠时间设长；用电池时睡眠时间要**大于**关屏时间，否则睡眠会抢在关屏前面。
- **关屏是全局的**：`SC_MONITORPOWER` 对所有显示器生效。本工具不适合「只想灭其中一块屏」的场景。
- **熄屏后只能靠键鼠唤醒**：不做人脸唤醒——Intel 显卡驱动在黑屏读帧时会硬崩溃（`igd9trinity64.dll`, 0xC0000409）。坐下不动但屏幕已黑时，动一下鼠标即可。
- **Haar 检测怕弱光和遮挡**：背对、侧躺、戴帽子、暗环境可能识别不到。键鼠兜底能覆盖大部分情况。
- **锁屏要另配**：本工具只管亮灭，不管锁定。需要离开自动锁屏，用 Windows 动态锁或屏保超时。
- **首次运行会先亮屏**：脚本启动时会广播一次 `MONITOR_ON`，用于从异常退出中恢复。启动后 120 秒内不扫描，避免开机误判。

## 隐私

全部在本机完成。没有网络请求、没有截图落盘、没有身份识别。`presencewatch.log` 只写时间戳和状态（`SCAN` / `MODE` / `OFF` / `ON` / `POWER`），不含图像或键鼠内容。

## 许可证

MIT，见 `LICENSE`。
