"""Build a selected CameraTester branch in isolation from the developer checkout."""
import json
import os
import plistlib
import shutil
import subprocess
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory


class CameraCheckoutError(RuntimeError):
    """Git has already printed the underlying error to the build console."""


class CameraToolError(RuntimeError):
    """The requested camera build or package cannot be used."""


def checkout(repo, branch, source, system, local_dir=None, *, use_windows_script=False):
    subprocess.run(['git', 'check-ref-format', 'refs/heads/' + branch], check=True)
    # The repository contains two large Qt SDKs. Only populate the target SDK.
    local = Path(repo).is_dir()
    if local:
        print(f'使用本地摄像头仓库：{repo}，分支：{branch}', flush=True)
        options = ['--shared']
    elif Path(repo).is_absolute():
        raise CameraCheckoutError(f'本地仓库目录不存在：{repo}，请检查 build.py 中的摄像头路径。')
    else:
        options = ['--depth=1']
        if local_dir and (local_dir / '.git').exists():
            # Reuse the local SDK objects, but always resolve the branch on the remote.
            options.extend(['--reference-if-able', local_dir])
    # Inherit the terminal so Git can prompt or open its configured credential manager.
    try:
        subprocess.run(['git', 'clone', '--quiet', '--no-checkout', '--single-branch',
                        '--branch', branch, *options, '--', repo, source], check=True)
    except subprocess.CalledProcessError as exc:
        if local:
            raise CameraCheckoutError(
                f'请检查 {repo} 是否为 Git 仓库，并确认本地分支 {branch} 存在。'
            ) from None
        hint = f'请检查上方 Git 提示、仓库地址及分支 {branch}（退出码 {exc.returncode}）。'
        if str(repo).startswith('https://'):
            hint += '若认证失败，请通过 Git 登录有该仓库读取权限的账号。'
        elif str(repo).startswith(('ssh://', 'git@')):
            hint += '若 SSH 认证失败，可将 build.py 的 CAMERA_REPO 改为 HTTPS 克隆地址。'
        raise CameraCheckoutError(hint + '也可用 --camera-repo 指定本地 Git 仓库。') from None
    # clone --branch also accepts tags. Require an actual branch.
    commit = subprocess.check_output(
        ['git', 'rev-parse', '--verify', 'refs/heads/' + branch], cwd=source, text=True
    ).strip()
    files = ['CMakeLists.txt', 'src', 'data', 'config.json', 'label_config.json']
    if system == 'Darwin':
        files.append('qt-windows/*/macos/*')
    elif system == 'Windows':
        if use_windows_script:
            # The script owns the build and may consume additional SDKs and scripts.
            files = ['.']
        else:
            files.extend(['app.rc', 'ffmpeg-windows', 'qrencode-windows', 'qt-windows/*/mingw_64/*'])
    subprocess.run(['git', '-c', 'core.autocrlf=false', '-c', 'core.longpaths=true',
                    'checkout', commit, '--', *files], cwd=source, check=True)
    print(f'CameraTester {branch} @ {commit}', flush=True)
    return commit


def configure(source, system, arch, repo, local_dir=None):
    args = ['-DCMAKE_BUILD_TYPE=Release', '-DENABLE_PRINT_SUPPORT=ON']
    if system == 'Darwin':
        # CameraTester normally writes JSON, logs and captures beside the executable.
        # Route them to the launcher's writable working directory in the staged copy.
        for name in ('main', 'mainwindow', 'labelprintdialog', 'labelprinterutil',
                     'cameraviewwidget', 'duallenscapture', 'mesclient', 'macallocconfig'):
            file = source / 'src' / (name + '.cpp')
            if not file.is_file():
                continue
            content = file.read_bytes()
            if b'QCoreApplication::applicationDirPath()' in content:
                file.write_bytes(b'#include <QDir>\n' + content.replace(
                    b'QCoreApplication::applicationDirPath()', b'QDir::currentPath()'))
        qt = next((source / 'qt-windows').glob('*/macos'))
        prefixes = [qt]
        local = Path(repo) if Path(repo).is_dir() else local_dir
        if os.environ.get('CMAKE_PREFIX_PATH'):
            prefixes.extend(os.environ['CMAKE_PREFIX_PATH'].split(os.pathsep))
        elif local and (local / 'build-ui/deps/local').is_dir():
            prefixes.append((local / 'build-ui/deps/local').resolve())
        prefixes.extend(Path(p) for p in ('/opt/homebrew/opt/ffmpeg@6', '/usr/local/opt/ffmpeg@6')
                        if Path(p).is_dir())
        target = 'arm64;x86_64' if arch == 'universal2' else arch
        # Qt 6.5 asks for legacy AGL, which is absent from recent macOS SDKs.
        args += ['-DWrapOpenGL_AGL:STRING=$<0:AGL>', '-DCMAKE_OSX_ARCHITECTURES=' + target,
                 '-DCMAKE_PREFIX_PATH=' + ';'.join(map(str, prefixes))]
    elif system == 'Windows':
        qt = next((source / 'qt-windows').glob('*/mingw_64'))
        qr = source / 'qrencode-windows/mingw64'
        # The repository ships the DLL without an import library. MinGW links it directly.
        args += ['-G', 'MinGW Makefiles', f'-DCMAKE_PREFIX_PATH={qt.as_posix()}',
                 f'-DQRENCODE_INCLUDE_DIR={qr.as_posix()}/include',
                 f'-DQRENCODE_LIBRARY={qr.as_posix()}/bin/libqrencode.dll',
                 f'-DFFMPEG_INCLUDE_DIR={source.as_posix()}/ffmpeg-windows/include']
        for lib in ('avformat', 'avcodec', 'avutil', 'swscale', 'swresample'):
            args.append(f'-DFFMPEG_LIB{lib.upper()}={source.as_posix()}/ffmpeg-windows/lib/{lib}.lib')
    else:
        qt = None
    return args, qt


