"""Codex 登录态的模型目录：账号里有什么模型就列什么（新模型自动出现，下架的自动消失）。

数据来源是 Codex 自己缓存的 models_cache.json（Codex 运行时会更新它）；「刷新」会启动一次
`codex app-server` 只问模型列表（不调模型、不扣额度）。模型在下拉框里的名字沿用原来的写法：
gpt-6.1-sol → Codex-6.1-Sol，所以以前选过的 Codex-6.1-Sol 等照样认得。

目录三种状态：读到了且有模型 / 读到了但明确是空的 / 读不到（没有、坏了）。读不到时用上一份
可信目录（内存里的，或存在 data/ 里的副本），不把「暂时读不到」当成「模型都下架了」。
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import time
from pathlib import Path

# 本模块补进 MODELS 的条目：名字 → 补进去的那个 dict 对象（只认对象本身，同名的别的线路不动）
_OWNED: dict[str, dict] = {}
_TRUSTED: list[dict] | None = None  # 上一份读到的可信目录（可能是空列表）
_LIST_META: dict | None = None
_LAST_FAILURE = False
_CACHE_AT = 0
CATALOG_TTL = 86400
MAX_CATALOG_ITEMS = 2000
MAX_CATALOG_PAGES = 20


def _cache_paths() -> list[Path]:
    import ai_providers
    return [Path(ai_providers._CODEX_HOME) / "models_cache.json",
            Path(ai_providers._CODEX_CHAT_HOME) / "models_cache.json"]


def _trusted_copy_path() -> Path:
    from config import DATA_DIR
    return Path(DATA_DIR) / "codex_models_catalog.json"


def _parse(data) -> list[dict] | None:
    """校验并整理目录。结构或字段类型不对就整份当作「读不到」（返回 None），用上一份可信的；
    只有结构完全正确的空列表才算「明确是空的」。隐藏的模型合法但不列出。
    同时认 Codex 缓存的格式（slug / display_name / input_modalities）和本模块副本的格式（id / name / vision）。"""
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, list):
        return None
    result = []
    for item in models:
        if not isinstance(item, dict):
            return None
        slug = item.get("slug", item.get("id"))
        if not isinstance(slug, str) or not slug.strip():
            return None
        name = item.get("display_name", item.get("name", slug))
        modalities = item.get("input_modalities", [])
        vision = item.get("vision", False)
        visibility = item.get("visibility", "list")
        if (not isinstance(name, str) or not isinstance(visibility, str) or not isinstance(vision, bool)
                or not isinstance(modalities, list) or not all(isinstance(m, str) for m in modalities)):
            return None
        if visibility == "hide":
            continue
        result.append({"id": slug.strip(), "name": name or slug.strip(), "vision": vision or "image" in modalities})
    return result


def _read_cache() -> list[dict] | None:
    """读 Codex 的缓存：读到了返回列表（可能是空的），没有或坏了返回 None。"""
    global _CACHE_AT
    files = [path for path in _cache_paths() if path.is_file()]
    if not files:
        return None
    newest = max(files, key=lambda path: path.stat().st_mtime_ns)
    try:
        parsed = _parse(json.loads(newest.read_text(encoding="utf-8")))
        if parsed is not None:
            _CACHE_AT = int(newest.stat().st_mtime)
        return parsed
    except (OSError, ValueError):
        return None


def _save_copy(models, *, meta=None):
    try:
        path = _trusted_copy_path()
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps({"models": models, **(meta or {})}, ensure_ascii=False), encoding="utf-8")
        temporary.replace(path)
    except OSError:
        pass


def current_catalog() -> list[dict] | None:
    """A successful explicit model/list snapshot takes precedence over startup/cache copies."""
    global _TRUSTED, _LIST_META, _LAST_FAILURE
    if _TRUSTED is None:
        _LIST_META = None
        try:
            saved_doc = json.loads(_trusted_copy_path().read_text(encoding="utf-8"))
            saved = _parse(saved_doc)
            if saved is not None and saved_doc.get("source") == "model_list":
                checked = saved_doc.get("checked_at")
                if type(checked) is int and checked > 0:
                    _LIST_META = {"source":"model_list", "checked_at":checked}
                    _LAST_FAILURE = saved_doc.get("refresh_failed") is True
                    _TRUSTED = saved
                    return _TRUSTED
        except (OSError, ValueError, TypeError):
            pass
    if _LIST_META is not None and _TRUSTED is not None:
        return _TRUSTED
    fresh = _read_cache()
    if fresh is not None:
        if fresh != _TRUSTED:
            _TRUSTED = fresh
            _save_copy(fresh)
        return fresh
    if _TRUSTED is not None:
        return _TRUSTED
    try:
        saved = _parse(json.loads(_trusted_copy_path().read_text(encoding="utf-8")))
    except (OSError, ValueError):
        saved = None
    if saved is not None:
        _TRUSTED = saved
    return saved


def _mark_refresh_failure():
    global _LAST_FAILURE
    _LAST_FAILURE = True
    if _LIST_META is not None and _TRUSTED is not None:
        _save_copy(_TRUSTED, meta={**_LIST_META,"refresh_failed":True})


def catalog_state():
    rows = current_catalog()
    if _LIST_META is not None:
        checked = _LIST_META["checked_at"]
        fresh = not _LAST_FAILURE and 0 <= time.time()-checked <= CATALOG_TTL
        return {"source":"model_list", "status":"current" if fresh else "stale",
                "checked_at":checked, "refresh_failed":_LAST_FAILURE}
    return {"source":"cache" if rows is not None else "unknown",
            "status":"cached" if rows is not None else "unknown",
            "checked_at":_CACHE_AT or None, "refresh_failed":_LAST_FAILURE}


def catalog_evidence(model):
    state = catalog_state()
    rows = current_catalog()
    if state["status"] == "current":
        label = "listed" if model in {m["id"] for m in rows or []} else "not_listed"
    else:
        label = state["status"]
    return {**state,"status":label}


def _parse_page(value):
    # Native App Server ModelListResponse. Use the model slug, not option id.
    if not isinstance(value, dict) or not isinstance(value.get("data"), list):
        raise RuntimeError("Codex 模型目录格式不完整")
    cursor = value.get("nextCursor")
    if cursor is not None and (not isinstance(cursor, str) or not cursor or len(cursor)>4096):
        raise RuntimeError("Codex 模型目录分页无效")
    rows = []
    for item in value["data"]:
        if not isinstance(item,dict):
            raise RuntimeError("Codex 模型目录条目无效")
        slug = item.get("model")
        name = item.get("displayName")
        hidden = item.get("hidden")
        modes = item.get("inputModalities", [])
        if (not isinstance(slug,str) or not slug or slug != slug.strip() or len(slug)>200
                or not isinstance(name,str) or type(hidden) is not bool
                or not isinstance(modes,list) or not all(isinstance(m,str) for m in modes)):
            raise RuntimeError("Codex 模型目录条目无效")
        if not hidden:
            rows.append({"id":slug,"name":name or slug,"vision":"image" in modes})
    return rows, cursor, len(value["data"])


def list_codex_models() -> list[dict]:
    """给页面看的目录（读不到又没有可信副本时是空列表）。"""
    return list(current_catalog() or [])


def available_slugs() -> set[str] | None:
    """账号里现在有的模型；目录未知时返回 None，表示「不知道」（明确是空目录时返回空集合）。"""
    catalog = current_catalog()
    return None if catalog is None else {m["id"] for m in catalog}


def codex_model_key(slug: str) -> str:
    """gpt-6.1-sol → Codex-6.1-Sol（和原来写死的名字一致）。"""
    body = slug[4:] if slug.startswith("gpt-") else slug
    return "Codex-" + "-".join(part.capitalize() if part.isalpha() else part for part in body.split("-"))


def owned_keys() -> set[str]:
    """现在由本模块补进 MODELS 的名字（保存中转站时拿来防重名）。"""
    from config import MODELS
    return {key for key, cfg in _OWNED.items() if MODELS.get(key) is cfg}


def sync_models() -> list[str]:
    """按可信目录补进 / 去掉 Codex 条目。只动自己补进去的那些（按对象认），
    同名的内置条目、小猫自己存的线路一律不碰。目录未知且没有可信副本时什么都不改。"""
    from config import MODELS
    catalog = current_catalog()
    if catalog is None:
        return sorted(owned_keys())
    wanted = {codex_model_key(item["id"]): item for item in catalog}
    for key, cfg in list(_OWNED.items()):
        if key not in wanted:
            if MODELS.get(key) is cfg:
                MODELS.pop(key, None)
            _OWNED.pop(key, None)
    added = []
    for key, item in wanted.items():
        present = MODELS.get(key)
        if present is not None and present is not _OWNED.get(key):
            continue  # 内置的或小猫自己存的同名线路，照旧
        cfg = {"provider": "codex_cli", "model": item["id"], "vision": item["vision"], "transport_mode": "safe_live"}
        MODELS[key] = cfg
        _OWNED[key] = cfg
        added.append(key)
    return sorted(added)


CLEANUP_SECONDS = 3.0


async def _stop(process) -> None:
    """先关输入让 Codex 自己退出；不退就结束整组进程（包括 Node 包装器启动的原生程序），每步都有时限。"""
    if process.returncode is not None:
        return
    try:
        process.stdin.close()
    except Exception:
        pass
    try:
        await asyncio.wait_for(process.wait(), CLEANUP_SECONDS)
        return
    except asyncio.TimeoutError:
        pass
    if os.name == "nt":
        from generation_control import terminate_process_tree
        try:
            await asyncio.wait_for(terminate_process_tree(process), CLEANUP_SECONDS)
        except asyncio.TimeoutError:
            pass
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)  # 启动时开了独立进程组，只杀这一组
        except (ProcessLookupError, PermissionError):
            pass
    try:
        await asyncio.wait_for(process.wait(), CLEANUP_SECONDS)
    except asyncio.TimeoutError:
        pass


_LATE_REAPERS: set[asyncio.Task] = set()


def _reap_late(spawn: asyncio.Future) -> None:
    """启动超时或被取消时：子进程如果已经（或之后）启动起来了，照常有时限地结束它。"""
    async def reap():
        try:
            process = await spawn
        except BaseException:
            return  # 没启动起来，没有要收的
        await _stop(process)
    task = asyncio.ensure_future(reap())
    _LATE_REAPERS.add(task)
    task.add_done_callback(_LATE_REAPERS.discard)


async def refresh(timeout: float = 40.0) -> list[dict]:
    """启动一次 codex app-server，只问模型列表，让 Codex 更新它的缓存，再同步进 MODELS。
    整个过程（含清理）最多约 timeout + 3×CLEANUP_SECONDS 秒。"""
    global _TRUSTED, _LIST_META, _LAST_FAILURE
    current_catalog()
    import shutil
    import ai_providers
    if not ai_providers._CODEX_SCRIPT:
        _mark_refresh_failure()
        raise RuntimeError("服务器上没有装 Codex")
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout  # 准备、启动、问答共用这一个时限；清理另有自己的上限
    # 只问模型列表不需要准备陪聊用的模型目录（那一步会同步跑子进程、卡住主循环）；这里只剩复制登录文件
    try:
        env = ai_providers._build_codex_chat_environment(prepare_catalog=False)
    except (OSError, RuntimeError, ValueError):
        _mark_refresh_failure()
        raise
    extra = {} if os.name == "nt" else {"start_new_session": True}  # 独立进程组，清理时整组结束
    spawn = asyncio.ensure_future(asyncio.create_subprocess_exec(
        shutil.which("node") or "node", ai_providers._CODEX_SCRIPT, "app-server", "--stdio",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        env=env, limit=2*1024*1024, **extra,
    ))
    try:  # 启动也算在同一个时限里
        process = await asyncio.wait_for(asyncio.shield(spawn), timeout=max(0.0, deadline - loop.time()))
    except BaseException:
        _reap_late(spawn)  # 超时 / 被取消：之后才启动起来的进程也要收掉，不留孤儿
        _mark_refresh_failure()
        raise

    async def send(payload: dict) -> None:
        process.stdin.write((json.dumps(payload) + "\n").encode())
        await process.stdin.drain()

    async def ask() -> list[dict]:
        await send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {"clientInfo": {"name": "aionshome-models", "version": "1"}}})
        request_id = 1
        seen = set()
        result = {}
        total = 0
        pages = 0
        while True:
            line = await process.stdout.readline()
            if not line:
                raise RuntimeError("Codex 没有回应")
            message = json.loads(line)
            if not isinstance(message,dict) or message.get("id") != request_id:
                continue
            if message.get("error"):
                raise RuntimeError("Codex 没能列出模型（可能需要重新登录）")
            if request_id == 1:
                await send({"jsonrpc": "2.0", "method": "initialized", "params": {}})
                cursor = None
            else:
                rows,cursor,count = _parse_page(message.get("result"))
                total += count
                pages += 1
                if total > MAX_CATALOG_ITEMS or pages > MAX_CATALOG_PAGES:
                    raise RuntimeError("Codex 模型目录超过核验上限")
                for row in rows:
                    if row["id"] in result and result[row["id"]] != row:
                        raise RuntimeError("Codex 模型目录条目冲突")
                    result[row["id"]] = row
                if cursor is None:
                    return list(result.values())
                if cursor in seen or pages >= MAX_CATALOG_PAGES:
                    raise RuntimeError("Codex 模型目录分页未完成")
                seen.add(cursor)
            request_id += 1
            params = {"includeHidden":False, "limit":200}
            if cursor is not None:
                params["cursor"] = cursor
            await send({"jsonrpc": "2.0", "id": request_id, "method": "model/list", "params": params})

    try:
        rows = await asyncio.wait_for(ask(), timeout=max(0.0, deadline - loop.time()))
    except (RuntimeError, OSError, TimeoutError, ValueError):
        _mark_refresh_failure()
        raise
    finally:
        await _stop(process)
    _TRUSTED = rows
    _LIST_META = {"source":"model_list", "checked_at":int(time.time())}
    _LAST_FAILURE = False
    _save_copy(rows, meta=_LIST_META)
    sync_models()
    return list_codex_models()
