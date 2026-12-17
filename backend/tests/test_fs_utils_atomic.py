# -*- coding: utf-8 -*-
"""atomic_write_parquet 并发安全回归: 同一目标多写入方不得互相破坏 (v0.3.85)。"""
from __future__ import annotations

import threading
from pathlib import Path

import polars as pl

from app.services.fs_utils import atomic_write_parquet


def _df(tag: int) -> pl.DataFrame:
    return pl.DataFrame({"a": [tag] * 10, "b": [float(tag)] * 10})


def test_concurrent_writers_leave_valid_file(tmp_path: Path) -> None:
    """4 个线程同时原子写同一路径, 全部成功且最终文件可读、无残留 tmp。"""
    target = tmp_path / "part.parquet"
    errors: list[BaseException] = []

    def worker(tag: int) -> None:
        for _ in range(12):
            try:
                atomic_write_parquet(_df(tag), target)
            except BaseException as e:  # noqa: BLE001
                errors.append(e)
                return

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == [], errors
    out = pl.read_parquet(target)
    assert out.height == 10
    # 只应剩下目标文件本身, 不留下临时文件
    leftovers = [p.name for p in tmp_path.iterdir() if p.name != "part.parquet"]
    assert leftovers == [], leftovers


def test_tmp_name_is_not_globbed_as_parquet(tmp_path: Path) -> None:
    """临时文件后缀是 .tmp, 不匹配 *.parquet, 不会被数据视图误读。"""
    target = tmp_path / "date=2026-11-27" / "part.parquet"
    target.parent.mkdir(parents=True)
    atomic_write_parquet(_df(1), target)
    assert sorted(p.name for p in target.parent.glob("*.parquet")) == ["part.parquet"]


def test_failed_write_does_not_leave_tmp(tmp_path: Path, monkeypatch) -> None:
    """写盘抛错时临时文件要清掉, 不能留在数据目录里。"""
    target = tmp_path / "part.parquet"

    def boom(self, path, *a, **kw):  # noqa: ANN001, ARG001
        Path(path).write_bytes(b"half")
        raise OSError("disk full")

    monkeypatch.setattr(pl.DataFrame, "write_parquet", boom, raising=True)
    try:
        atomic_write_parquet(_df(1), target)
    except OSError:
        pass
    else:  # pragma: no cover
        raise AssertionError("应当抛出 OSError")
    assert [p.name for p in tmp_path.iterdir()] == []