def deploy_mac(binary, qt, output):
    app = output / 'CameraTester.app'
    contents = app / 'Contents'
    (contents / 'MacOS').mkdir(parents=True)
    shutil.copy2(binary, contents / 'MacOS')
    with (contents / 'Info.plist').open('wb') as stream:
        plistlib.dump(dict(CFBundleExecutable='CameraTester', CFBundleName='CameraTester',
                           CFBundleIdentifier='com.weidian.devicefactorytool.camera',
                           CFBundlePackageType='APPL', NSHighResolutionCapable=True), stream)
    resources = contents / 'Resources'
    resources.mkdir()
    # Only SQLite is needed. Skip the optional ODBC/Postgres drivers and their external libraries.
    subprocess.run([qt / 'bin/macdeployqt', app, '-appstore-compliant'], check=True)
    for plugin in ('platforms/libqcocoa.dylib', 'sqldrivers/libqsqlite.dylib',
                   'imageformats/libqico.dylib', 'multimedia/libdarwinmediaplugin.dylib'):
        if not (contents / 'PlugIns' / plugin).is_file():
            raise RuntimeError(f'CameraTester 缺少 Qt 插件 {plugin}')
    return resources


def deploy_windows(binary, qt, source, output):
    exe = shutil.copy2(binary, output)
    subprocess.run([qt / 'bin/windeployqt.exe', '--release', '--compiler-runtime', exe], check=True)
    for dll in (source / 'ffmpeg-windows/bin').glob('*.dll'):
        shutil.copy2(dll, output)
    shutil.copy2(source / 'qrencode-windows/mingw64/bin/libqrencode.dll', output)


def verify_windows_package(folder):
    required = ('CameraTester.exe', 'config.json', 'label_config.json', 'data/fonts/FZLanTingYuanS.ttf',
                'data/sn_blank_template.png', 'platforms/qwindows.dll', 'sqldrivers/qsqlite.dll',
                'imageformats/qico.dll', 'Qt6Core.dll', 'Qt6Gui.dll', 'Qt6Widgets.dll', 'Qt6Sql.dll',
                'Qt6Network.dll', 'Qt6Multimedia.dll', 'Qt6MultimediaWidgets.dll', 'Qt6PrintSupport.dll',
                'libgcc_s_seh-1.dll', 'libstdc++-6.dll', 'libwinpthread-1.dll', 'libqrencode.dll',
                'avcodec-*.dll', 'avformat-*.dll', 'avutil-*.dll', 'swscale-*.dll', 'swresample-*.dll')
    missing = [name for name in required if not any(p.is_file() for p in folder.glob(name))]
    if missing:
        raise CameraToolError('摄像头 Windows 包缺少文件：' + '、'.join(missing))


def find_windows_bash(configured):
    if configured:
        if not Path(configured).is_file():
            raise CameraToolError(f'CAMERA_WINDOWS_BASH 路径无效：{configured}')
        return str(configured)
    bash = shutil.which('bash')
    if bash:
        return bash
    git = shutil.which('git')
    if git:
        # Git for Windows usually exposes only Git/cmd on PyCharm's PATH.
        candidate = Path(git).parent.parent / 'bin/bash.exe'
        if candidate.is_file():
            return str(candidate)
    return None


