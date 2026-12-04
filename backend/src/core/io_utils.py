"""统一的文件原子落盘工具（PATCH v4.59 第二轮整理）。

流水线里「写一半被打断 → 下游把半截文件当成完整产物」是最难查的一类静默故障：
``script.json`` / ``vision.json`` / ``panels.json`` / 音频缓存索引都吃过这个亏，
于是各处各写了一份「临时文件 + ``os.replace``」的实现（server / s5 / s7 / s2 …），
命名、编码、是否 fsync 各不相同。本模块把它们收敛成两个函数：

* :func:`write_text_atomic` —— 任意文本（含 JSON 序列化后的文本）；
* :func:`write_json_atomic` —— JSON 数据，默认 ``indent=2`` 且不转义中文。

实现要点（与原各处实现等价，只补了两处稳健性）：

1. 临时文件与目标**同目录**，保证 ``os.replace`` 是同一文件系统内的原子改名；
2. 写入后 ``flush`` + ``fsync``，避免掉电时目标文件出现零长度；
3. 异常时清理残余临时文件，不留垃圾；
4. 临时文件名加随机后缀，同一进程内并发写同一目标不会互相踩踏。

注意：本模块只负责「写文件」，不做序列化策略决策——调用方传什么就写什么。
"""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Any

__all__ = ["write_text_atomic", "write_json_atomic"]


def _temp_path_for(target: Path) -> Path:
    """同目录临时路径：``.<name>.<8位随机>.tmp``。"""
    return target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")


def write_text_atomic(path: Path | str, content: str, encoding: str = "utf-8") -> Path:
    """把 ``content`` 原子写入 ``path``，返回目标路径。

    失败时抛出原异常，并尽力删除本次创建的临时文件。
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = _temp_path_for(target)
    try:
        with open(tmp_path, "w", encoding=encoding) as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:  # pragma: no cover - 清理失败不掩盖原始异常
            pass
        raise
    return target


def write_json_atomic(
    path: Path | str,
    data: Any,
    indent: int | None = 2,
    *,
    ensure_ascii: bool = False,
    newline: bool = False,
) -> Path:
    """把 ``data`` 序列化为 JSON 后原子写入 ``path``。

    ``newline=True`` 时在结尾补一个换行（少数清单文件历史上带尾换行）。
    """
    text = json.dumps(data, ensure_ascii=ensure_ascii, indent=indent)
    if newline:
        text += "\n"
    return write_text_atomic(path, text)
