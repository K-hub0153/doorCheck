"""Build a selected CameraTester branch in isolation from the developer checkout."""
import json
import os
import plistlib
import shutil
import subprocess
import sys
import sysconfig
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory


class CameraCheckoutError(RuntimeError):
    """Git has already printed the underlying error to the build console."""


class CameraToolError(RuntimeError):
    """The requested camera build or package cannot be used."""


WINDOWS_TOOLS = Path(__file__).resolve().parents[1] / '.build-envs' / 'camera-win'


def windows_tool_dirs(repo):
    """Include the tool paths Qt Creator used, even if PyCharm did not inherit them."""
    if repo and repo.is_dir():
        for pattern in ('build*/CMakeCache.txt', 'build*/*/CMakeCache.txt',
                        'cmake-build-*/CMakeCache.txt', 'out/build/*/CMakeCache.txt'):
            for cache in repo.glob(pattern):
                for line in cache.read_text(encoding='utf-8', errors='replace').splitlines():
                    if line.startswith(('CMAKE_COMMAND:', 'CMAKE_CXX_COMPILER:', 'CMAKE_MAKE_PROGRAM:')):
                        tool = Path(line.partition('=')[2])
                        if tool.is_absolute() and tool.is_file():
                            yield tool.parent
    yield WINDOWS_TOOLS / 'Lib/site-packages/cmake/data/bin'
    yield WINDOWS_TOOLS / 'mingw64/bin'
    yield Path(sysconfig.get_path('scripts'))
    yield Path(os.environ.get('ProgramFiles', 'C:/Program Files')) / 'CMake/bin'
    for root in (WINDOWS_TOOLS / 'Tools', Path.home() / 'Qt/Tools', Path('C:/Qt/Tools'),
                 Path('D:/Qt/Tools')):
        yield root / 'CMake_64/bin'
        yield root / 'Ninja'
        yield root / 'mingw1120_64/bin'
        yield from sorted(root.glob('mingw*_64/bin'), reverse=True)
    yield from map(Path, ('C:/msys64/mingw64/bin', 'C:/msys64/ucrt64/bin',
                          'C:/mingw64/bin', 'D:/mingw64/bin'))


def find_windows_tools(repo):
    dirs = list(dict.fromkeys(windows_tool_dirs(repo)))

    def candidates(name):
        for folder in dirs:
            if (folder / name).is_file():
                yield folder / name
        found = shutil.which(name)
        if found:
            yield Path(found)

    def probe(exe, flag):
        try:
            return subprocess.check_output([exe, flag], stderr=subprocess.STDOUT, text=True,
                                           errors='replace', timeout=10).strip()
        except (OSError, subprocess.SubprocessError):
            return ''

    cmake = compiler = make = None
    for exe in candidates('cmake.exe'):
        version = probe(exe, '--version').split()
        if version[:2] == ['cmake', 'version'] and len(version) >= 3:
            numbers = version[2].split('.')[:2]
            if all(n.isdigit() for n in numbers) and tuple(map(int, numbers)) >= (3, 20):
                cmake = exe
                break
    for exe in candidates('g++.exe'):
        if not (exe.parent / 'windres.exe').is_file():
            continue
        if not probe(exe, '-dumpmachine').startswith('x86_64-w64-mingw32'):
            continue
        make = exe.parent / 'mingw32-make.exe'
        if not make.is_file():
            make = next(candidates('ninja.exe'), None) or next(candidates('mingw32-make.exe'), None)
        if make:
            compiler = exe
            break
    return cmake, compiler, make