def rebuild_windows(source, bash, local_dir):
    script = source / 'rebuild-win.sh'
    if not script.is_file():
        raise CameraToolError('当前分支没有 rebuild-win.sh，请检查摄像头分支。')
    for path in (script, source / 'build-win-cross.sh'):
        if path.is_file():
            path.write_bytes(path.read_bytes().replace(b'\r\n', b'\n'))
    # The upstream script links this import library, which is ignored by Git.
    qr = Path('qrencode-windows/mingw64/lib/libqrencode.dll.a')
    if local_dir and (local_dir / qr).is_file() and not (source / qr).exists():
        (source / qr).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(local_dir / qr, source / qr)
    # Load the same tool paths as a login shell. Keep Git Bash in the isolated checkout.
    env = dict(os.environ, CHERE_INVOKING='1')
    print(f'执行 {bash} --login -e ./rebuild-win.sh，工作目录：{source}', flush=True)
    try:
        subprocess.run([bash, '--login', '-e', './rebuild-win.sh'], cwd=source, env=env, check=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise CameraToolError(
            f'rebuild-win.sh 执行失败：{exc}。请核对上面的脚本输出，'
            '可设置 CAMERA_WINDOWS_BASH 为单独编译时的 bash.exe 完整路径，'
            '或设置 CAMERA_WINDOWS_PACKAGE 为该脚本已生成的 dist-win.zip 或 dist-win。'
        ) from exc
    folder = source / 'dist-win'
    verify_windows_package(folder)
    return folder


def import_windows_package(package, destination, branch, temp):
    if not package.exists():
        raise CameraToolError(f'找不到指定的摄像头 Windows 包：{package}')
    print(f'使用 rebuild-win.sh 生成的摄像头包：{package}', flush=True)
    folder = package
    if package.is_file():
        folder = temp / 'unpacked'
        try:
            with zipfile.ZipFile(package) as archive:
                archive.extractall(folder)
        except zipfile.BadZipFile as exc:
            raise CameraToolError(f'无法读取摄像头压缩包：{package}') from exc
        if (folder / 'dist-win').is_dir():
            folder /= 'dist-win'
    verify_windows_package(folder)
    version = folder / 'version.json'
    if version.is_file():
        metadata = json.loads(version.read_text(encoding='utf-8'))
        if metadata.get('branch') != branch:
            raise CameraToolError(f'摄像头包分支与 {branch} 不一致，请重新生成。')
        print(f"CameraTester {branch} @ {metadata.get('commit')}")
    else:
        print(f'注意：原始 dist-win 包没有版本记录，请确认来源分支是 {branch}。')
    shutil.copytree(folder, destination, dirs_exist_ok=True)
    if not version.is_file():
        # An older integration build may have left its commit in this output directory.
        (destination / 'version.json').unlink(missing_ok=True)


def build_camera(repo, branch, system, arch, build_dir, destination, local_dir=None,
                 windows_bash=None, windows_package=None):
    build_dir.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=build_dir) as temp:
        source = Path(temp) / 'src'
        build = Path(temp) / 'build'
        bash = None
        if system == 'Windows':
            if windows_package:
                import_windows_package(Path(windows_package), destination, branch, Path(temp))
                return
            bash = find_windows_bash(windows_bash)
            if not bash and not shutil.which('cmake'):
                raise CameraToolError('请在 build.py 的 CAMERA_WINDOWS_BASH 中填写单独编译时使用的 bash.exe 路径。')
        commit = checkout(repo, branch, source, system, local_dir, use_windows_script=bool(bash))
        if bash:
            root = Path(repo) if Path(repo).is_dir() else local_dir
            output = rebuild_windows(source, bash, root)
            (output / 'version.json').write_text(
                json.dumps(dict(branch=branch, commit=commit), indent=2), encoding='utf-8')
            shutil.copytree(output, destination, dirs_exist_ok=True)
            return
        args, qt = configure(source, system, arch, repo, local_dir)
        subprocess.run(['cmake', '-S', source, '-B', build, *args], check=True)
        subprocess.run(['cmake', '--build', build, '--config', 'Release', '--target',
                        'CameraTester', '--parallel', str(os.cpu_count() or 2)], check=True)
        output = Path(temp) / 'camera'
        output.mkdir()
        resources = output
        if system == 'Darwin':
            resources = deploy_mac(build / 'CameraTester', qt, output)
        elif system == 'Windows':
            deploy_windows(build / 'CameraTester.exe', qt, source, output)
        else:
            shutil.copy2(build / 'CameraTester', output)
        for name in ('config.json', 'label_config.json'):
            shutil.copy2(source / name, resources)
        shutil.copytree(source / 'data', resources / 'data', ignore=shutil.ignore_patterns('*.py'))
        (resources / 'version.json').write_text(
            json.dumps(dict(branch=branch, commit=commit), indent=2), encoding='utf-8')
        if system == 'Windows':
            verify_windows_package(output)
        destination.mkdir(parents=True, exist_ok=True)
        if system == 'Darwin':
            subprocess.run(['codesign', '--force', '--deep', '--sign', '-',
                            output / 'CameraTester.app'], check=True)
            app = destination / 'CameraTester.app'
            if app.exists():
                shutil.rmtree(app)
            (output / app.name).rename(app)
        else:
            shutil.copytree(output, destination, dirs_exist_ok=True)
