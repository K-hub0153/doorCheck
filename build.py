#!/usr/bin/env python3
"""
智能设备产测工具打包脚本
支持 Windows、macOS、Linux 跨平台打包
"""

import argparse
import sys
import os
import platform
import subprocess
import shutil
import hashlib
import json
import plistlib
from pathlib import Path
from typing import Optional, List, Tuple

from tools.build_camera import CameraCheckoutError, CameraToolError, build_camera

# 摄像头打包配置。直接运行本脚本即生效，命令行参数可临时覆盖。
CAMERA_ENABLED = True  # 改为 False 可关闭默认编译
CAMERA_BRANCH = 'dev_20261211'
# Windows 用本机 CMake 和 64 位 MinGW，找不到时在项目 .build-envs 内准备工具。
CAMERA_WINDOWS_AUTO_SETUP = True  # 离线构建可关闭自动下载
CAMERA_WINDOWS_PACKAGE = None  # 仅需复用成品时填写 dist-win.zip 或 dist-win 目录
# Windows 直接编译本地分支，其他平台从 GitLab 拉取并复用本地依赖。
CAMERA_LOCAL_DIR = (
    Path(r'C:\Users\weidian\cameraTester') if platform.system() == 'Windows'
    else Path.home() / 'IdeaProjects' / 'cameraTester'
)
CAMERA_REPO = (
    str(CAMERA_LOCAL_DIR) if platform.system() == 'Windows'
    else 'ssh://git@gitlab.vdian.net:60022/laicunli/cameraTester.git'
)


