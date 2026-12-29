"""Inspect and package a trusted, single-module Maven project in a fresh copy.

Maven's offline mode governs dependency resolution. Build plugins and tests
still run as the local user, so callers must obtain trust before building.
"""
from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import psutil


class BuildIssue(RuntimeError):
    """An actionable diagnostic safe for the local status page."""


_EXE = ".exe" if os.name == "nt" else ""
_HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_BUILD_SECONDS = 300


def _linked(path: Path) -> bool:
    flags = getattr(path.lstat(), "st_file_attributes", 0)
    return path.is_symlink() or bool(flags & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def inspect_project(root: Path) -> dict:
    """Read local POM declarations only. Never execute Maven for discovery."""
    pom = root / "pom.xml"
    try:
        if _linked(root) or _linked(pom) or not pom.is_file() or pom.stat().st_size > 2_000_000:
            raise BuildIssue("请提供真实项目目录及不超过 2 MB 的普通 pom.xml。")
        content = pom.read_bytes()
        if b"<!DOCTYPE" in content.replace(b"\0", b"").upper():
            raise BuildIssue("暂不解析包含文档类型声明的 pom.xml。")
        doc = ET.fromstring(content)
    except (OSError, ValueError, LookupError, ET.ParseError):
        raise BuildIssue("无法读取 pom.xml，请选择单模块 Maven 项目的根目录。") from None
    for node in doc.iter():
        node.tag = node.tag.rsplit("}", 1)[-1]
    module = doc.findtext("artifactId", "").strip()
    if doc.tag != "project" or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", module):
        raise BuildIssue("pom.xml 缺少可识别的项目 artifactId。")
    if doc.find(".//modules/module") is not None or doc.findtext("packaging", "jar").strip() != "jar":
        raise BuildIssue("当前仅支持单模块 JAR。请选择可独立构建的 Spring Boot 模块。")
    boot = any(n.text and n.text.strip() == "org.springframework.boot"
               for n in doc.iter("groupId"))
    if not boot:
        raise BuildIssue("未发现 Spring Boot 构建声明，请核对项目目录。")
    props = {n.tag: (n.text or "").strip() for n in doc.findall("./properties/*")}
    compilers = [p for p in doc.iter("plugin")
                 if p.findtext("artifactId", "").strip() == "maven-compiler-plugin"]
    override = any(p.findtext("artifactId", "").strip() == "maven-toolchains-plugin"
                   for p in doc.iter("plugin"))
    override |= "maven.compiler.executable" in props or any(
        p.find(".//executable") is not None or p.find(".//jdkToolchain") is not None
        for p in compilers
    )
    version = ""
    for key in ("release", "target", "source"):
        version = next((p.findtext("configuration/" + key, "").strip() for p in compilers
                        if p.findtext("configuration/" + key)), "") or props.get("maven.compiler." + key, "")
        if version:
            break
    version = version or props.get("java.version", "")
    for _ in range(5):
        ref = re.fullmatch(r"\$\{([^{}]+)\}", version)
        if not ref:
            break
        version = props.get(ref[1], version)
    if version and not re.fullmatch(r"(?:1\.)?\d{1,2}", version):
        raise BuildIssue("无法解析 Java 版本，请核对 POM 属性或父项目中继承的版本。")
    java = int(version.removeprefix("1.")) if version else None
    if not java and doc.findtext("parent/groupId") == "org.springframework.boot":
        if doc.findtext("parent/version", "").startswith(("3.", "4.")):
            java = 17
    return {"module": module, "java": java, "boot": boot, "compiler_override": override}


def _environment(home: Path) -> dict:
    # Avoid propagating API keys or Java/Maven option injection from the host.
    keys = ("SYSTEMROOT", "SystemDrive", "WINDIR", "COMSPEC", "PATHEXT", "TEMP",
            "TMP", "TMPDIR", "USERPROFILE", "HOME", "LANG", "LC_ALL", "PATH")
    env = {k: os.environ[k] for k in keys if k in os.environ}
    env.update(JAVA_HOME=str(home), PATH=str(home / "bin") + os.pathsep + env.get("PATH", ""))
    return env


def jdk_major(home: Path) -> int:
    """Check both runtime and compiler, including pre-Java-9 version strings."""
    versions = []
    for name in ("java", "javac"):
        executable = home / "bin" / (name + _EXE)
        if not executable.is_file():
            raise BuildIssue("所选目录不是完整 JDK，需要同时包含 java 和 javac。")
        try:
            out = subprocess.run([str(executable), "-version"], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 timeout=6, env=_environment(home), creationflags=_HIDDEN)
        except (OSError, subprocess.SubprocessError):
            raise BuildIssue("本机 JDK 版本检查失败，请核对可执行文件与访问权限。") from None
        match = re.search(rb'(?m)^(?:(?:openjdk|java) version "|javac )(?:1\.)?(\d{1,2})\b',
                          out.stdout)
        if out.returncode or not match:
            raise BuildIssue("无法确认本机 JDK 的主版本。")
        versions.append(int(match[1]))
    if versions[0] != versions[1]:
        raise BuildIssue("所选 JDK 的 java 与 javac 主版本不一致。")
    return versions[0]


def choose_jdk(required: int | None, extra: list[Path]) -> Path:
    """Prefer an exact match. Otherwise use the first compatible trusted JDK."""
    candidates = list(extra)
    if os.environ.get("JAVA_HOME"):
        candidates.append(Path(os.environ["JAVA_HOME"]))
    for tool in ("javac", "java"):
        location = shutil.which(tool)
        if location:
            candidates.append(Path(location).resolve().parent.parent)
    best = None
    seen = set()
    for home in candidates:
        try:
            home = home.resolve(strict=True)
            if home in seen:
                continue
            seen.add(home)
            major = jdk_major(home)
        except (OSError, RuntimeError):
            continue
        if required is None or major == required:
            return home
        if major > required and best is None:
            best = home
    if best:
        return best
    suffix = f"（项目目标为 Java {required}）" if required else ""
    raise BuildIssue(f"没有找到可用的完整 JDK{suffix}，请检查 JAVA_HOME 或本地 JDK 目录。")


def _copy(root: Path, work: Path, cancel) -> None:
    if work.resolve().is_relative_to(root.resolve()):
        raise BuildIssue("构建副本必须位于项目目录之外。")
    if work.exists() or work.is_symlink():
        raise BuildIssue("构建副本目录已存在，请为本次构建分配新目录。")
    remaining = 512 * 1024 * 1024

    def ignore(src, names):
        nonlocal remaining
        _check_cancel(cancel)
        skipped = set()
        for name in names:
            if name.lower() in {".git", "target", ".idea", ".env", "mvnw", "mvnw.cmd"}:
                skipped.add(name)
                continue
            path = Path(src) / name
            if _linked(path) or not (path.is_file() or path.is_dir()):
                raise BuildIssue("项目包含链接、挂载点或特殊文件，无法安全创建独立副本。")
            if path.is_file():
                remaining -= path.stat().st_size
                if remaining < 0:
                    raise BuildIssue("源码副本超过 512 MiB，请选择更小的独立模块。")
        return skipped

    shutil.copytree(root, work, ignore=ignore, copy_function=shutil.copyfile)
    for config in ("maven.config", "jvm.config", "extensions.xml"):
        path = work / ".mvn" / config
        if path.exists() and path.stat().st_size:
            raise BuildIssue("发现项目自定义 .mvn 配置，请人工核对构建参数与扩展后再运行。")


def _maven_command(jdk: Path, work: Path) -> list[str]:
    # Invoke the system Maven 3 launcher directly. Avoid Windows cmd.exe,
    # project wrapper scripts, and interpreting paths as command fragments.
    mvn = shutil.which("mvn")
    if not mvn:
        raise BuildIssue("未发现系统 Maven，请将已安装的 Maven 3 加入 PATH。")
    home = Path(mvn).resolve().parent.parent
    jars = list((home / "boot").glob("plexus-classworlds*.jar"))
    conf = home / "bin" / "m2.conf"
    if len(jars) != 1 or not conf.is_file():
        raise BuildIssue("无法定位系统 Maven 3 的启动文件。当前不执行项目自带 wrapper。")
    return [str(jdk / "bin" / ("java" + _EXE)), "-classpath", str(jars[0]),
            f"-Dclassworlds.conf={conf}", f"-Dmaven.home={home}",
            f"-Dmaven.multiModuleProjectDirectory={work}",
            "org.codehaus.plexus.classworlds.launcher.Launcher",
            "--batch-mode", "--offline", "package"]


def _check_cancel(cancel) -> None:
    if cancel.is_set():
        raise BuildIssue("构建已取消。")


def _stop_build(process) -> None:
    if process.poll() is not None:
        return
    incomplete = False
    try:
        children = psutil.Process(process.pid).children(recursive=True)
    except psutil.NoSuchProcess:
        process.wait(timeout=5)
        return
    except psutil.Error:
        incomplete = True
        children = []
    for child in reversed(children):
        try:
            child.kill()
        except psutil.NoSuchProcess:
            continue
        except psutil.Error:
            incomplete = True
    process.kill()
    process.wait(timeout=5)
    _, alive = psutil.wait_procs(children, timeout=3)
    if incomplete or alive:
        raise BuildIssue("构建进程已停止，部分子进程状态无法核实，请检查本机进程权限。")


def _package(work: Path, jdk: Path, cancel) -> None:
    command = _maven_command(jdk, work)
    _check_cancel(cancel)
    with tempfile.TemporaryFile() as log:
        process = subprocess.Popen(command, cwd=work, env=_environment(jdk),
                                   stdin=subprocess.DEVNULL, stdout=log,
                                   stderr=subprocess.STDOUT, creationflags=_HIDDEN)
        deadline = time.monotonic() + _BUILD_SECONDS
        try:
            while process.poll() is None:
                if cancel.wait(.2):
                    raise BuildIssue("构建已取消。")
                if time.monotonic() >= deadline:
                    raise BuildIssue("Maven 构建超过 5 分钟，已停止此次构建。")
        finally:
            _stop_build(process)
        if process.returncode:
            # Raw compiler logs may contain local paths, repository URLs or secrets.
            log.seek(max(0, log.tell() - 65536))
            tail = log.read().lower()
            if b"offline mode" in tail or b"has not been downloaded" in tail:
                raise BuildIssue("离线缓存缺少依赖或构建插件，请先按项目流程准备本机 Maven 缓存。")
            if b"invalid target release" in tail or b"release version" in tail:
                raise BuildIssue("编译目标版本不匹配，请核对 JDK 与 Maven 工具链配置。")
            if b"test failures" in tail or b"tests run:" in tail and b"failures: 0" not in tail:
                raise BuildIssue("项目测试未通过，未跳过测试，也未启动服务。")
            raise BuildIssue("离线 Maven 构建失败，请核对项目的编译、测试与插件配置。")


def _artifact(work: Path) -> Path:
    target = work / "target"
    if not target.is_dir() or _linked(target):
        raise BuildIssue("未找到本次构建的独立 target 目录。")
    candidates = []
    for jar in target.glob("*.jar"):
        if _linked(jar) or not jar.is_file():
            raise BuildIssue("构建产物不是普通文件，已停止启动。")
        with zipfile.ZipFile(jar) as archive:
            try:
                info = archive.getinfo("META-INF/MANIFEST.MF")
            except KeyError:
                continue
            if info.file_size > 65536:
                raise BuildIssue("JAR 清单过大，无法确认启动入口。")
            manifest = archive.read(info).replace(b"\r\n", b"\n").replace(b"\n ", b"")
            main = re.search(rb"(?m)^Main-Class: org\.springframework\.boot\.loader\."
                             rb"(?:launch\.)?(?:Jar|Properties)Launcher$", manifest)
            if main and re.search(rb"(?m)^Start-Class: \S+", manifest):
                candidates.append(jar)
    if len(candidates) != 1:
        raise BuildIssue("未能唯一识别可执行的 Spring Boot JAR，请核对 repackage 插件及启动类。")
    return candidates[0]


def build_project(root: Path, dest: Path, jdk: Path, emit, cancel) -> Path:
    """Return a verified Boot JAR under dest/project/target, never a prior build."""
    _check_cancel(cancel)
    inspect_project(root)
    try:
        work = dest.resolve() / "project"
        _copy(root, work, cancel)
        project = inspect_project(work)
        if project["compiler_override"]:
            raise BuildIssue("项目另行指定编译器或工具链，请核对实际编译版本，未更改项目配置。")
        if jdk_major(jdk) < (project["java"] or 0):
            raise BuildIssue("所选 JDK 低于项目要求，请重新选择本地 JDK。")
        emit("已创建独立源码副本，开始离线 Maven 打包，保留原测试。")
        _package(work, jdk, cancel)
        _check_cancel(cancel)
        artifact = _artifact(work)
        emit("已识别本次可执行 Spring Boot JAR，尚未验证服务是否启动。")
        return artifact
    except (OSError, subprocess.SubprocessError, zipfile.BadZipFile, KeyError):
        raise BuildIssue("无法完成本地构建，请检查目录权限、系统工具与构建产物。") from None
