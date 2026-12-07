#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""功能 A（转录 · 第 1 段）：小宇宙直链 / 阿里云临时 OSS -> ASR(paraformer-v2) -> raw JSON。

核心流程：
    - 优先读取 state/audio_urls.json 中记录的小宇宙 og:audio 直链，直接提交给
      阿里云 paraformer-v2 转录（零上传等待，不再依赖 GitHub Release）。
    - 若无直链（如本地已有 resources/<前缀>/*.m4a）或直链转录失败，自动回退为
      ffmpeg 16kHz 单声道 mp3 -> DashScope 临时 OSS（oss://，几秒完成）-> ASR。
    - 输出文件名前缀从 base 派生，绝不硬编码任何播客名。
输出：out/<前缀>/<base>_Transcription.raw.json
"""

import json
import subprocess
import time
from pathlib import Path
from urllib.parse import urlparse

from src.utils import (
    OUT_DIR, load_dotenv, resource_targets, series_out_dir, series_resources_dir,
    atomic_write_text, parse_base,
)
from src.audio_io import prepare_oss_audio
from src.download import load_audio_urls, save_audio_urls

MODELS = ["paraformer-v2", "paraformer-8k-v2", "paraformer-realtime-v2"]
HOSTS = [
    ("ws", "llm-tvey7rva6yydj3qy.cn-beijing.maas.aliyuncs.com"),
    ("std", "dashscope.aliyuncs.com"),
]
DEFAULT_CONCURRENCY = 3
POLL_INTERVAL_SEC = 15
TASK_TIMEOUT_SEC = 7200

# ASR 提交熔断保护（防止外部看护/定时脚本在失败时无限循环重提导致高额计费）
ASR_MAX_PER_EPISODE_24H = 3
ASR_MAX_GLOBAL_1H = 15
ASR_EPISODE_WINDOW_SEC = 86400
ASR_GLOBAL_WINDOW_SEC = 3600

STATE_DIR = Path(__file__).resolve().parent.parent / "state"
ASR_TASKS_FILE = STATE_DIR / "asr_tasks.json"
ASR_GUARD_FILE = STATE_DIR / "asr_guard.json"


def _resolve_hosts(env: dict) -> list:
    """优先使用 .env 的 AUDIO_DASHSCOPE_URL，再回退到内置 HOSTS（去重）。"""
    out = []
    custom = (env.get("AUDIO_DASHSCOPE_URL") or "").strip()
    if custom:
        parsed = urlparse(custom if "://" in custom else "https://" + custom)
        if parsed.netloc:
            out.append(("env", parsed.netloc))
    for name, host in HOSTS:
        if all(h != host for _, h in out):
            out.append((name, host))
    return out


def _load_pending() -> dict:
    """读取 pending ASR 任务（base -> {task_id, host, model}）。"""
    try:
        data = json.loads(ASR_TASKS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_pending(pending: dict) -> None:
    atomic_write_text(
        ASR_TASKS_FILE,
        json.dumps(pending, ensure_ascii=False, indent=2),
    )


def _load_guard_history(now: float = None) -> list:
    """读取 state/asr_guard.json 并过滤掉超过窗口期的旧记录。"""
    now = time.time() if now is None else now
    keep_sec = max(ASR_EPISODE_WINDOW_SEC, ASR_GLOBAL_WINDOW_SEC)
    try:
        data = json.loads(ASR_GUARD_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            return []
        return [
            r for r in data
            if isinstance(r, dict)
            and isinstance(r.get("ts"), (int, float))
            and (now - r["ts"]) < keep_sec
        ]
    except Exception:
        return []


def _save_guard_history(history: list, now: float = None) -> None:
    now = time.time() if now is None else now
    keep_sec = max(ASR_EPISODE_WINDOW_SEC, ASR_GLOBAL_WINDOW_SEC)
    pruned = [r for r in history if (now - r["ts"]) < keep_sec]
    atomic_write_text(
        ASR_GUARD_FILE,
        json.dumps(pruned, ensure_ascii=False, indent=2),
    )


def _record_asr_submit(history: list, base: str, model: str,
                       source: str, task_id: str, now: float = None) -> None:
    """每次成功提交 ASR 拿到 task_id 后立即原子记账，防止进程中断漏计。"""
    ts = time.time() if now is None else now
    history.append({
        "ts": round(ts, 3),
        "base": base,
        "model": model,
        "source": source,
        "task_id": task_id,
    })
    _save_guard_history(history, now=ts)


def _check_asr_guard(history: list, base: str, max_per_ep: int,
                     max_global: int, now: float = None):
    """检查本次提交是否触发熔断，返回 (code, msg)。code: None / 'episode' / 'global'。"""
    now = time.time() if now is None else now
    ep_cnt = sum(
        1 for r in history
        if r.get("base") == base and (now - r["ts"]) < ASR_EPISODE_WINDOW_SEC
    )
    if ep_cnt >= max_per_ep:
        return (
            "episode",
            f"24 小时内已提交 {ep_cnt}/{max_per_ep} 次，触发单集熔断"
            f"（防重复计费；如需人工强制重跑请加 --ignore-asr-limit）",
        )
    glob_cnt = sum(1 for r in history if (now - r["ts"]) < ASR_GLOBAL_WINDOW_SEC)
    if glob_cnt >= max_global:
        return (
            "global",
            f"过去 1 小时全库已累计提交 {glob_cnt}/{max_global} 次，触发全局熔断"
            f"（防异常循环；如需人工强制放行请加 --ignore-asr-limit）",
        )
    return None, ""


def get_asr_guard_stats(now: float = None):
    """返回 (过去 1 小时提交次数, 过去 24 小时提交次数)，供 status 展示。"""
    now = time.time() if now is None else now
    history = _load_guard_history(now=now)
    c1h = sum(1 for r in history if (now - r["ts"]) < ASR_GLOBAL_WINDOW_SEC)
    c24h = sum(1 for r in history if (now - r["ts"]) < ASR_EPISODE_WINDOW_SEC)
    return c1h, c24h


def _write_raw(data, prefix, vol, base):
    """补元数据并原子写 raw JSON，返回路径。"""
    data["episode"] = f"Vol.{vol}"
    data["source"] = f"{base}.m4a"
    data["podcast"] = prefix
    raw_path = _raw_path(base)
    atomic_write_text(
        raw_path,
        json.dumps(data, ensure_ascii=False, indent=2),
    )
    return raw_path


def _raw_path(base: str) -> Path:
    return series_out_dir(base) / (base + "_Transcription.raw.json")


def _raw_ready(base: str) -> bool:
    p = _raw_path(base)
    return p.exists() and p.stat().st_size > 20


def _submit_one(api_key, file_url, model, hosts=None):
    """提交单个 (model, host) 尝试，返回 (task_id, host) 或 (None, None)。"""
    body = {
        "model": model,
        "input": {"file_urls": [file_url]},
        "parameters": {
            "channel_id": [0],
            "language_hints": ["zh", "en"],
            "diarization_enabled": True,
        },
    }
    is_oss = str(file_url).startswith("oss://")
    for _ht, host in (hosts or HOSTS):
        try:
            cmd = [
                "curl", "-s", "-L", "--max-time", "30",
                "-H", "Content-Type: application/json",
                "-H", f"Authorization: Bearer {api_key}",
                "-H", "X-DashScope-Async: enable",
            ]
            if is_oss:
                cmd += ["-H", "X-DashScope-OssResourceResolve: enable"]
            cmd += [
                "-d", json.dumps(body),
                f"https://{host}/api/v1/services/audio/asr/transcription",
            ]
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            try:
                resp = json.loads(r.stdout)
            except Exception:
                continue
            if "output" in resp and "task_id" in resp["output"]:
                return resp["output"]["task_id"], host
        except Exception:
            continue
    return None, None


def _submit_via_oss(api_key, m4a: Path, base: str, vol: str, cand_models, hosts, verbose=True):
    """回退通道：本地 m4a 转码 mp3 -> 上传阿里云临时 OSS -> 提交 ASR。"""
    if not m4a.exists():
        if verbose:
            print(f"Vol.{vol}: 本地资源缺失 {m4a.name}，无法走阿里云临时 OSS 回退")
        return None, None, None
    for _ht, host in hosts:
        for m in cand_models:
            try:
                if verbose:
                    print(f"Vol.{vol}: 转码并上传到阿里云临时 OSS (model={m}, host={host}) ...")
                oss_url = prepare_oss_audio(m4a, api_key=api_key, host=host, model=m, base=base)
            except Exception as e:
                if verbose:
                    print(f"Vol.{vol}: 阿里云临时 OSS 上传失败 ({m}@{host}): {e}")
                continue
            task_id, used_host = _submit_one(api_key, oss_url, m, hosts=[("oss", host)])
            if task_id:
                return task_id, used_host, m
    return None, None, None


def _fetch_transcription_json(url: str, attempts: int = 3):
    """下载转写结果 JSON（带瞬时错误重试），失败返回 None。"""
    for att in range(1, attempts + 1):
        try:
            r = subprocess.run(
                ["curl", "-fsSL", "--max-time", "60", url],
                capture_output=True, text=True, timeout=90,
            )
            if r.returncode != 0:
                raise RuntimeError((r.stderr or f"curl exit {r.returncode}").strip()[:160])
            return json.loads(r.stdout)
        except Exception as e:
            if att < attempts:
                time.sleep(2 * att)
            else:
                print(f"    [WARN] 拉取转写结果失败（下轮重试）: {e}")
    return None


def _query_task(api_key, task_id, host):
    """单次非阻塞查询任务状态，返回 (status, data)。

    status: SUCCEEDED / FAILED / RUNNING（瞬时网络或下载异常返回 RUNNING，不打崩批处理）。
    """
    try:
        r = subprocess.run(
            ["curl", "-s", "-L", "--max-time", "30",
             "-H", f"Authorization: Bearer {api_key}",
             f"https://{host}/api/v1/tasks/{task_id}"],
            capture_output=True, text=True, timeout=60,
        )
        resp = json.loads(r.stdout)
    except Exception:
        return "RUNNING", None

    st = resp.get("output", {}).get("task_status", "?")
    if st == "SUCCEEDED":
        results = resp["output"].get("results", [])
        succ = [x for x in results if x.get("subtask_status") == "SUCCEEDED"]
        if not succ:
            print(f"    [WARN] 任务成功但无成功子结果: {json.dumps(resp.get('output', {}), ensure_ascii=False)[:400]}")
            return "FAILED", None
        data = _fetch_transcription_json(succ[0]["transcription_url"])
        if data is None:
            return "RUNNING", None
        return "SUCCEEDED", data
    if st in ("FAILED", "CANCELED"):
        print(f"    [ASR 任务 {st}] 详情: {json.dumps(resp.get('output', {}), ensure_ascii=False)[:600]}")
        return "FAILED", None
    return "RUNNING", None


def _poll_one(api_key, task_id, host, timeout_sec=TASK_TIMEOUT_SEC):
    """轮询单任务，返回 (data, status)。status: SUCCEEDED / FAILED / TIMEOUT。"""
    start = time.time()
    while (time.time() - start) < timeout_sec:
        time.sleep(POLL_INTERVAL_SEC)
        status, data = _query_task(api_key, task_id, host)
        if status == "SUCCEEDED":
            return data, "SUCCEEDED"
        if status == "FAILED":
            return None, "FAILED"
    return None, "TIMEOUT"


def stage_transcribe(bases=None, vols=None, verbose=True, ignore_asr_limit=False):
    env = load_dotenv()
    api_key = env.get("AUDIO_API_KEY")
    if not api_key:
        print("[ERROR] 缺少 AUDIO_API_KEY")
        return 1
    model = env.get("AUDIO_MODEL", "paraformer-v2")
    hosts = _resolve_hosts(env)
    try:
        max_concurrent = max(1, int(env.get("ASR_CONCURRENCY") or DEFAULT_CONCURRENCY))
    except ValueError:
        max_concurrent = DEFAULT_CONCURRENCY
    try:
        max_per_ep = max(1, int(env.get("ASR_MAX_PER_EPISODE_24H") or ASR_MAX_PER_EPISODE_24H))
    except ValueError:
        max_per_ep = ASR_MAX_PER_EPISODE_24H
    try:
        max_global = max(1, int(env.get("ASR_MAX_GLOBAL_1H") or ASR_MAX_GLOBAL_1H))
    except ValueError:
        max_global = ASR_MAX_GLOBAL_1H

    guard_history = _load_guard_history()

    # 清理已落盘完成但残留在 state/asr_tasks.json 与 state/audio_urls.json 的历史条目
    pending = _load_pending()
    stale = [b for b in list(pending) if _raw_ready(b)]
    if stale:
        for b in stale:
            pending.pop(b, None)
        _save_pending(pending)

    audio_urls = load_audio_urls()
    stale_urls = [b for b in list(audio_urls) if _raw_ready(b)]
    if stale_urls:
        for b in stale_urls:
            audio_urls.pop(b, None)
        save_audio_urls(audio_urls)

    res_targets = resource_targets()
    if bases is not None:
        want = set(bases)
        # 与默认分支一致：已转录（raw 存在）的集跳过，满足「已转录不再转录」
        targets = [(p, v, b) for (p, v, b) in res_targets
                   if b in want and not _raw_ready(b)]
        seen = {b for (_, _, b) in targets}
        # 若仅有直链缓存而无本地 m4a，也允许直接通过直链转录
        for b in sorted(want - seen):
            if not _raw_ready(b) and (b in audio_urls or b in pending):
                p, v = parse_base(b)
                targets.append((p, v, b))
    elif vols is None:
        targets = [(p, v, b) for (p, v, b) in res_targets
                   if not _raw_ready(b)]
    else:
        want = {str(x) for x in vols}
        # 与默认分支一致：已转录（raw 存在）的集跳过，避免 --vol 重复提交 ASR
        targets = [(p, v, b) for (p, v, b) in res_targets
                   if v in want and not _raw_ready(b)]

    if not targets:
        if verbose:
            print("无待转录 episode（已全部完成或不在 resources/ 中）")
        return 0

    cand_models = []
    for m in (model,) + tuple(MODELS):
        if m and m not in cand_models:
            cand_models.append(m)

    # 已有 pending 任务的集优先续跑，避免重复等待新上传
    targets.sort(key=lambda t: (0 if t[2] in pending else 1, t[2]))
    resumed = [b for (_, _, b) in targets if b in pending]
    if verbose and resumed:
        print(f"发现 {len(resumed)} 个未完成的 ASR 任务，将直接续跑: {', '.join(resumed)}")
    if verbose:
        print(f"待转录 {len(targets)} 个 episode（最大并发 {max_concurrent}）...")

    queue = list(targets)
    active = {}  # base -> {prefix, vol, task_id, host, source, started_at, last_polled_at}
    direct_failed = set()
    done, failed = 0, 0

    while queue or active:
        # 1. 填满并发槽位（续跑已有任务 / 优先直链提交 / 失败或无直链走阿里云临时 OSS）
        while queue and len(active) < max_concurrent:
            prefix, vol, base = queue.pop(0)
            m4a = series_resources_dir(base) / (base + ".m4a")
            pend = pending.get(base)
            if pend:
                task_id, host = pend["task_id"], pend["host"]
                source = pend.get("source", "oss")
                if verbose:
                    print(f"Vol.{vol}: 续跑已有任务 task_id={task_id} host={host} ({source})")
                active[base] = {
                    "prefix": prefix, "vol": vol,
                    "task_id": task_id, "host": host, "source": source,
                    "started_at": time.time(), "last_polled_at": 0.0,
                }
                continue

            # 提交前先过熔断器（续跑已有 task_id 不计入新提交，不受熔断拦截）
            if not ignore_asr_limit:
                guard_code, guard_msg = _check_asr_guard(
                    guard_history, base, max_per_ep, max_global
                )
                if guard_code == "episode":
                    if verbose:
                        print(f"[ASR 熔断] Vol.{vol}: {guard_msg}")
                    failed += 1
                    continue
                if guard_code == "global":
                    if verbose:
                        print(f"[ASR 全局熔断] Vol.{vol}: {guard_msg}")
                    failed += 1 + len(queue)
                    queue.clear()
                    break

            task_id, host, used_model, source = None, None, None, None
            direct_url = None if base in direct_failed else audio_urls.get(base)
            if direct_url:
                if verbose:
                    print(f"Vol.{vol}: 使用小宇宙直链直接提交 ASR ...")
                for m in cand_models:
                    task_id, host = _submit_one(api_key, direct_url, m, hosts=hosts)
                    if task_id:
                        used_model = m
                        source = "direct"
                        if verbose:
                            print(f"Vol.{vol}: 直链提交成功 task_id={task_id} model={m} host={host}")
                        break
                if not task_id:
                    direct_failed.add(base)
                    if verbose:
                        print(f"Vol.{vol}: 直链提交失败，自动回退阿里云临时 OSS ...")

            if not task_id:
                task_id, host, used_model = _submit_via_oss(
                    api_key, m4a, base, vol, cand_models, hosts, verbose=verbose
                )
                if task_id:
                    source = "oss"
                    if verbose:
                        print(f"Vol.{vol}: OSS 提交成功 task_id={task_id} model={used_model} host={host}")

            if not task_id:
                if verbose:
                    print(f"Vol.{vol}: 提交失败")
                failed += 1
                continue

            # 提交成功后立即原子记账 + 落盘 pending（进程被杀也能统计与续跑）
            _record_asr_submit(guard_history, base, used_model, source, task_id)
            pending[base] = {
                "task_id": task_id, "host": host,
                "model": used_model, "source": source,
            }
            _save_pending(pending)
            now = time.time()
            active[base] = {
                "prefix": prefix, "vol": vol,
                "task_id": task_id, "host": host, "source": source,
                "started_at": now, "last_polled_at": now,
            }

        if not active:
            break

        # 2. 按每任务最小轮询间隔 sleep，避免空转或提前高频请求
        now = time.time()
        wait = min(
            max(0.0, POLL_INTERVAL_SEC - (now - info["last_polled_at"]))
            for info in active.values()
        )
        if wait > 0:
            time.sleep(wait)

        now = time.time()
        for base in list(active):
            info = active[base]
            vol = info["vol"]
            if (now - info["started_at"]) >= TASK_TIMEOUT_SEC:
                # 任务仍在远端跑，保留 pending，下次 sync 自动续上
                if verbose:
                    print(f"Vol.{vol}: 轮询超时，任务仍在远端执行，已保留 task_id 供下次续跑")
                active.pop(base, None)
                failed += 1
                continue

            if info["last_polled_at"] > 0 and (now - info["last_polled_at"]) < (POLL_INTERVAL_SEC - 0.1):
                continue

            info["last_polled_at"] = time.time()
            status, data = _query_task(api_key, info["task_id"], info["host"])
            if status == "RUNNING":
                continue
            if status == "FAILED" or data is None:
                pending.pop(base, None)
                _save_pending(pending)
                active.pop(base, None)
                if info.get("source") == "direct" and base not in direct_failed:
                    direct_failed.add(base)
                    if base in audio_urls:
                        audio_urls.pop(base, None)
                        save_audio_urls(audio_urls)
                    m4a = series_resources_dir(base) / (base + ".m4a")
                    if m4a.exists():
                        if verbose:
                            print(f"Vol.{vol}: 直链转录失败，自动回退本地转码 + 阿里云临时 OSS 重试 ...")
                        queue.insert(0, (info["prefix"], vol, base))
                        continue
                if verbose:
                    print(f"Vol.{vol}: 任务失败，已清除 pending 记录")
                failed += 1
                continue

            raw_path = _write_raw(data, info["prefix"], vol, base)
            pending.pop(base, None)
            _save_pending(pending)
            if base in audio_urls:
                audio_urls.pop(base, None)
                save_audio_urls(audio_urls)
            active.pop(base, None)
            if verbose:
                n = sum(len(t.get("sentences") or [])
                        for t in (data.get("transcripts") or []))
                print(f"Vol.{vol}: 转录完成 {n} 句 -> {raw_path.name}")
            done += 1

    if verbose:
        print(f"\n转录阶段完成: 成功 {done} / 失败 {failed} / 共计 {len(targets)}")
    return 0 if failed == 0 else 1