class BuildScript:
    def __init__(self, macos_arch: Optional[str] = None,
                 camera_branch=CAMERA_BRANCH if CAMERA_ENABLED else None, camera_repo=CAMERA_REPO):
        self.camera_branch = camera_branch
        self.camera_repo = camera_repo
        self.system = platform.system()
        self.macos_arch = macos_arch or platform.machine()
        self.project_root = Path(__file__).parent.absolute()
        self.dist_dir = self.project_root / "dist"
        self.build_dir = self.project_root / "build"
        if self.system == 'Darwin':
            # 两个架构保留独立的 app、中间文件和 PyInstaller spec。
            self.dist_dir /= self.macos_arch
            self.build_dir /= self.macos_arch
        self.app_name = "智能设备产测工具"
        self.version = self._load_version()

        # 定义需要检查的依赖
        self.required_modules = [
            "PyQt5",
            "paho.mqtt.client",
            "zeroconf",
            "requests",
            "yaml",
            "amqtt",
            "flask",
            "PIL",
            "qrcode",
            "paramiko",
            "pymysql",
            "psutil",
            "openpyxl",
        ]

        # 需要复制到 dist 目录的外部资源（不再打包进 exe）
        self.external_dirs = [
            ("config", "config"),
            ("certs", "certs"),
        ]

        # 定义需要显式导入的隐藏模块
        self.hidden_imports = [
            "zeroconf",
            "paho.mqtt.client",
            "PyQt5",
            "PyQt5.QtCore",
            "PyQt5.QtGui",
            "PyQt5.QtWidgets",
            "requests",
            "yaml",
            "amqtt",
            "amqtt.broker",
            "flask",
            "PIL",
            "qrcode",
            "paramiko",
            "pymysql",
            "psutil",
            "openpyxl",
        ]

        if self.system == "Windows":
            self.required_modules.append("win32print")
            self.hidden_imports.extend(["win32print", "win32ui", "win32con"])

        # 定义需要收集所有依赖的包
        self.collect_all = [
            "zeroconf",
            "paho.mqtt",
            "amqtt",
        ]

    def _load_version(self) -> str:
        """从 config.yaml 读取版本号"""
        config_file = self.project_root / "config" / "config.yaml"
        try:
            import yaml
            with open(config_file, 'r', encoding='utf-8') as f:
                config = yaml.safe_load(f)
                version = config.get('app', {}).get('version', '1.0')
                return str(version)
        except Exception as e:
            print(f"警告: 无法读取版本号，使用默认版本 1.0: {e}")
            return "1.0"

    def print_header(self, message: str):
        """打印标题"""
        print("\n" + "=" * 50)
        print(message)
        print("=" * 50 + "\n")

    def print_step(self, step: int, total: int, message: str):
        """打印步骤"""
        print(f"[{step}/{total}] {message}")

    def print_success(self, message: str):
        """打印成功消息"""
        print(f"OK {message}")

    def print_error(self, message: str):
        """打印错误消息"""
        print(f"FAIL {message}", file=sys.stderr)

    def print_warning(self, message: str):
        """打印警告消息"""
        print(f"WARN {message}")

    def check_python_version(self) -> bool:
        """检查Python版本"""
        version = sys.version_info
        if version.major < 3 or (version.major == 3 and version.minor < 8):
            self.print_error(f"Python版本过低: {version.major}.{version.minor}")
            self.print_error("需要 Python 3.8 或更高版本")
            return False

        self.print_success(f"Python版本: {version.major}.{version.minor}.{version.micro}")
        return True

    def check_module(self, module_name: str) -> bool:
        """检查模块是否安装"""
        try:
            __import__(module_name)
            return True
        except ImportError:
            return False

    def check_dependencies(self) -> bool:
        """检查所有依赖"""
        self.print_step(1, 4, "检查依赖...")

        missing_modules = []
        for module in self.required_modules:
            if not self.check_module(module):
                missing_modules.append(module)
                self.print_error(f"缺少模块: {module}")
            else:
                self.print_success(f"模块已安装: {module}")

        if missing_modules:
            print("\n" + "=" * 50)
            self.print_error("缺少必要的Python依赖包")
            print("\n请运行以下命令安装:")
            if self.system == "Windows":
                print("  pip install -r requirements.txt")
            else:
                print("  pip3 install -r requirements.txt")
            print("=" * 50)
            return False

        # 检查 pyinstaller
        if not self.check_module("PyInstaller"):
            self.print_error("缺少 pyinstaller")
            print("\n请运行: pip install pyinstaller")
            return False

        self.print_success("所有依赖检查完成")
        return True

    def check_required_files(self) -> bool:
        """检查必要文件是否存在"""
        print("\n检查必要文件...")

        all_exist = True

        # 检查主程序
        main_py = self.project_root / "main.py"
        if not main_py.exists():
            self.print_error(f"主程序不存在: {main_py}")
            all_exist = False
        else:
            self.print_success("主程序: main.py")

        # 检查配置文件
        config_file = self.project_root / "config" / "config.yaml"
        if not config_file.exists():
            self.print_warning(f"配置文件不存在: {config_file}")
            self.print_warning("打包后程序可能无法正常运行")
        else:
            self.print_success("配置文件: config/config.yaml")

        qrcode_config = self.project_root / "config" / "printer" / "config.yaml"
        if not qrcode_config.is_file():
            self.print_error(f"扫码打印配置文件不存在: {qrcode_config}")
            all_exist = False
        qrcode_background = self.project_root / "config" / "printer" / "10.1POS sn码.png"
        if not qrcode_background.is_file():
            self.print_error(f"扫码打印底图不存在: {qrcode_background}")
            all_exist = False

        for name in ("标签打印底图.png", "label_master_hisi.yaml", "label_master_wdse.yaml",
                     "label_speaker_indoor.yaml", "label_speaker_outdoor.yaml", "label_door.yaml",
                     "label_pos.yaml", "pos_ccc.png"):
            resource = self.project_root / "config" / name
            if not resource.is_file():
                self.print_error(f"产测标签资源不存在: {resource}")
                all_exist = False

        pos_config = self.project_root / "config" / "pos_check" / "config.yaml"
        if not pos_config.is_file():
            self.print_error(f"POS 配置文件不存在: {pos_config}")
            all_exist = False

        # 主控配置和远端检测脚本随统一 config 目录发布
        for name in ("config.yaml", "blescan.sh", "slescan.sh"):
            resource = self.project_root / "config" / "master_control" / name
            if not resource.is_file():
                self.print_error(f"主控资源不存在: {resource}")
                all_exist = False
        # 标签统一使用方正兰亭圆简体；缺少字体应阻止构建，
        # 避免打包后主控标签静默回退到默认字体。
        for font_name in ("方正兰亭圆简体.TTF",):
            font_path = self.project_root / "assets" / "fonts" / font_name
            if not font_path.is_file():
                self.print_error(f"标签字体不存在: {font_path}")
                all_exist = False
            else:
                self.print_success(f"标签字体: assets/fonts/{font_name}")

        # 检查证书文件
        certs_dir = self.project_root / "certs"
        if not certs_dir.exists():
            self.print_warning(f"证书目录不存在: {certs_dir}")
            self.print_warning("如需SSL功能，请先生成证书")
        else:
            cert_files = ["ca.crt", "mqtt_server.crt", "mqtt_server.key"]
            for cert_file in cert_files:
                cert_path = certs_dir / cert_file
                if cert_path.exists():
                    self.print_success(f"证书: certs/{cert_file}")
                else:
                    self.print_warning(f"证书缺失: certs/{cert_file}")

        return all_exist

    @staticmethod
    def macos_binary_arches(path: Path):
        """只检查 Mach-O，忽略随应用分发的设备端 ELF、脚本和普通资源。"""
        with path.open('rb') as stream:
            magic = stream.read(4)
        if magic not in (b'\xfe\xed\xfa\xce', b'\xce\xfa\xed\xfe',
                         b'\xfe\xed\xfa\xcf', b'\xcf\xfa\xed\xfe',
                         b'\xca\xfe\xba\xbe', b'\xbe\xba\xfe\xca',
                         b'\xca\xfe\xba\xbf', b'\xbf\xba\xfe\xca'):
            return None
        result = subprocess.run(['/usr/bin/lipo', '-archs', str(path)],
                                check=True, capture_output=True, text=True)
        return set(result.stdout.split())

    def check_macos_architecture(self) -> bool:
        if self.system != 'Darwin':
            return True
        required = {'arm64', 'x86_64'} if self.macos_arch == 'universal2' else {self.macos_arch}
        # 先检查解释器和 Qt，避免耗时打包后才发现当前环境不支持目标架构。
        import PyQt5.QtCore
        for path in (Path(sys.executable), Path(PyQt5.QtCore.__file__)):
            actual = self.macos_binary_arches(path)
            if actual is None or not required.issubset(actual):
                self.print_error(f'{path} 的架构为 {actual}，目标需要 {required}')
                self.print_error('必须使用包含目标架构的 Python 和二进制依赖，不能仅修改安装包名称。')
                return False
        self.print_success(f'macOS 目标架构: {self.macos_arch}')
        return True

    def validate_macos_bundle(self, app: Path) -> bool:
        """检查整个包，避免只有启动器是双架构，Qt/扩展/ffmpeg 却无法运行。"""
        required = {'arm64', 'x86_64'} if self.macos_arch == 'universal2' else {self.macos_arch}
        checked = set()
        invalid = []
        for path in app.rglob('*'):
            if not path.is_file() or path.resolve() in checked:
                continue
            checked.add(path.resolve())
            actual = self.macos_binary_arches(path)
            if actual is not None and not required.issubset(actual):
                invalid.append(f'{path.relative_to(app)}: {", ".join(sorted(actual))}')
        if invalid:
            self.print_error(f'以下二进制不支持目标架构 {self.macos_arch}:')
            for message in invalid:
                self.print_error(message)
            return False
        self.print_success('macOS 包内二进制架构校验通过')
        return True

    def build_pyinstaller_command(self) -> List[str]:
        """构建 pyinstaller 命令"""
        # 带版本号的文件名
        app_name_with_version = f"{self.app_name}_{self.version}"

        cmd = [
            sys.executable, "-m", "PyInstaller",
            "--noconfirm",
            "--onedir" if self.system == "Darwin" else "--onefile",
            "--windowed",
            "--name", app_name_with_version,
        ]
        if self.system == "Darwin":
            cmd.extend(["--target-arch", self.macos_arch])
            cmd.extend(["--distpath", str(self.dist_dir),
                        "--workpath", str(self.build_dir / 'pyinstaller'),
                        "--specpath", str(self.build_dir)])
            cmd.extend(["--osx-bundle-identifier", "com.weidian.devicefactorytool"])
            for resource, target in self.external_dirs:
                source = self.project_root / resource
                if resource == 'config' and (source / 'pos_aging' / 'plans.yaml').is_file():
                    # 只排除 POS 老化运行时保存的个人计划，其他工具仍整目录打包。
                    for item in source.iterdir():
                        if item.name == 'pos_aging':
                            for file in item.iterdir():
                                if file.name != 'plans.yaml':
                                    cmd.extend(["--add-data", f"{file}:{target}/pos_aging"])
                        else:
                            dest = f"{target}/{item.name}" if item.is_dir() else target
                            cmd.extend(["--add-data", f"{item}:{dest}"])
                else:
                    cmd.extend(["--add-data", f"{source}:{target}"])

        # 添加图标
        icon_path = self.project_root / "src" / "ui" / "icon" / "vdian.ico"
        if icon_path.exists():
            cmd.extend(["--icon", str(icon_path)])
            # 将图标文件打包到程序内部根目录
            if self.system == "Windows":
                cmd.extend(["--add-data", f"{icon_path};."])
            else:
                cmd.extend(["--add-data", f"{icon_path}:."])

        # Validate embedded device dependencies before constructing the executable.
        from src.master_aging.adapters.offline_runtime import validate_resources
        validate_resources()

        from src.pos_check.utils.runtime import verify
        verify(self.system)
        separator = ';' if self.system == 'Windows' else ':'
        assets_path = self.project_root / "assets"
        # 只收集当前系统的 ADB，避免将其他平台的可执行文件带入签名流程。
        for item in assets_path.iterdir():
            if item.name != 'pos_check':
                target = 'assets/' + item.name if item.is_dir() else 'assets'
                cmd.extend(['--add-data', f'{item}{separator}{target}'])
        pos = assets_path / 'pos_check'
        for file in ('pos.apk', 'ethernet.dex'):
            cmd.extend(['--add-data', f'{pos / file}{separator}assets/pos_check'])
        platform_dir = {'Windows': 'windows', 'Darwin': 'macos'}.get(self.system)
        if platform_dir:
            cmd.extend(['--add-data', f'{pos / platform_dir}{separator}assets/pos_check/{platform_dir}'])

        # 不再通过 --add-data 打包 certs/config，改为复制到 dist 目录
        # 设备端 zipapp 由同份源代码构建，冻结后仍能独立上传，不依赖开发机路径。
        from src.master_aging.adapters.ssh_transport import agent_bundle
        agent_path = self.build_dir / 'master_aging_agent.pyz'
        agent_path.parent.mkdir(parents=True, exist_ok=True)
        agent_path.write_bytes(agent_bundle())
        separator = ';' if self.system == 'Windows' else ':'
        cmd.extend(['--add-data', str(agent_path) + separator + '.'])

        # 添加隐藏导入
        for module in self.hidden_imports:
            cmd.extend(["--hidden-import", module])

        # 添加收集所有依赖
        for package in self.collect_all:
            cmd.extend(["--collect-all", package])

        # 添加主程序
        cmd.append("main.py")

        return cmd

    def run_pyinstaller(self) -> bool:
        """运行 pyinstaller"""
        self.print_step(2, 4, "开始打包...")

        cmd = self.build_pyinstaller_command()

        print("\n执行命令:")
        print(" ".join(cmd))
        print()

        try:
            result = subprocess.run(
                cmd,
                cwd=self.project_root,
                check=True,
                text=True
            )
            return result.returncode == 0
        except subprocess.CalledProcessError as e:
            self.print_error(f"打包失败: {e}")
            return False
        except FileNotFoundError:
            self.print_error("找不到 pyinstaller 命令")
            self.print_error("请运行: pip install pyinstaller")
            return False

    def copy_external_resources(self) -> bool:
        """将 certs、config 等外部资源复制到 dist 目录"""
        self.print_step(3, 4, "复制外部资源到 dist 目录...")
        if self.system == "Darwin":
            self.print_success('config/certs 已嵌入 .app，首次启动复制到用户 Application Support 目录')
            return True

        for src, dst in self.external_dirs:
            src_path = self.project_root / src
            dst_path = self.dist_dir / dst

            if not src_path.exists():
                self.print_warning(f"源目录不存在，跳过: {src}")
                continue

            # 删除目标目录（如果存在）再复制
            if dst_path.exists():
                shutil.rmtree(dst_path)

            shutil.copytree(src_path, dst_path)
            if src == 'config':
                (dst_path / 'pos_aging' / 'plans.yaml').unlink(missing_ok=True)

            # 使用字节读写，避免 Windows 文本模式重新引入 CRLF。
            for script_path in dst_path.rglob("*.sh"):
                if not script_path.is_file():
                    continue
                original = script_path.read_bytes()
                normalized = original.replace(b"\r\n", b"\n")
                if normalized != original:
                    script_path.write_bytes(normalized)
                    self.print_success(f"已转换脚本换行格式为 LF: {script_path.relative_to(self.dist_dir)}")
            self.print_success(f"已复制: {src}/ -> dist/{dst}/")

        return True

    def get_output_file(self) -> Optional[Path]:
        """获取输出文件路径"""
        app_name_with_version = f"{self.app_name}_{self.version}"

        if self.system == "Windows":
            return self.dist_dir / f"{app_name_with_version}.exe"
        elif self.system == "Darwin":  # macOS
            return self.project_root / 'dist' / f"{app_name_with_version}_{self.macos_arch}.dmg"
        else:  # Linux
            return self.dist_dir / app_name_with_version

    def show_results(self) -> bool:
        """显示打包结果"""
        self.print_step(4, 4, "打包完成")

        output_file = self.get_output_file()

        if not output_file or not output_file.exists():
            self.print_error("打包失败：找不到输出文件")
            return False

        file_size = output_file.stat().st_size
        size_mb = file_size / (1024 * 1024)

        self.print_header("打包成功！")

        print(f"安装包: {output_file}" if self.system == 'Darwin' else f"可执行文件: {output_file}")
        print(f"文件大小: {size_mb:.2f} MB")
        print(f"版本号: {self.version}")
        print()

        print("dist 目录内容:")
        app_name_with_version = f"{self.app_name}_{self.version}"
        print(f"  OK {output_file.name}")
        for src, dst in self.external_dirs:
            dst_path = self.dist_dir / dst
            if dst_path.exists():
                print(f"  OK {dst}/ - {self._get_dir_info(dst_path)}")
        if self.system != 'Darwin':
            print(f"  OK 日志将输出到 dist/logs/")
        print()

        if self.system == "Darwin":
            print(f'  - CPU 架构：{self.macos_arch}')
            print('  - 打开 DMG，将 .app 拖入 Applications 后启动')
            print('  - 配置和日志：~/Library/Application Support/Weidian/DeviceFactoryTool/')
            print('  - 手动添加主控需本机已安装并配置 VSM')
        elif self.system == "Linux":
            print("注意事项:")
            print("  - 需要 sudo 权限运行（用于TFTP服务器）")
            print(f"  - 运行命令: sudo {output_file}")
        elif self.system == "Windows":
            print("注意事项:")
            print("  - 需要管理员权限运行")
            print("  - 右键 -> 以管理员身份运行")

        return True

    def create_macos_installer(self) -> bool:
        """生成可拖拽安装的 DMG；VSM 使用目标电脑本地配置，不打包个人凭据。"""
        if self.system != 'Darwin':
            return True
        app = self.dist_dir / f'{self.app_name}_{self.version}.app'
        if not app.is_dir():
            self.print_error('未生成 macOS .app')
            return False
        if self.camera_branch:
            camera = self.dist_dir / 'camera' / 'CameraTester.app'
            target = app / 'Contents' / 'Helpers' / camera.name
            target.parent.mkdir(exist_ok=True)
            subprocess.run(['/usr/bin/ditto', str(camera), str(target)], check=True)
        if not self.validate_macos_bundle(app):
            return False
        plist_path = app / 'Contents' / 'Info.plist'
        with plist_path.open('rb') as stream:
            info = plistlib.load(stream)
        info.update(CFBundleShortVersionString=self.version, CFBundleVersion=self.version,
                    NSHighResolutionCapable=True)
        with plist_path.open('wb') as stream:
            plistlib.dump(info, stream)
        subprocess.run(['/usr/bin/codesign', '--force', '--deep', '--sign', '-', str(app)], check=True)
        staging = self.build_dir / 'macos-installer'
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True)
        subprocess.run(['/usr/bin/ditto', str(app), str(staging / app.name)], check=True)
        (staging / 'Applications').symlink_to('/Applications')
        (staging / '安装说明.txt').write_text(
            '将应用拖入 Applications，随后启动。\n'
            '配置、日志位于 ~/Library/Application Support/Weidian/DeviceFactoryTool/。\n'
            '手动添加主控需预先安装并配置本地 VSM（支持 zsh vsm 别名）。\n', encoding='utf-8')
        subprocess.run(['/usr/bin/hdiutil', 'create', '-ov', '-format', 'UDZO',
                        '-volname', self.app_name, '-srcfolder', str(staging),
                        str(self.get_output_file())], check=True)
        self.print_success('macOS DMG 安装包已生成')
        return True

    def _get_dir_info(self, dir_path: Path) -> str:
        """获取目录信息"""
        if not dir_path.is_dir():
            return "1 个文件"

        file_count = sum(1 for _ in dir_path.rglob("*") if _.is_file())
        return f"{file_count} 个文件"

    def clean_build_files(self):
        """清理构建文件"""
        print("\n清理构建文件...")

        dirs_to_clean = [
            self.build_dir,
            self.project_root / "__pycache__",
        ]

        app_name_with_version = f"{self.app_name}_{self.version}"
        files_to_clean = [
            (self.build_dir if self.system == 'Darwin' else self.project_root)
            / f"{app_name_with_version}.spec",
        ]

        for dir_path in dirs_to_clean:
            if dir_path.exists():
                try:
                    shutil.rmtree(dir_path)
                    self.print_success(f"已删除: {dir_path.name}/")
                except Exception as e:
                    self.print_warning(f"无法删除 {dir_path}: {e}")

        for file_path in files_to_clean:
            if file_path.exists():
                try:
                    file_path.unlink()
                    self.print_success(f"已删除: {file_path.name}")
                except Exception as e:
                    self.print_warning(f"无法删除 {file_path}: {e}")

        # macOS 按架构清理子目录后，只移除已经为空的 build 根目录。
        build_root = self.project_root / 'build'
        try:
            if build_root.is_dir() and not any(build_root.iterdir()):
                build_root.rmdir()
                self.print_success('已删除空目录: build/')
        except OSError as e:
            self.print_warning(f'无法删除空目录 {build_root}: {e}')

    def prepare_camera(self):
        self.print_header(f'编译摄像头产测工具 ({self.camera_branch})')
        target = self.dist_dir / 'camera'
        build_camera(self.camera_repo, self.camera_branch, self.system,
                     self.macos_arch, self.build_dir, target, CAMERA_LOCAL_DIR,
                     windows_auto_setup=CAMERA_WINDOWS_AUTO_SETUP,
                     windows_package=CAMERA_WINDOWS_PACKAGE)
        self.print_success(f'摄像头产测工具已生成: {target}')

    def build(self) -> bool:
        """执行完整的构建流程"""
        self.print_header(f"智能设备产测工具打包脚本 ({self.system})")

        # 检查Python版本
        if not self.check_python_version():
            return False

        # 检查依赖
        if not self.check_dependencies():
            return False
        if not self.check_macos_architecture():
            return False

        # 检查必要文件
        if not self.check_required_files():
            response = input("\n是否继续打包? (y/N): ")
            if response.lower() != 'y':
                print("已取消打包")
                return False

        print()

        if self.camera_branch:
            self.prepare_camera()

        # 运行打包
        if not self.run_pyinstaller():
            return False

        # 复制外部资源到 dist 目录
        if not self.copy_external_resources():
            return False
        if not self.create_macos_installer():
            return False

        # 显示结果
        success = self.show_results()

        # 清理构建文件
        self.clean_build_files()

        return success


