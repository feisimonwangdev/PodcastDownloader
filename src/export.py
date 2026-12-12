#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""下游导出：仅同步 out/<系列>/*_segments.json 到目标目录（如 ../AutoSocial/out）。

配置方式（按优先级）：
    1. 函数参数 dest_dir / CLI --export-dir
    2. 环境变量 SEGMENTS_EXPORT_DIR
    3. 项目根目录 .env 中的 SEGMENTS_EXPORT_DIR

设计约束：
    - 只同步 *_segments.json，不复制 *_Transcription.raw.json 与 *_Transcript.txt；
    - 保留 <系列> 子目录结构（不硬编码播客名）；
    - 按文件内容幂等跳过已最新文件，写入采用同目录临时文件原子替换。
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from src.utils import OUT_DIR, PROJECT_ROOT, load_dotenv, parse_base

_SEG_SUFFIX = "_segments.json"


def resolve_export_dir(dest_dir: str | Path | None = None) -> Path | None:
    """解析 SEGMENTS_EXPORT_DIR；未配置时返回 None。"""
    raw = dest_dir
    if raw is None or str(raw).strip() == "":
        raw = os.environ.get("SEGMENTS_EXPORT_DIR")
    if raw is None or str(raw).strip() == "":
        raw = load_dotenv().get("SEGMENTS_EXPORT_DIR", "")
    text = str(raw).strip() if raw is not None else ""
    if not text:
        return None
    p = Path(text).expanduser()
    if not p.is_absolute():
        p = PROJECT_ROOT / p
    return p.resolve()


def _base_from_seg(seg_path: Path) -> str:
    name = seg_path.name
    return name[:-len(_SEG_SUFFIX)] if name.endswith(_SEG_SUFFIX) else seg_path.stem


def _files_identical(src: Path, dst: Path) -> bool:
    if not dst.exists():
        return False
    try:
        if src.stat().st_size != dst.stat().st_size:
            return False
        return src.read_bytes() == dst.read_bytes()
    except OSError:
        return False


def _atomic_copy(src: Path, dst: Path) -> None:
    """原子复制到目标路径（同目录临时文件 + replace），避免下游读到半截 JSON。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.{os.getpid()}.tmp")
    try:
        shutil.copy2(src, tmp)
        tmp.replace(dst)
    except BaseException:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        raise


def stage_export(bases=None, vols=None, dest_dir=None, verbose: bool = True,
                 stats_out: dict | None = None) -> int:
    """将 out/<系列>/*_segments.json 同步到 SEGMENTS_EXPORT_DIR/<系列>/。

    返回失败数量（0 表示全部成功或已跳过）。
    """
    stats = {"copied": 0, "skipped": 0, "failed": 0, "dest": ""}

    def _finish(rc: int) -> int:
        if stats_out is not None:
            stats_out.update(stats)
        return rc

    target = resolve_export_dir(dest_dir)
    if target is None:
        if verbose:
            print("[export] 未配置 SEGMENTS_EXPORT_DIR，跳过同步。")
        return _finish(0)

    stats["dest"] = str(target)
    if target == OUT_DIR.resolve():
        if verbose:
            print(f"[export] [WARN] SEGMENTS_EXPORT_DIR 与本地 out/ 相同，跳过：{target}")
        return _finish(0)

    if not target.exists() and not target.parent.exists():
        if verbose:
            print(f"[export] [WARN] 目标父目录不存在，跳过同步：{target}")
        stats["failed"] = 1
        return _finish(1)

    segs = sorted(OUT_DIR.glob(f"*/*{_SEG_SUFFIX}"))
    if bases is not None:
        want = set(bases)
        segs = [s for s in segs if _base_from_seg(s) in want]
    elif vols is not None:
        want = {str(v) for v in vols}
        segs = [s for s in segs if parse_base(_base_from_seg(s))[1] in want]

    if not segs:
        if verbose:
            print(f"[export] 无待同步的 *_segments.json（目标：{target}）。")
        return _finish(0)

    target.mkdir(parents=True, exist_ok=True)
    for src in segs:
        try:
            if src.stat().st_size <= 50:
                continue
            rel = src.relative_to(OUT_DIR)
            dst = target / rel
            if _files_identical(src, dst):
                stats["skipped"] += 1
                continue
            _atomic_copy(src, dst)
            stats["copied"] += 1
            if verbose:
                print(f"  [export] -> {rel}")
        except Exception as e:
            stats["failed"] += 1
            if verbose:
                print(f"  [export] [ERROR] {src.name}: {e}")

    if verbose:
        print(
            f"[export] 完成 -> {target} "
            f"（同步 {stats['copied']} / 已最新 {stats['skipped']} / 失败 {stats['failed']}）"
        )
    return _finish(stats["failed"])
