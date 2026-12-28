"""Platform discovery; never close an existing Codex process."""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

from .profiles import data_dir


# Read the packaged bridge at startup. Temporary-file cleanup can remove the
# one-file extraction directory while the launcher window is still open.
_bundled_windows_bridge = None
if os.name == "nt" and getattr(sys, "frozen", False):
    try:
        _bundled_windows_bridge = Path(__file__).with_name("ProviderBridge.exe").read_bytes()
    except OSError:
        pass  # Report a missing or unreadable bridge when the user clicks Launch.


def system_powershell() -> str:
    """Use native PowerShell even from the x86 launcher on x64 Windows."""
    windows = Path(os.environ.get("WINDIR", "C:/Windows"))
    native = windows / "Sysnative" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    standard = windows / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    return str(native if native.is_file() else standard)


def windows_app_entry(package: Path, desktop: Path) -> Path:
    """Use the package-scoped execution alias so Windows supplies MSIX identity."""
    manifest = package / "AppxManifest.xml"
    if not manifest.is_file():
        return desktop
    from xml.etree import ElementTree
    apps = ElementTree.parse(manifest).findall("./{*}Applications/{*}Application")
    for app in apps:
        if app.get("Id") != "App":
            continue
        aliases = {node.get("Alias") for node in app.iterfind(".//{*}ExecutionAlias")}
        if "chatgpt-desktop.exe" not in aliases:
            break
        # Never search PATH or pass provider credentials to an ordinary EXE.
        publisher = package.name.rsplit("_", 1)[-1]
        if not publisher.isalnum() or not package.name.startswith("OpenAI.Codex_"):
            raise RuntimeError("无法识别 Codex 程序包。")
        alias = (Path(os.environ["LOCALAPPDATA"]) / "Microsoft/WindowsApps" /
                 ("OpenAI.Codex_" + publisher) / "chatgpt-desktop.exe")
        try:
            if getattr(alias.lstat(), "st_reparse_tag", 0) == 0x8000001B:  # IO_REPARSE_TAG_APPEXECLINK
                return alias
        except OSError:
            pass
        raise RuntimeError("Codex 启动别名不可用。请在 Windows 设置的“应用执行别名”中启用 chatgpt-desktop.exe，或修复 Codex 安装。")
    if any(app.get("Id") == "Skydive" for app in apps):
        raise RuntimeError("当前 Codex 安装缺少桌面启动别名，请修复或更新 Codex。")
    return desktop  # Legacy packages without Skydive.