def build_macos_architectures(architectures, camera_args=()) -> bool:
    """使用隔离环境分别构建；Apple Silicon 上的 Intel 构建需要 Rosetta 2。"""
    root = Path(__file__).resolve().parent
    python = Path(sys.executable).resolve()
    required = set(architectures)
    actual = BuildScript.macos_binary_arches(python)
    if actual is None or not required.issubset(actual):
        print('构建两个架构需要 python.org 提供的 universal2 Python，当前解释器为：', python,
              file=sys.stderr)
        print('请使用该 Python 执行 build.py，或用 --macos-arch 仅构建当前架构。', file=sys.stderr)
        return False
    # 先检查两种架构都能启动，避免构建到一半才发现 Rosetta 不可用。
    for arch in architectures:
        try:
            subprocess.run(['/usr/bin/arch', '-' + arch, str(python), '-c',
                            'import platform; assert platform.machine() == ' + repr(arch)], check=True)
        except subprocess.CalledProcessError:
            print(f'无法运行 {arch} Python；M 芯片 Mac 上构建 Intel 包需先安装 Rosetta 2。',
                  file=sys.stderr)
            return False
    requirement_file = root / 'requirements.txt'
    for arch in architectures:
        print(f'\n准备 {arch} 独立构建环境...', flush=True)
        env_dir = root / '.build-envs' / ('macos-' + arch)
        env_python = env_dir / 'bin' / 'python'
        if not env_python.exists():
            subprocess.run(['/usr/bin/arch', '-' + arch, str(python), '-m', 'venv', str(env_dir)],
                           check=True)
        prefix = ['/usr/bin/arch', '-' + arch, str(env_python)]
        # 依赖不变时离线复用环境；不同架构的 wheel 始终安装在各自环境中。
        fingerprint = hashlib.sha256(requirement_file.read_bytes() +
                                     json.dumps(list(sys.version_info[:3])).encode()).hexdigest()
        marker = env_dir / 'requirements.sha256'
        if not marker.exists() or marker.read_text() != fingerprint:
            # 一些库已停止发布最新版 Intel wheel；优先选可用 wheel，
            # 避免仅打包应用却意外依赖 Rust/C 编译工具链。
            subprocess.run(prefix + ['-m', 'pip', 'install', '--prefer-binary',
                                     '-r', str(requirement_file)], check=True)
            marker.write_text(fingerprint)
        subprocess.run(prefix + [str(root / 'build.py'), '--macos-arch', arch, *camera_args],
                       cwd=root, check=True)
    print('\n两个原生 macOS 安装包均已生成：dist/*_arm64.dmg 和 dist/*_x86_64.dmg')
    return True


