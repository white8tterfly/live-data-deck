#!/usr/bin/env python3
"""构建 Linux x64 通用源码发布包并打印 SHA256。

可在 Windows 或 Linux 上运行；包内不带虚拟环境，用户首次部署按 README 安装
requirements.txt。升级只替换白名单中的程序文件，不触碰 config/data/.venv。
"""
from __future__ import annotations

import hashlib
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VERSION_FILE = ROOT / "recorder" / "__init__.py"
TOP_DIRS = ("recorder", "server", "web", "fonts")
TOP_FILES = (
    "run.py", "requirements.txt", "LICENSE", "NOTICE", "README.md",
    "CHANGELOG.md",
)


def version() -> str:
    """读取唯一版本常量，避免打包脚本维护第二份版本号。"""
    for line in VERSION_FILE.read_text(encoding="utf-8").splitlines():
        if line.startswith("__version__"):
            return line.split("=", 1)[1].strip().strip("'\"")
    raise SystemExit("recorder/__init__.py 缺少 __version__")


def allowed_file(path: Path) -> bool:
    """排除缓存、本机配置、测试残留和构建产物。"""
    parts = path.parts
    if any(part in {"__pycache__", ".pytest_cache", ".git", ".venv", "node_modules"}
           for part in parts):
        return False
    if path.suffix in {".pyc", ".pyo", ".log", ".tmp"}:
        return False
    return True


def build() -> tuple[Path, str]:
    """生成 zip 与同名 .sha256，返回 (zip 路径, 小写哈希)。"""
    ver = version()
    dist = ROOT / "dist"
    dist.mkdir(exist_ok=True)
    name = f"LiveDataDeck-{ver}-linux-x64"
    archive = dist / f"{name}.zip"
    files: list[Path] = []
    for folder in TOP_DIRS:
        base = ROOT / folder
        if not base.is_dir():
            raise SystemExit(f"缺少运行目录：{folder}")
        files.extend(p for p in base.rglob("*") if p.is_file() and allowed_file(p.relative_to(ROOT)))
    for filename in TOP_FILES:
        path = ROOT / filename
        if path.is_file():
            files.append(path)
    installer = ROOT / "packaging" / "install_linux_systemd.py"
    if installer.is_file():
        files.append(installer)

    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED,
                         compresslevel=6) as zf:
        for path in sorted(set(files)):
            arc = Path(name) / path.relative_to(ROOT)
            zf.write(path, arc.as_posix())
        # 受管目录标记不含本机信息；自动升级据此拒绝覆盖 Git / 手工源码目录。
        zf.writestr(f"{name}/.ldd-managed-install",
                     "Live Data Deck official Linux source package\n")

    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    archive.with_suffix(".zip.sha256").write_text(
        f"{digest}  {archive.name}\n", encoding="utf-8")
    return archive, digest


if __name__ == "__main__":
    package, sha = build()
    print(f"已生成：{package}")
    print(f"SHA256：{sha.upper()}")
