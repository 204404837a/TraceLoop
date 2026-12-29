"""The startup builder must only package an authorized fresh copy."""
from pathlib import Path
from threading import Event
from types import SimpleNamespace
import zipfile

import pytest

from startup import build


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "source"
    path.mkdir()
    (path / "pom.xml").write_text(
        """<project xmlns="http://maven.apache.org/POM/4.0.0">
        <parent><groupId>org.springframework.boot</groupId>
        <artifactId>spring-boot-starter-parent</artifactId><version>4.0.6</version></parent>
        <artifactId>orders-api</artifactId>
        <properties><java.version>17</java.version></properties>
        </project>""", encoding="utf-8")
    return path


def add_pom(source, xml):
    pom = source / "pom.xml"
    pom.write_text(pom.read_text().replace("</project>", xml + "</project>"))


def fake_jar(work: Path, name="orders.jar", boot=True):
    dest = work / "target" / name
    dest.parent.mkdir(exist_ok=True)
    with zipfile.ZipFile(dest, mode="w") as jar:
        if boot:
            jar.writestr("META-INF/MANIFEST.MF",
                         "Main-Class: org.springframework.boot.loader.launch.JarLaun\r\n cher\r\n"
                         "Start-Class: local.Application\r\n")
    return dest


def test_read_pom_and_toolchain_without_running_maven(source):
    assert build.inspect_project(source) == dict(module="orders-api", boot=True, java=17,
                                                 compiler_override=False)
    add_pom(source, """<build><plugins><plugin><artifactId>maven-compiler-plugin</artifactId>
        <configuration><release>${java.version}</release><executable>old-javac</executable>
        </configuration></plugin></plugins></build>""")
    assert build.inspect_project(source)["compiler_override"]
    with pytest.raises(build.BuildIssue, match="工具链"):
        build.build_project(source, source.parent / "copy", Path("unused"), print, Event())


@pytest.mark.parametrize("xml", [
    "<modules><module>a</module></modules>", "<packaging>pom</packaging>",
])
def test_reject_unsupported_layout(source, xml):
    add_pom(source, xml)
    with pytest.raises(build.BuildIssue, match="单模块"):
        build.inspect_project(source)


def test_parse_error_does_not_disclose_contents(source):
    (source / "pom.xml").write_text("<project>private-config<")
    with pytest.raises(build.BuildIssue) as exc:
        build.inspect_project(source)
    assert "private-config" not in str(exc.value)


def test_choose_exact_then_compatible_jdk(tmp_path, monkeypatch):
    eight, seventeen, twentyfive = (tmp_path / s for s in ("8", "17", "25"))
    for d in (eight, seventeen, twentyfive):
        d.mkdir()
    monkeypatch.setenv("JAVA_HOME", str(eight))
    monkeypatch.setattr(build.shutil, "which", lambda _: None)
    monkeypatch.setattr(build, "jdk_major", lambda p: int(p.name))
    assert build.choose_jdk(17, [twentyfive, seventeen]) == seventeen.resolve()
    assert build.choose_jdk(17, [twentyfive]) == twentyfive.resolve()
    with pytest.raises(build.BuildIssue, match="17"):
        build.choose_jdk(17, [])


def test_runtime_compiler_mismatch(tmp_path, monkeypatch):
    (tmp_path / "bin").mkdir()
    for tool in ("java", "javac"):
        (tmp_path / "bin" / (tool + build._EXE)).touch()
    versions = iter([b'openjdk version "17.0.1"', b'javac 1.8.0_102'])
    monkeypatch.setattr(build.subprocess, "run",
                        lambda *a, **kw: SimpleNamespace(returncode=0, stdout=next(versions)))
    with pytest.raises(build.BuildIssue, match="不一致"):
        build.jdk_major(tmp_path)


def test_uses_only_fresh_output(source, monkeypatch):
    old = fake_jar(source, "old.jar")
    (source / ".git").mkdir()
    (source / "mvnw.cmd").touch()
    copied = source.parent / "copy" / "project"

    def package(work, jdk, cancel):
        assert work == copied.resolve()
        assert not (work / "target").exists()
        assert not (work / ".git").exists()
        assert not (work / "mvnw.cmd").exists()
        fake_jar(work, "library.jar", boot=False)
        fake_jar(work)

    monkeypatch.setattr(build, "_package", package)
    monkeypatch.setattr(build, "jdk_major", lambda _: 17)
    jar = build.build_project(source, copied.parent, Path("jdk"), lambda _: None, Event())
    assert jar == copied.resolve() / "target" / "orders.jar"
    assert old.exists()
    assert not (source / "target" / "orders.jar").exists()
    fake_jar(copied, "other.jar")
    with pytest.raises(build.BuildIssue, match="唯一"):
        build._artifact(copied)


def test_copy_rejects_links_and_recursive_dest(source, monkeypatch):
    with pytest.raises(build.BuildIssue, match="之外"):
        build._copy(source, source / "dest", Event())
    (source / "link").touch()
    monkeypatch.setattr(build, "_linked", lambda p: p.name == "link")
    with pytest.raises(build.BuildIssue, match="链接"):
        build._copy(source, source.parent / "copy", Event())


def test_maven_invocation_and_environment(tmp_path, monkeypatch):
    home = tmp_path / "Maven & tools"
    (home / "bin").mkdir(parents=True)
    (home / "boot").mkdir()
    (home / "bin" / "m2.conf").touch()
    (home / "boot" / "plexus-classworlds.jar").touch()
    monkeypatch.setattr(build.shutil, "which", lambda _: str(home / "bin" / "mvn.cmd"))
    monkeypatch.setenv("API_KEY", "private")
    monkeypatch.setenv("MAVEN_ARGS", "-DskipTests")
    command = build._maven_command(tmp_path, tmp_path)
    assert command[-2:] == ["--offline", "package"]
    assert not any("mvn.cmd" in arg or "skipTests" in arg for arg in command)
    assert not {"API_KEY", "MAVEN_ARGS"} & build._environment(tmp_path).keys()


def test_cancellation_before_build(source):
    event = Event()
    event.set()
    dest = source.parent / "work"
    with pytest.raises(build.BuildIssue, match="取消"):
        build.build_project(source, dest, Path("java"), print, event)
    assert not dest.exists()
