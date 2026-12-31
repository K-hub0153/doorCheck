# 智能设备产测工具

统一入口，提供主控设备、智能门控、智能室内/室外音箱产测、音箱序列号比对、扫码打印、POS 整机产测和摄像头产测工具。

| 工具 | 主要功能 |
| --- | --- |
| 主控 | 设备发现、SSH、多设备检测、芯片差异化测试、MAC 写入、标签打印、记录导出与上传 |
| 门控 | 设备发现、MAC 写入、遥控器配对、应急开关、无线检测、OTA、标签打印 |
| 音箱 | 多窗口测试、MAC 写入、音麦与无线检测、红外／微波检测、固件升级、室外 RTSP 视频 |
| 音箱序列号比对 | 自动发现室内/室外音箱，核对设备 SN、机身 SN 与彩盒贴纸 SN |
| 扫码打印 | 扫码解析与标签打印 |
| 主控老化 | 独立设备老化、批量调度、MySQL 集中存储与报告查看 |
| 摄像头 | 从首页直接启动独立的 Qt 6 CameraTester，保留原有的设备登录、预览、检测和标签打印流程 |

## 摄像头产测

直接运行 `build.py` 会编译 [CameraTester 的 dev_20261211 分支](https://gitlab.vdian.net/laicunli/cameraTester/tree/dev_20261211) 并打包主工具。Windows 默认使用本地 Git 仓库，macOS 和 Linux 默认从 GitLab 获取代码。

可在 `build.py` 顶部修改默认配置。

| 设置 | 用途 |
| --- | --- |
| `CAMERA_ENABLED` | 默认 `True`，改为 `False` 即可跳过默认摄像头编译 |
| `CAMERA_BRANCH` | 要编译的分支，默认 `dev_20261211` |
| `CAMERA_REPO` | Windows 默认指向 `CAMERA_LOCAL_DIR`，macOS 和 Linux 默认使用 GitLab SSH |
| `CAMERA_LOCAL_DIR` | Windows 默认使用 `C:\Users\weidian\cameraTester`。其他平台在 `~/IdeaProjects/cameraTester` 复用已有 Git 对象和 macOS 编译依赖 |
| `CAMERA_WINDOWS_AUTO_SETUP` | 默认 `True`，未找到可用的 Windows 工具时，在项目内下载缺少的工具。离线构建可改为 `False` |
| `CAMERA_WINDOWS_PACKAGE` | 默认 `None`，执行构建。填入现有 `dist-win.zip` 或 `dist-win` 目录的绝对路径后跳过源码编译 |

```bash
# 激活项目 Python 环境后，直接打包
python build.py

# 临时指定分支
python build.py --camera-branch dev_20261211

# 使用本机仓库该分支已提交的代码，适合离线打包
python build.py --camera-branch dev_20261211 --camera-repo ~/IdeaProjects/cameraTester

# 只编译摄像头，然后从源码首页点「摄像头产测工具」
python build.py --camera-only --camera-repo ~/IdeaProjects/cameraTester
python main.py
```

命令行指定 `--camera-branch`、`--camera-repo` 或 `--camera-only` 都会启用摄像头编译，并优先使用命令行指定的值。以本机仓库为来源时不会拉取远端更新、切换当前分支或带入未提交的改动。构建日志及摄像头资源目录的 `version.json` 记录分支和实际提交号。指定分支不存在或编译失败时，构建会停止。

Windows 默认从本地分支检出临时副本，通过原生 CMake 和 64 位 MinGW 编译，使用仓库自带的 Qt 6.5.3、FFmpeg 和 qrencode。编译后直接从同一套 Qt SDK 复制运行库和插件，生成 `qt.conf`，让 CameraTester 从自身目录加载 `platforms/qwindows.dll` 等插件。脚本检查主程序、Qt 插件、DLL、配置和字体后，再复制到主程序旁的 `dist/camera/`。可在 PowerShell 中检查本地分支对应的提交。

```powershell
git -C "C:\Users\weidian\cameraTester" log -1 --oneline refs/heads/dev_20261211
```

Windows 构建不调用 `rebuild-win.sh`，该脚本依赖 macOS 的 `sysctl`、Homebrew 和 Mac 版 Qt 工具。脚本会从本机 CMake 构建记录、Qt Tools、Python Scripts、常用安装目录和 PATH 查找工具。找不到时，自动在 `.build-envs/camera-win/` 建立隔离环境，通过 pip 安装 CMake 或使用 aqtinstall 获取 Qt 的 MinGW 11.2 x64。首次补齐工具需要访问 Python 包源和 Qt 下载站。后续复用此目录，不改系统 PATH。

若已有独立编译的安装包，可设置 `CAMERA_WINDOWS_PACKAGE = r"C:\Users\weidian\cameraTester\dist-win.zip"`，跳过工具检查和源码编译。原始包未附带 `version.json` 时需自行确认对应的分支。

构建需要 CMake 3.20+、C++17 编译器以及带有对应 SDK 和资源的摄像头分支。

- **macOS** 使用 Xcode 命令行工具、摄像头仓库自带的 Qt 6，以及匹配目标架构的 FFmpeg 6 和 libqrencode。可以通过 `CMAKE_PREFIX_PATH` 指定这两个库的安装前缀。使用本机仓库时也会查找其中的 `build-ui/deps/local`。集成版默认构建当前架构，显式传入 `--macos-arch both` 时需同时准备两种架构的依赖。DMG 中的主应用已内置摄像头程序。
- **Windows x64** 支持 MinGW Makefiles 和 Ninja。分发时保留主程序旁完整的 `camera/`、`config/` 和 `certs/`。
- **Linux** 由系统提供 Qt 6、SQLite 插件、FFmpeg 和 libqrencode，编译机还需对应开发包。保留主程序旁的 `camera/` 目录。

macOS 构建只在临时检出的 C++ 文件中调整配置、字体和截图等路径。安装版运行目录为 `~/Library/Application Support/Weidian/DeviceFactoryTool/camera/`，源码调试使用 `dist/<架构>/camera/runtime/`。首次启动复制默认 JSON 配置，后续保留工位配置。Windows 和 Linux 使用摄像头程序所在目录，需有写权限。

## POS 整机产测

从统一入口选择「POS 整机产测工具」。功能测试时接好网线，保留连接电脑的 USB 调试线，准备 U 盘和 3.5 mm 有线耳机。

功能测试和保压后屏幕测试都可单独安装老化工具。允许 USB 调试后，在「POS 设备」中选中目标设备，点击「安装老化 APK」。工具只安装到所选 POS，已安装时直接覆盖并保留应用数据。安装结果显示在检测表下方，不会自动启动老化。

功能测试前，在「微店24收银台预期版本」中填写本批次要求的版本号，例如 `3.9.25`。工位会记住上次使用的版本，换批次时请核对。一键测试、批量测试和单项版本校验均需填写，保压后屏幕测试不需要。

- **软件版本校验**　工具读取 POS 上微店24收银台（`com.weidian.retail`）当前生效的 `versionName`，与预期版本逐字比对。界面显示预期和实测值。读取失败或版本不符时不能打印标签。修改预期版本后可单独重测这一项。
- **USB 接口**　将两只 U 盘直接插入另外两个口，也可以在 60 秒内将一只盘依次插入两个口。工具按端口识别容量大于零的存储设备，兼容 USB 2.0，不读写盘内文件。
- **喇叭与音量**　耳机可全程插着。喇叭测试时请勿佩戴耳机，确认喇叭先以 10 档、再以 15 档清晰播放。
- **录音与 3.5 mm 耳机回放**　喇叭测试结束后戴好耳机，对 POS 说话 4 秒。工具以 5 档音量回放录音，结束后恢复原音量。确认耳机中能清晰听到刚才说的话，仅喇叭有声时选择「检查不通过」。

### POS 批量测试

ADB 可以同时连接多台 POS。`adb devices -l` 会列出所有设备，执行命令时使用
`adb -s <serial>` 将命令路由到指定设备。本工具的「批量测试」会把当前已授权且在线的设备分别放入独立任务，每台设备拥有独立的 `Device`、测试报告、取消事件、指令 ID 和人工确认队列。某台设备掉线或测试失败不会中断其他设备，结果仍按 SN 保存到同一个产测数据库。

批量窗口按设备显示 SN、检测项和操作提示，扫码与「通过／不通过」确认必须在对应设备卡片内操作。每个检测项都可以单独重试。当前实现默认将发现到的全部在线设备作为一个批次，开始前会显示设备清单并要求确认。功能测试通过的设备会显示「打印标签」按钮，操作员手动点击后才打印，失败设备不会显示打印按钮。MES 上报仍建议按设备复核，避免人工确认混淆。

开启凯木金 MES 后，功能工序在标签打印成功后自动为同一台 POS 上报 MES，保压后屏幕工序在测试 PASS 后自动上报。每台设备独立处理打印、产测数据上传和 MES 上报，单台失败不会阻塞其他设备。

实际并发数量受 USB Hub、供电、线材和 POS ADB 响应能力影响。建议先从 2 至 4 台开始压测，使用带独立供电的 USB Hub，并为每台 POS 保留唯一 ADB 序列号。不要依赖下拉框顺序或 USB 端口号识别设备。

两个工序都能打开「凯木金 MES 配置」。填写当前环境的服务地址、用户名、密码、工单号和站点号，按需勾选「上传凯木金 MES」并保存。首次默认关闭，切换工序、刷新设备和重启后沿用上次设置。密码保存在工位本地的 `config/pos_check/config.yaml`，请限制文件访问权限。

开启上传后，功能工序在正式标签发送成功后上报，保压后屏幕工序在屏幕检查、机身 SN 核对和退出恢复等项目全部通过后自动上报，无需打印。可在「历史记录」查看过站状态。功能测试的常规产测数据仍在打印后独立上传。

## 主控老化的采样和复测

在「配置主控老化计划」中设置采集间隔、异常采样重试次数、4G 检测间隔和电池反向电流容差。保存后的计划用于新任务，历史快照和已启动的设备进程保持原样。设备卡片按仍在运行的项目中最低进度显示，已结束项目保留各自的结论。

老化任务完成且最终结果为 **PASS** 时，工具会自动向该主控发送关机指令。FAIL、INCOMPLETE、BLOCKED 和人工中止等其他结果不会触发关机。

| 检查项 | 默认处理 |
| --- | --- |
| CPU 忙碌率、DDR 驻留与锁页证据 | 首次异常后随常规采样每 30 秒复测，最多再测 3 次。恢复即清零，报告时间线保留异常和恢复记录。压测到时仍缺少恢复证据时判未完成。 |
| 电池反向电流 | 首次超差后每 30 秒复测，默认再测 5 次。连续 6 次超差判未完成。复测恢复后清零，仅记录异常和恢复情况。可在电池判定中独立设置复测次数。 |
| 4G | 启动、每 300 秒及到时独立检测。异常后每 30 秒复测，末次异常也要复核。连续 4 次信号不达标或无服务判失败，混有采集缺失则判未完成。 |
| eMMC、SSD | fio 正常退出后若结果文件暂不可读或 JSON 不完整，每秒重读同一文件，最多重试 3 次。禁止重复写盘。真实 I/O 或校验错误立即处理。 |
| 电池保护 | 必读寄存器连续读取失败上限独立配置，默认 3 次。超过已配置的温度、电流、电压或放电 SOC 保护线立即保护。 |

电池读取 [SBS 1.1 §5.1.11](https://sbs-forum.org/specs/sbdat110.pdf) 定义的瞬时净电流。自动容差参考其测量精度，取设计容量（mAh）数值的 1% 作为 mA 容差。无法获得有效 mAh 容量时用 50 mA。此值是工具的方向判断策略，具体产品可依据电量计和电池规格手动设置。停止节点使用独立的绝对电流、连续样本数和 SOC 条件。方向超差或数据缺失期间不累计有效时长和能量。

在「历史记录 / 报告」中选择一台设备，点击「查看报告」或双击该行查看单机详情。「批次报告」列出同批设备和结论，超过 4 台时可点击组号查看每组最多 4 台的对比曲线。本地 ZIP 仍包含全部曲线。浏览在线报告时请保持工具运行，重启或切换账号后请从历史记录重新打开。

运行离线回归测试可执行 `python -m unittest discover -s tests -v`。

## 项目结构

```text
doorCheck/
├── main.py                         # 产测模式的统一入口
├── build.py                        # 统一打包脚本
├── tools/build_camera.py           # CameraTester 分支检出、编译和依赖部署
├── requirements.txt                # Python 依赖
├── config/
│   ├── config.yaml                 # 门控、音箱配置及应用版本
│   ├── label_pos.yaml              # POS 机身标签模板
│   ├── pos_ccc.png                 # POS 标签上的 CCC 标志
│   ├── printer/config.yaml         # 扫码打印工具配置
│   ├── pos_check/config.yaml       # POS 工序、网络、接口和标签模板路径
│   └── master_control/
│       ├── config.yaml             # 主控独立配置
│       ├── blescan.sh              # 主控蓝牙检测脚本
│       └── slescan.sh              # 主控星闪检测脚本
├── assets/fonts/方正兰亭圆简体.TTF          # 各工具共用标签字体
├── certs/                          # SSL 证书
├── src/
│   ├── ui/                         # 模式选择、门控及音箱界面，含 icon/
│   ├── core/                       # 门控及音箱测试引擎、协议
│   ├── network/                    # mDNS、MQTT、HTTP、TFTP 等通信
│   ├── hardware/                   # 门控及音箱标签打印
│   ├── data/                       # 门控及音箱数据存储代码
│   ├── utils/                      # 配置、日志、路径、串口等工具
│   ├── qrcode_print/               # 扫码打印独立模块（界面、模板、打印、配置及测试）
│   ├── pos_check/                  # POS 整机产测
│   │   ├── core/                   # 设备、检测流程、打印和过站条件、数据库
│   │   ├── gui/                    # 主窗口、配置对话框和后台任务
│   │   └── utils/                  # 配置、离线资源、标签打印、产测上传和 MES
│   └── master_control/             # 主控独立模块
│       ├── bootstrap.py            # 崩溃捕获
│       ├── gui/                    # 主控界面
│       ├── core/                   # 发现、SSH、芯片配置、检测及数据库
│       └── utils/                  # 主控配置、打印、导出及上传
├── tools/
│   ├── master_control/             # 主控冒烟测试、打印及发现调试
│   ├── simulator/                  # 门控模拟器
│   ├── sle/                        # 星闪调试脚本
│   └── …                           # 门控控制、压力测试及打印调试
├── mac_pool.csv                    # 门控、音箱 MAC 池
├── test_records.db                 # 门控数据库（运行时生成）
├── data/                           # 音箱数据库（运行时生成）
├── logs/                           # 统一日志及主控运行数据
│   ├── smart_YYYYMMDD.log          # 门控、音箱日志
│   ├── mcCheck_YYYYMMDD.log        # 主控日志
│   ├── crash.log                   # 主控崩溃日志
│   ├── mc_checker.db               # 主控数据库
│   ├── mac_pool.csv                # 可选的主控专用 MAC 池
│   └── reports/                    # 主控打印输出（按需生成）
└── dist/                           # 打包产物（构建时生成）
```