def prepare_windows_tools(need_cmake, need_mingw):
    """Install only missing build tools in a private environment outside build/."""
    python = WINDOWS_TOOLS / 'Scripts/python.exe'
    packages = []
    if need_cmake:
        packages.append('cmake>=3.20,<4')
    if need_mingw:
        packages.append('aqtinstall>=3.1,<4')
    print(f'正在 {WINDOWS_TOOLS} 内准备 Windows 编译工具：{packages}', flush=True)
    try:
        if not python.is_file():
            subprocess.run([sys.executable, '-m', 'venv', WINDOWS_TOOLS], check=True)
        subprocess.run([python, '-m', 'pip', 'install', *packages], check=True)
        if need_mingw:
            # Qt's tools_mingw90 package contains GCC 11.2.0, matching Qt 6.5.3.
            subprocess.run([python, '-m', 'aqt', 'install-tool', 'windows', 'desktop',
                            'tools_mingw90', 'qt.tools.win64_mingw900', '--outputdir', WINDOWS_TOOLS],
                           cwd=WINDOWS_TOOLS, check=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise CameraToolError(f'项目内准备 Windows 编译工具失败：{exc}。'
                              '可将已有工具的 bin 目录加入 PyCharm 的 PATH，或配置 CAMERA_WINDOWS_PACKAGE。') from exc


def windows_environment(repo, auto_setup):
    cmake, compiler, make = find_windows_tools(repo)
    if auto_setup and not (cmake and compiler):
        prepare_windows_tools(not cmake, not compiler)
        cmake, compiler, make = find_windows_tools(repo)
    if not (cmake and compiler):
        missing = []
        if not cmake:
            missing.append('CMake 3.20+')
        if not compiler:
            missing.append('64 位 MinGW-w64（g++、windres 和 mingw32-make 或 Ninja）')
        raise CameraToolError('找不到可用的 ' + '、'.join(missing) +
                              '。请检查 PyCharm 的 PATH 或设置 CAMERA_WINDOWS_PACKAGE。')
    generator = 'Ninja' if make.name.lower() == 'ninja.exe' else 'MinGW Makefiles'
    print(f'Windows 原生编译：{cmake}\nC++：{compiler}\n{generator}：{make}', flush=True)
    env = os.environ.copy()
    env['PATH'] = os.pathsep.join([str(compiler.parent), str(make.parent), str(cmake.parent),
                                   env.get('PATH', '')])
    args = ['-G', generator, f'-DCMAKE_MAKE_PROGRAM={make.as_posix()}',
            f'-DCMAKE_CXX_COMPILER={compiler.as_posix()}',
            f'-DCMAKE_RC_COMPILER={compiler.parent.as_posix()}/windres.exe']
    return cmake, env, args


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
    subprocess.run(['git', '-c', 'core.autocrlf=false', '-c', 'core.longpaths=true',
                    'checkout', commit, '--', *files], cwd=source, check=True)
    print(f'CameraTester {branch} @ {commit}', flush=True)
    return commit


def adapt_ffmpeg_errors(source):
    """Only patch the temporary Windows checkout. MinGW rejects av_err2str's C99 array."""
    player = source / 'src/ffmpegplayer.cpp'
    if not player.is_file():
        return
    code = player.read_bytes()
    calls = code.count(b'av_err2str(')
    if not calls:
        return
    include = b'#include "ffmpegplayer.h"'
    if include not in code:
        raise CameraToolError('ffmpegplayer.cpp 的头文件已变化，请检查 av_err2str 兼容处理。')
    helper = b'''

static QString cameraFFmpegError(int code)
{
    char buffer[AV_ERROR_MAX_STRING_SIZE] = {};
    av_strerror(code, buffer, sizeof(buffer));
    return QString::fromUtf8(buffer);
}
'''
    code = code.replace(include, include + helper, 1)
    player.write_bytes(code.replace(b'av_err2str(', b'cameraFFmpegError('))
    print(f'已适配 MinGW 下的 FFmpeg 错误信息转换（{calls} 处）', flush=True)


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
        adapt_ffmpeg_errors(source)
        qt = next((source / 'qt-windows').glob('*/mingw_64'))
        qr = source / 'qrencode-windows/mingw64'
        # The repository ships the DLL without an import library. MinGW links it directly.
        args += [f'-DQt6_DIR={qt.as_posix()}/lib/cmake/Qt6', f'-DCMAKE_PREFIX_PATH={qt.as_posix()}',
                 f'-DQRENCODE_INCLUDE_DIR={qr.as_posix()}/include',
                 f'-DQRENCODE_LIBRARY={qr.as_posix()}/bin/libqrencode.dll',
                 f'-DFFMPEG_INCLUDE_DIR={source.as_posix()}/ffmpeg-windows/include']
        for lib in ('avformat', 'avcodec', 'avutil', 'swscale', 'swresample'):
            library = source / 'ffmpeg-windows/lib' / f'lib{lib}.dll.a'
            if not library.is_file():
                library = library.with_name(f'{lib}.lib')
            args.append(f'-DFFMPEG_LIB{lib.upper()}={library.as_posix()}')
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


WINDOWS_QT_DLLS = ('Qt6Core.dll', 'Qt6Gui.dll', 'Qt6Widgets.dll', 'Qt6Sql.dll', 'Qt6Network.dll',
                   'Qt6Multimedia.dll', 'Qt6MultimediaWidgets.dll', 'Qt6PrintSupport.dll')
WINDOWS_QT_PLUGINS = ('platforms/qwindows.dll', 'sqldrivers/qsqlite.dll', 'imageformats/qico.dll')
MINGW_DLLS = ('libgcc_s_seh-1.dll', 'libstdc++-6.dll', 'libwinpthread-1.dll')


def deploy_windows(binary, qt, source, output, env):
    # The bundled SDK can contain qwindows.dll even when windeployqt cannot discover it.
    print(f'从编译使用的 Qt SDK 部署 Windows 运行库和插件：{qt}', flush=True)
    shutil.copy2(binary, output)
    compiler_bin = Path(env['PATH'].split(os.pathsep)[0])
    plugins = qt / 'plugins'
    files = {name: qt / 'bin' / name for name in WINDOWS_QT_DLLS}
    files.update({name: plugins / name for name in WINDOWS_QT_PLUGINS})
    for name in MINGW_DLLS:
        dll = compiler_bin / name
        files[name] = dll if dll.is_file() else qt / 'bin' / name
    media = list(plugins.glob('multimedia/*mediaplugin.dll'))
    for dll in media:
        files[dll.relative_to(plugins).as_posix()] = dll
    for name in ('imageformats/qjpeg.dll', 'tls/qschannelbackend.dll',
                 'networkinformation/qnetworklistmanager.dll', 'styles/qwindowsvistastyle.dll'):
        if (plugins / name).is_file():
            files[name] = plugins / name

    missing = [str(path) for path in files.values() if not path.is_file()]
    if not media:
        missing.append(str(plugins / 'multimedia/*mediaplugin.dll'))
    if missing:
        raise CameraToolError('摄像头 Windows 运行库或插件缺失：' + '、'.join(missing))

    for name, dll in files.items():
        target = output / name
        target.parent.mkdir(exist_ok=True)
        shutil.copy2(dll, target)
    (output / 'qt.conf').write_text('[Paths]\nPrefix=.\nPlugins=.\n', encoding='utf-8')
    for dll in (source / 'ffmpeg-windows/bin').glob('*.dll'):
        shutil.copy2(dll, output)
    shutil.copy2(source / 'qrencode-windows/mingw64/bin/libqrencode.dll', output)


def verify_windows_package(folder):
    required = ('CameraTester.exe', 'config.json', 'label_config.json', 'data/fonts/FZLanTingYuanS.ttf',
                'data/sn_blank_template.png', *WINDOWS_QT_PLUGINS, *WINDOWS_QT_DLLS, *MINGW_DLLS,
                'libqrencode.dll',
                'avcodec-*.dll', 'avformat-*.dll', 'avutil-*.dll', 'swscale-*.dll', 'swresample-*.dll')
    missing = [name for name in required if not any(p.is_file() for p in folder.glob(name))]
    if missing:
        raise CameraToolError('摄像头 Windows 包缺少文件：' + '、'.join(missing))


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
                 windows_auto_setup=True, windows_package=None):
    build_dir.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=build_dir) as temp:
        source = Path(temp) / 'src'
        build = Path(temp) / 'build'
        cmake, env, extra = 'cmake', None, []
        if system == 'Windows':
            if windows_package:
                import_windows_package(Path(windows_package), destination, branch, Path(temp))
                return
            root = Path(repo) if Path(repo).is_dir() else local_dir
            cmake, env, extra = windows_environment(root, windows_auto_setup)
        commit = checkout(repo, branch, source, system, local_dir)
        args, qt = configure(source, system, arch, repo, local_dir)
        subprocess.run([cmake, '-S', source, '-B', build, *extra, *args], check=True, env=env)
        subprocess.run([cmake, '--build', build, '--config', 'Release', '--target',
                        'CameraTester', '--parallel', str(os.cpu_count() or 2)], check=True, env=env)
        output = Path(temp) / 'camera'
        output.mkdir()
        resources = output
        if system == 'Darwin':
            resources = deploy_mac(build / 'CameraTester', qt, output)
        elif system == 'Windows':
            deploy_windows(build / 'CameraTester.exe', qt, source, output, env)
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
