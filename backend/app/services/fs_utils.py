"""文件系统小工具 — 原子写等。

历史遗留: json_report_store / strategy_cache / kline_sync 等模块里各有一份内联的
同款原子写。新代码统一用本模块的 atomic_write_text, 一处实现一处维护。
"""
from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # 只做类型标注; JSON 原子写的调用方 (preferences/secrets) 不必加载 polars
    import polars as pl


def atomic_write_text(path: Path, text: str, *, mode: int | None = None) -> None:
    """临时文件 + os.replace 原子替换, 避免读侧读到半截 JSON。

    `mode` 在替换*之前*打到临时文件上。凭证类文件如果先落盘再 chmod, 中间有一段
    以默认权限存在的窗口; 先改临时文件就没有这个窗口。Windows 上 chmod 只影响
    只读位, 失败不该让写入失败, 所以吞掉 OSError, 与原调用处的处理一致。
    """
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    if mode is not None:
        try:
            os.chmod(tmp, mode)
        except OSError:
            pass
    os.replace(tmp, path)


def atomic_write_parquet(df: pl.DataFrame, path: Path) -> None:
    """parquet 版原子写: 先写临时文件再替换, 与 repository / kline_sync 的
    `_atomic_write_parquet` 同语义。

    直接 `df.write_parquet(path)` 在进程被 kill (dev.sh 清端口用 kill -9)、断电或
    磁盘写满时会留下半截文件, 之后读侧 `read_parquet` / `scan_parquet` 整条报错。
    临时文件后缀是 `.tmp`, 不匹配 `*.parquet` glob, 不会被视图误读。
    Windows 下目标正被并发读取时由 `replace_with_retry` 短退避穿过。

    临时文件名带 uuid (v0.3.85, 用户 m48936/m48941): 原先固定用 `<name>.parquet.tmp`,
    两个写入方并发写同一张表 (923 上 `market context catchup` 循环与手动刷新/探针
    同时写 `regime_history/part.parquet`) 时, 先完成的一方 `os.replace` 把 tmp 移走,
    另一方随后 `os.replace` 就报 `FileNotFoundError: part.parquet.tmp -> part.parquet`
    —— regime 写入直接失败, 表现成「情绪周期不更新」。带上 uuid 后每个写入方各写
    自己的临时文件, 只有替换阶段互相竞争, 而那已由 replace_with_retry 处理。
    """
    from app.tickflow.repository import replace_with_retry  # 惰性导入, 避免模块级环

    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        df.write_parquet(tmp)
        replace_with_retry(tmp, path)
    except BaseException:
        # 写盘/替换失败时别把临时文件留在数据目录里 (git 与备份扫描都会看到它)
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
