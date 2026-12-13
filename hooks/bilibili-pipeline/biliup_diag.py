#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
biliup 上传子进程诊断包装器
===========================
替换 biliup.plugins.biliuprs.stream_gears_upload，在上传失败时把完整异常
（类型、repr、属性、traceback）通过管道传回主进程，避免 biliup 默认的
RuntimeError: Unknown Error 丢失关键信息。

用 multiprocessing spawn 时，进程目标按函数的 __module__ + __qualname__
反序列化，因此本模块必须能被子进程 import（父进程会插入 scripts 目录到 sys.path）。
"""

import traceback


def stream_gears_upload(ex_conn, lines, *args, **kwargs):
    try:
        import stream_gears

        if lines == "bda":
            kwargs["line"] = stream_gears.UploadLine.Bda
        elif lines == "bda2":
            kwargs["line"] = stream_gears.UploadLine.Bda2
        elif lines == "tx":
            kwargs["line"] = stream_gears.UploadLine.Tx
        elif lines == "txa":
            kwargs["line"] = stream_gears.UploadLine.Txa
        elif lines == "bldsa":
            kwargs["line"] = stream_gears.UploadLine.Bldsa

        stream_gears.upload(*args, **kwargs)
    except BaseException as exc:
        detail = (
            f"{type(exc).__name__}: {exc!r}\n"
            f"line={kwargs.get('line')} args={args} kwargs_keys={sorted(kwargs)}\n"
            f"attrs={getattr(exc, '__dict__', {})}\n"
            f"traceback:\n{''.join(traceback.format_exc())}"
        )
        try:
            ex_conn.send(detail)
        except Exception:
            pass
