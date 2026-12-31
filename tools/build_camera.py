"""Build a selected CameraTester branch in isolation from the developer checkout."""
import json
import os
import plistlib
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory


class CameraCheckoutError(RuntimeError):
    """Git has already printed the underlying error to the build console."""


def checkout(repo, branch, source, system, local_dir=None):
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
        files.extend(['app.rc', 'ffmpeg-windows', 'qrencode-windows', 'qt-windows/*/mingw_64/*'])
    subprocess.run(['git', 'checkout', commit, '--', *files], cwd=source, check=True)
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
    for name in ('platforms/qwindows.dll', 'sqldrivers/qsqlite.dll', 'imageformats/qico.dll',
                 'Qt6Multimedia.dll', 'libgcc_s_seh-1.dll', 'libstdc++-6.dll', 'libwinpthread-1.dll'):
        if not (output / name).is_file():
            raise RuntimeError(f'CameraTester 缺少运行库 {name}')


def build_camera(repo, branch, system, arch, build_dir, destination, local_dir=None):
    build_dir.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=build_dir) as temp:
        source = Path(temp) / 'src'
        build = Path(temp) / 'build'
        commit = checkout(repo, branch, source, system, local_dir)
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