def main():
    """主函数"""
    parser = argparse.ArgumentParser(description='智能设备产测工具打包脚本')
    parser.add_argument('--macos-arch', choices=('both', 'arm64', 'x86_64', 'universal2'),
                        help='集成摄像头时默认当前架构，否则默认 both；universal2 需双架构依赖')
    parser.add_argument('--camera-branch', help='覆盖脚本中的摄像头分支，当前为 ' + CAMERA_BRANCH)
    parser.add_argument('--camera-repo', help='覆盖脚本中的摄像头 Git 地址或本机仓库目录')
    parser.add_argument('--camera-only', action='store_true', help='只构建摄像头，供源码首页调试')
    args = parser.parse_args()
    if args.camera_only and args.macos_arch == 'both':
        parser.error('--camera-only 请指定单个架构')
    if (CAMERA_ENABLED or args.camera_only or args.camera_repo) and args.camera_branch is None:
        args.camera_branch = CAMERA_BRANCH
    args.camera_repo = args.camera_repo or CAMERA_REPO
    if args.camera_branch is not None and not args.camera_branch.strip():
        parser.error('--camera-branch 不能为空')
    if args.camera_branch and platform.system() == 'Darwin' and not args.macos_arch:
        args.macos_arch = platform.machine()
    if args.macos_arch and platform.system() != 'Darwin':
        parser.error('--macos-arch 仅适用于 macOS')

    try:
        if platform.system() == 'Darwin' and args.macos_arch in (None, 'both'):
            camera_args = []
            if args.camera_branch:
                camera_args = ['--camera-branch', args.camera_branch, '--camera-repo', args.camera_repo]
            success = build_macos_architectures(('arm64', 'x86_64'), camera_args)
        else:
            builder = BuildScript(args.macos_arch, args.camera_branch, args.camera_repo)
            if args.camera_only:
                builder.prepare_camera()
                success = True
            else:
                success = builder.build()
        sys.exit(0 if success else 1)
    except CameraToolError as exc:
        print(f'摄像头构建失败：{exc}', file=sys.stderr)
        sys.exit(1)
    except CameraCheckoutError as exc:
        print(f'摄像头源码获取失败：{exc}', file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\n\n用户取消打包")
        sys.exit(1)
    except Exception as e:
        print(f"\n打包过程中发生错误: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    main()