def windows_runtime() -> tuple[Path, Path, Path]:
    """Return execution entry, CLI, and the official argv[0]."""
    if os.name != "nt":
        raise RuntimeError("此操作只适用于 Windows。")
    query = "(Get-AppxPackage -Name OpenAI.Codex | Sort-Object Version -Descending | Select-Object -First 1).InstallLocation"
    result = subprocess.run([system_powershell(), "-NoProfile", "-NonInteractive", "-Command", query],
                            capture_output=True, text=True, timeout=20, creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode or not result.stdout.strip():
        raise RuntimeError("找不到 Codex Desktop 安装包。")
    package = Path(result.stdout.strip())
    app = package / "app" / "ChatGPT.exe"
    bundled = package / "app" / "resources" / "codex.exe"
    if not app.is_file() or not bundled.is_file():
        raise RuntimeError("Codex Desktop 安装目录不完整。")
    image = app
    app = windows_app_entry(package, image)
    digest = hashlib.sha256(bundled.read_bytes()).digest()
    root = Path(os.environ["LOCALAPPDATA"]) / "OpenAI" / "Codex" / "bin"
    for cli in root.glob("*/codex.exe"):
        try:
            if hashlib.sha256(cli.read_bytes()).digest() == digest:
                return (app, cli, image)
        except OSError:
            continue  # An obsolete cache entry must not hide the bundled runtime.
    # Store updates replace the app before Desktop populates its CLI cache. The
    # executable in this very package is already the matching official runtime.
    return (app, bundled, image)


def ensure_windows_bridge() -> Path:
    if os.name != "nt":
        raise RuntimeError("Windows bridge is unavailable on this system")
    if getattr(sys, "frozen", False):
        raw = _bundled_windows_bridge
        if raw is None:
            raise RuntimeError("无法读取启动器内置的 Windows 桥接程序，请完全退出启动器后重新打开。")
        # Persist outside the one-file extraction folder: Codex outlives the launcher.
        from .config import atomic_write
        directory = data_dir() / "runtime"
        result = directory / ("bridge-" + hashlib.sha256(raw).hexdigest()[:16] + ".exe")
        if not result.exists() or result.read_bytes() != raw:
            atomic_write(result, raw)
        return result
    source = Path(__file__).resolve().parent / "ProviderBridge.cs"
    compiler = Path(os.environ["WINDIR"]) / "Microsoft.NET" / "Framework64" / "v4.0.30319" / "csc.exe"
    if not source.is_file() or not compiler.is_file():
        raise RuntimeError("缺少桥接源码或 .NET 编译器。")
    directory = data_dir() / "runtime"
    directory.mkdir(parents=True, exist_ok=True)
    result = directory / ("bridge-" + hashlib.sha256(source.read_bytes()).hexdigest()[:16] + ".exe")
    if not result.exists():
        proc = subprocess.run([str(compiler), "/nologo", "/target:exe", "/reference:System.Web.Extensions.dll",
                               "/out:" + str(result), str(source)], capture_output=True,
                              timeout=30, creationflags=subprocess.CREATE_NO_WINDOW)
        if proc.returncode or not result.exists():
            raise RuntimeError("无法编译桌面端路由桥接程序。")
    return result


def posix_bridge() -> Path:
    directory = data_dir() / "runtime"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / "provider-bridge"
    # Executable shebang permits a path only; quoting in shell handles spaces in Python path.
    import shlex
    if getattr(sys, "frozen", False):
        script = "#!/bin/sh\nexport PYINSTALLER_RESET_ENVIRONMENT=1\nexec " + shlex.quote(sys.executable) + " --bridge \"$@\"\n"
    else:
        script = "#!/bin/sh\nexec " + shlex.quote(sys.executable) + " -m codex_provider_launcher.bridge \"$@\"\n"
    from .config import atomic_write
    atomic_write(path, script.encode("utf-8"))
    path.chmod(0o700)
    return path


def find_mac_desktop() -> Path | None:
    for candidate in (Path("/Applications/Codex.app/Contents/MacOS/Codex"),
                      Path("/Applications/ChatGPT.app/Contents/MacOS/ChatGPT"),
                      Path.home() / "Applications/Codex.app/Contents/MacOS/Codex",
                      Path.home() / "Applications/ChatGPT.app/Contents/MacOS/ChatGPT"):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def find_linux_desktop() -> Path | None:
    name = shutil.which("chatgpt")
    if name and Path(name).is_file() and os.access(name, os.X_OK):
        return Path(name)
    return None


def find_posix_cli(desktop: Path | None = None) -> Path | None:
    """Resolve a CLI when a desktop launcher has Finder's minimal PATH."""
    if desktop is not None:
        binary = desktop.resolve()
        for candidate in (binary.parent.parent / "Resources" / "codex",
                          binary.parent.parent / "Resources" / "bin" / "codex",
                          binary.parent / "resources" / "codex",
                          Path("/usr/lib/chatgpt/resources/codex")):
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return candidate.resolve()
    name = shutil.which("codex")
    if name:
        return Path(name).resolve()
    for directory in (Path.home() / ".local/bin", Path.home() / ".npm-global/bin",
                      Path.home() / ".cargo/bin", Path("/opt/homebrew/bin"), Path("/usr/local/bin")):
        candidate = directory / "codex"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate.resolve()
    return None


def is_desktop_running() -> bool:
    if os.name == "nt":
        query = "Get-CimInstance Win32_Process -Filter \"Name='ChatGPT.exe'\" | ForEach-Object { $_.ExecutablePath }"
        result = subprocess.run([system_powershell(), "-NoProfile", "-NonInteractive", "-Command", query],
                                capture_output=True, text=True, timeout=20, creationflags=subprocess.CREATE_NO_WINDOW)
        if result.returncode:
            raise RuntimeError("无法确认 Codex 是否已经运行；为保护配置已停止。")
        return any("openai.codex_" in line.lower() for line in result.stdout.splitlines())
    if sys.platform == "darwin":
        result = subprocess.run(["ps", "-axo", "comm="], capture_output=True, text=True, timeout=10, check=True)
        return any("Codex.app/Contents/MacOS/" in line or "ChatGPT.app/Contents/MacOS/" in line for line in result.stdout.splitlines())
    if sys.platform.startswith("linux"):
        desktop = find_linux_desktop()
        if not desktop:
            return False
        resolved = desktop.resolve()
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                executable = (entry / "exe").resolve(strict=True)
                if executable == resolved or (str(executable).startswith("/usr/lib/chatgpt/") and executable.name.lower() == "chatgpt"):
                    return True
            except (OSError, RuntimeError):
                continue
    return False
