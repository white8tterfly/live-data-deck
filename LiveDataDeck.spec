# -*- mode: python ; coding: utf-8 -*-
"""直播数据舱绿色版打包配置（PyInstaller onedir）。

打包：pyinstaller LiveDataDeck.spec --noconfirm
产物：dist/LiveDataDeck/LiveDataDeck.exe（web 资源在 _internal/web，只读）
      config/ 与 data/ 首次运行时自动创建在 exe 同级目录。
打包 web/ 播放器与 fonts/ 内置字体，不含本机 config/settings.json（含凭证）。
"""
from PyInstaller.utils.hooks import collect_submodules

# uvicorn 有些子模块是按字符串动态导入的，收集起来免得运行时缺模块报错
hidden = [
    "uvicorn.lifespan.on",
    "uvicorn.lifespan.off",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets.websockets_impl",
    "uvicorn.protocols.websockets.auto",
    "anyio._backends._asyncio",
]
hidden += collect_submodules("uvicorn.lifespan")
# WOFF2 解码和布局表子集存在按需导入，冻结版显式收集，避免字体回退。
hidden += ["brotli"]
hidden += collect_submodules("fontTools.subset")
# pypinyin 的拼音表与短语词典是独立子模块，按需导入，需显式收集；
# __pyinstaller 是构建期钩子，收进运行包会连带引入 PyInstaller、setuptools 和 pywin32
hidden += [
    name for name in collect_submodules("pypinyin")
    if not name.startswith("pypinyin.__pyinstaller")
]

# 用不到的绘图/科学计算等大包直接排除，缩体积。
# setuptools/pkg_resources 只服务于打包期与旧式插件发现，应用运行路径不使用；
# 排除后也会断开 pkg_resources._vendor.appdirs 引入的 pywin32/MFC 链。
excludes = [
    "tkinter", "matplotlib", "numpy", "pandas", "pytest",
    "setuptools", "pkg_resources", "distutils",
]

a = Analysis(
    ["run.py"],
    pathex=[],
    binaries=[],
    datas=[("web", "web"), ("fonts", "fonts")],
    hiddenimports=hidden,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="LiveDataDeck",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    # 任务栏 / 通知区域 / 资源管理器共用这一份品牌图标，托盘按资源 ID 1 取用小尺寸
    icon="packaging/icon.ico",
    # 版本资源：打包进 exe 的产品名/版本/版权，版本号由 build_portable.ps1 按 -Version 覆写
    version="packaging/version_info.txt",
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="LiveDataDeck",
)
