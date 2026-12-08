"""文件操作 API — list / rename / delete / move / batch_rename"""

import logging
import re
from typing import Any, List, Optional

from ..client import Client
from ..exceptions import APIError, ValidationError
from ..models import FileEntry, RecycleBinItem

log = logging.getLogger("115-agent.files")


def list_files(
    client: Client,
    cid: str = "0",
    *,
    limit: int = 1000,
    offset: int = 0,
    folders_only: bool = False,
    refresh: bool = False,
) -> List[FileEntry]:
    """列出目录下的文件和目录

    Args:
        client: API 客户端
        cid: 目录 ID，根目录为 "0"
        limit: 返回条数上限
        offset: 分页偏移
        folders_only: 仅返回目录
        refresh: 强制刷新缓存
    """
    params = {
        "cid": cid,
        "aid": "1",
        "offset": offset,
        "limit": limit,
        "type": "0",
        "show_dir": "1",
        "fc_mix": "0",
        "natsort": "1",
        "count_folders": "1",
        "format": "json",
        "custom_order": "0",
    }
    if refresh:
        params["_"] = "1"

    body = client.get("/files", params=params)
    # 115 对不存在/已删除的 cid 不报错，而是静默返回根目录内容；必须校验，否则调用方会把根目录当成目标目录操作
    got_cid = str(body.get("cid", cid))
    if str(cid) != "0" and got_cid != str(cid):
        raise APIError(f"目录不存在或已删除: cid={cid}（115 返回了 cid={got_cid}）", response=body)
    data = body.get("data", []) if isinstance(body.get("data"), list) else body.get("data", {})

    # data 可能是 dict（单条）或 list
    entries = data if isinstance(data, list) else data.get("data", data.get("entries", data))

    results = [e for e in (_parse_entry(item) for item in (entries if isinstance(entries, list) else [])) if e]
    if folders_only:
        results = [e for e in results if e.is_dir]
    return results


def _parse_entry(item: Any) -> Optional[FileEntry]:
    """解析 /files 与 /files/search 返回的条目。

    115 的文件条目带 fid，且其 cid 字段是**所在目录**；目录条目没有 fid，cid 是目录自身 ID、pid 是父目录。
    因此必须以 fid 是否存在判断类型——不能用 cid（文件也有 cid）。
    """
    if not isinstance(item, dict):
        return None
    name = str(item.get("n") or item.get("name") or "").strip()
    if not name:
        return None
    fid = str(item.get("fid") or "")
    is_dir = not fid
    return FileEntry(
        id=str(item.get("cid") or item.get("id") or "") if is_dir else fid,
        name=name,
        is_dir=is_dir,
        cid=str(item.get("pid") or "") if is_dir else str(item.get("cid") or ""),
        size=int(item.get("s", 0) or 0),
        pick_code=str(item.get("pc", "") or "").strip(),
        sha1=str(item.get("sha", "") or "").upper(),
        updated_at=str(item.get("te", "") or ""),
        created_at=str(item.get("tp", "") or ""),
    )


def list_all_files(
    client: Client,
    cid: str,
    *,
    page_size: int = 1000,
    refresh: bool = False,
    folders_only: bool = False,
) -> List[FileEntry]:
    """分页列出目录下全部条目（目录在前）。"""
    offset = 0
    results: List[FileEntry] = []
    seen: set = set()
    while True:
        batch = list_files(client, cid, limit=page_size, offset=offset, refresh=refresh and offset == 0)
        if not batch:
            break
        # 115 在 offset 越过条目总数后不返回空页，而是重复返回已给过的条目 → 没有新条目就停，否则会无限翻页
        fresh = [e for e in batch if e.id not in seen]
        if not fresh:
            break
        seen.update(e.id for e in fresh)
        results.extend(fresh)
        # show_dir=1 时目录排在文件之前：只要目录、且本页已出现文件，后面不会再有目录
        if folders_only and not batch[-1].is_dir:
            break
        if len(batch) < page_size:
            break
        offset += len(batch)
    if folders_only:
        results = [e for e in results if e.is_dir]
    return results


def find_entry(client: Client, cid: str, name: str, *, is_dir: Optional[bool] = None) -> Optional[FileEntry]:
    """在目录中按名称**精确**查找条目（遍历所有分页）。is_dir 为 None 时不限类型。"""
    for entry in list_all_files(client, cid, folders_only=bool(is_dir)):
        if entry.name == name and (is_dir is None or entry.is_dir == is_dir):
            return entry
    return None


def split_path(path: str) -> tuple:
    """/影视/电影/a.mkv -> ("影视/电影", "a.mkv")"""
    normalized = (path or "").strip().strip("/")
    if "/" in normalized:
        parent, name = normalized.rsplit("/", 1)
        return parent, name
    return "", normalized


def resolve_path(client: Client, path: str) -> tuple:
    """解析路径指向的条目，返回 (父目录 CID, FileEntry)；找不到抛 ValidationError。"""
    parent, name = split_path(path)
    if not name:
        raise ValidationError("路径不能为空")
    parent_cid = resolve_path_to_cid(client, parent)
    entry = find_entry(client, parent_cid, name)
    if not entry:
        raise ValidationError(f"未找到: /{parent + '/' if parent else ''}{name}")
    return parent_cid, entry


def resolve_path_to_cid(client: Client, path: str) -> str:
    """将相对路径解析为目录 CID

    Args:
        client: API 客户端
        path: 相对路径，如 "我的影视/电影"
    """
    normalized = path.strip("/").strip()
    if not normalized:
        return "0"

    current_cid = "0"
    for part in normalized.split("/"):
        if not part:
            continue
        matched = find_entry(client, current_cid, part, is_dir=True)
        if not matched:
            raise ValidationError(f"目录不存在: {normalized} (找不到「{part}」)")
        current_cid = matched.id
    return current_cid


def rename_entry(client: Client, entry_id: str, new_name: str) -> dict:
    """重命名单个文件/目录

    Args:
        client: API 客户端
        entry_id: 文件/目录 ID (fid/cid)
        new_name: 新名称
    """
    if not entry_id or not new_name:
        raise ValidationError("entry_id 和 new_name 不能为空")

    body = client.form_post(
        "/files/batch_rename",
        data={
            f"files_new_name[{entry_id}]": new_name,
            "format": "json",
        },
        timeout=45,
    )
    # 验证返回
    if not body.get("state"):
        raise APIError(
            body.get("error", "重命名失败"),
            response=body,
        )
    return {"id": entry_id, "name": new_name}


def batch_rename(client: Client, *,
    renames: dict,  # {file_id: new_name, ...}
) -> dict:
    """批量重命名文件

    Args:
        client: API 客户端
        renames: {file_id: new_name, ...}
    """
    if not renames:
        raise ValidationError("renames 不能为空")

    data = {"format": "json"}
    for file_id, new_name in renames.items():
        data[f"files_new_name[{file_id}]"] = new_name

    body = client.form_post("/files/batch_rename", data=data, timeout=60)
    if not body.get("state"):
        raise APIError(
            body.get("error", "批量重命名失败"),
            response=body,
        )
    return {"renamed": list(renames.keys()), "response": body}


def delete_entries(client: Client, entry_ids: List[str], parent_cid: str = "") -> dict:
    """删除文件或目录（放入回收站）

    Args:
        client: API 客户端
        entry_ids: 要删除的 ID 列表（支持批量）
        parent_cid: 父目录 ID（可选，用于清理缓存）
    """
    if not entry_ids:
        raise ValidationError("entry_ids 不能为空")

    data = {
        "pid": parent_cid,
        "ignore_warn": "1",
    }
    for i, eid in enumerate(entry_ids):
        data[f"fid[{i}]"] = eid

    body = client.form_post("/rb/delete", data=data, timeout=60)
    if not body.get("state"):
        raise APIError(
            body.get("error", "删除失败"),
            response=body,
        )
    return {"deleted": entry_ids}


def export_directory_tree(
    client: Client,
    folder_cid: str,
    *,
    layer_limit: int = 25,
) -> dict:
    """提交目录树导出任务

    Args:
        client: API 客户端
        folder_cid: 要导出的目录 CID
        layer_limit: 目录层级限制

    Returns:
        {export_id: int}
    """
    target = f"U_1_{folder_cid}"
    body = client.form_post(
        "/files/export_dir",
        data={
            "file_ids": folder_cid,
            "target": target,
            "layer_limit": str(layer_limit),
        },
        timeout=60,
    )
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    export_id = int(data.get("export_id") or 0)
    if not export_id:
        raise APIError("导出请求未返回 export_id", response=body)
    return {"export_id": export_id}


def query_export_status(client: Client, export_id: int) -> dict:
    """查询目录树导出状态

    Returns:
        {status: "processing"|"completed"|"failed", ...}
    """
    body = client.get("/files/export_dir", params={"export_id": export_id})
    raw_data = body.get("data")
    if isinstance(raw_data, list):
        return {"status": "processing"}
    if isinstance(raw_data, dict) and raw_data.get("pick_code"):
        return {
            "status": "completed",
            "file_id": str(raw_data.get("file_id") or ""),
            "file_name": str(raw_data.get("file_name") or "目录树.txt"),
            "pick_code": str(raw_data["pick_code"]),
        }
    if isinstance(raw_data, dict):
        return {"status": "failed", "error": raw_data.get("error", "未知错误")}
    return {"status": "processing"}


def search_files_by_name(client: Client, cid: str, keyword: str, *,
    folders_only: bool = False,
    limit: int = 100,
) -> List[FileEntry]:
    """在目录中按名称**子串**搜索文件（通过列出目录并过滤）

    ⚠️ 子串匹配，仅用于展示/检索；删除、移动、重命名等定位操作请用 find_entry / resolve_path 精确匹配。

    Args:
        client: API 客户端
        cid: 目录 CID
        keyword: 搜索关键词
        folders_only: 仅搜索目录
        limit: 返回上限
    """
    all_entries = list_files(client, cid, limit=limit, folders_only=folders_only)
    kw_lower = keyword.lower()
    return [e for e in all_entries if kw_lower in e.name.lower()]


def search_files_global(
    client: Client,
    keyword: str,
    *,
    cid: str = "0",
    limit: int = 30,
    offset: int = 0,
) -> dict:
    """全局搜索文件（服务端搜索）

    请求: GET /files/search
    参数: search_value={keyword}&cid={cid}&offset={offset}&limit={limit}

    Args:
        client: API 客户端
        keyword: 搜索关键词
        cid: 搜索范围目录 CID，0 为全部
        limit: 每页条数
        offset: 分页偏移

    Returns:
        {count: int, entries: [FileEntry], page_count: int}
    """
    if not keyword:
        raise ValidationError("搜索关键词不能为空")

    params = {
        "offset": str(offset),
        "limit": str(limit),
        "search_value": keyword,
        "aid": "1",
        "cid": cid,
        "count_folders": "1",
        "format": "json",
    }
    body = client.get("/files/search", params=params, timeout=30)
    data = body.get("data", []) if isinstance(body.get("data"), list) else []
    count = int(body.get("count", 0) or 0)
    page_count = int(body.get("page_count", 0) or 0)

    entries = [e for e in (_parse_entry(item) for item in data) if e]
    return {"count": count, "entries": entries, "page_count": page_count}


def get_file_download_info(client: Client, pick_code: str) -> dict:
    """通过 pick_code 获取文件下载信息

    Returns:
        {urls: [下载链接列表], file_name: str, file_size: int}
    """
    body = client.app_request(
        "GET",
        f"/files/get_download_url?pickcode={pick_code}",
    )
    data = body.get("data") or {}
    if not data.get("file_name"):
        raise APIError("获取下载信息失败", response=body)
    return data


def list_recycle_bin(client: Client, *, limit: int = 40, offset: int = 0) -> dict:
    """列出回收站文件

    请求: GET /rb?aid=7&cid=0&offset={offset}&limit={limit}&format=json

    Args:
        client: API 客户端
        limit: 每页条数
        offset: 分页偏移

    Returns:
        {count: int, items: [RecycleBinItem]}
    """
    body = client.get("/rb", params={
        "aid": "7", "cid": "0",
        "offset": str(offset), "limit": str(limit),
        "format": "json",
    }, timeout=30)
    data = body.get("data", []) if isinstance(body.get("data"), list) else []
    count = int(body.get("count", 0) or 0)
    results = []
    for item in data:
        if not isinstance(item, dict):
            continue
        results.append(RecycleBinItem(
            rid=str(item.get("id", "")),
            file_name=str(item.get("file_name", "")),
            file_size=int(item.get("file_size", 0) or 0),
            is_dir=str(item.get("type", "1")) == "2",
            cid=str(item.get("cid", "")),
            parent_name=str(item.get("parent_name", "")),
            deleted_at=str(item.get("dtime", "")),
        ))
    return {"count": count, "items": results}


def restore_recycle_bin_items(client: Client, rid_list: list[str]) -> dict:
    """从回收站还原文件

    请求: POST /rb/revert
    参数: rid[0]={id}&rid[1]={id}

    Args:
        client: API 客户端
        rid_list: 回收站记录 ID 列表

    Returns:
        {restored: [rid列表]}
    """
    if not rid_list:
        raise ValidationError("rid_list 不能为空")

    data = {}
    for i, rid in enumerate(rid_list):
        data[f"rid[{i}]"] = rid

    body = client.form_post("/rb/revert", data=data, timeout=60)
    if not body.get("state"):
        raise APIError(
            body.get("error", "还原失败"),
            response=body,
        )
    return {"restored": rid_list}


def empty_recycle_bin(client: Client) -> dict:
    """清空回收站"""
    body = client.form_post("/rb/delete/all", data={"format": "json"})
    return {"ok": bool(body.get("state"))}


def parse_size_to_bytes(size) -> int:
    """将 115 返回的体积字段转为字节。

    支持 int/float、纯数字字符串，以及 ``139.53GB`` / ``1.2 MB`` 等人类可读格式。
    """
    if size is None or size == "":
        return 0
    if isinstance(size, bool):
        return 0
    if isinstance(size, (int, float)):
        return int(size)
    text = str(size).strip().replace(",", "")
    if not text:
        return 0
    try:
        return int(float(text))
    except ValueError:
        pass
    m = re.match(r"^([\d.]+)\s*([KMGTPE]?B?)$", text, re.I)
    if not m:
        # 兼容中文单位：KB/MB/GB/TB 简写 K/M/G/T
        m = re.match(r"^([\d.]+)\s*([KMGTPE])$", text, re.I)
    if not m:
        log.warning("无法解析体积: %r", size)
        return 0
    num = float(m.group(1))
    unit = (m.group(2) or "B").upper()
    if unit == "B":
        mul = 1
    elif unit in ("K", "KB"):
        mul = 1024
    elif unit in ("M", "MB"):
        mul = 1024 ** 2
    elif unit in ("G", "GB"):
        mul = 1024 ** 3
    elif unit in ("T", "TB"):
        mul = 1024 ** 4
    elif unit in ("P", "PB"):
        mul = 1024 ** 5
    elif unit in ("E", "EB"):
        mul = 1024 ** 6
    else:
        mul = 1
    return int(num * mul)


def get_category_info(client: Client, cid: str) -> dict:
    """查看文件/文件夹信息，含官方体积

    请求: GET /category/get?cid={id}

    - 文件夹: size 如 ``139.53GB``，file_category=0，含 count/folder_count
    - 文件: size 如 ``2.56MB``，file_category=1，含 sha1

    注意：参数名虽是 cid，实际对文件传 fid 同样可用。

    Returns:
        {
          id, name, count, folder_count, size_raw, size_bytes,
          pick_code, file_category, is_dir, sha1, paths, raw
        }
    """
    if cid is None or str(cid) == "":
        raise ValidationError("cid 不能为空")

    body = client.get("/category/get", params={"cid": str(cid)}, timeout=30)
    # 该接口字段在顶层（与部分 data 包裹接口不同）
    size_raw = body.get("size", "")
    file_category = str(body.get("file_category") or "")
    return {
        "id": str(body.get("cid") or cid),
        "cid": str(body.get("cid") or cid),
        "name": str(body.get("file_name") or body.get("name") or ""),
        "count": int(body.get("count") or 0),
        "folder_count": int(body.get("folder_count") or 0),
        "size_raw": size_raw,
        "size_bytes": parse_size_to_bytes(size_raw),
        "pick_code": str(body.get("pick_code") or "").strip(),
        "file_category": file_category,
        "is_dir": file_category == "0" or file_category == 0,
        "sha1": str(body.get("sha1") or "").strip(),
        "paths": body.get("paths") or [],
        "raw": body,
    }


# 别名：文件与文件夹共用同一接口
get_file_info = get_category_info


def create_folder(client: Client, name: str, parent_cid: str = "0") -> dict:
    """创建新目录

    请求: POST /files/add
    参数: pid={parent_cid}&cname={name}

    Args:
        client: API 客户端
        name: 目录名称
        parent_cid: 父目录 CID，默认根目录

    Returns:
        {cid: str, name: str, file_id: str}
    """
    if not name or not name.strip():
        raise ValidationError("目录名称不能为空")

    body = client.form_post("/files/add", data={"pid": parent_cid, "cname": name.strip()}, timeout=30)
    if not body.get("state"):
        raise APIError(
            body.get("error", "创建目录失败"),
            response=body,
        )
    return {
        "cid": str(body.get("cid", "")),
        "name": str(body.get("cname", name.strip())),
        "file_id": str(body.get("file_id", "")),
    }


def move_entries(
    client: Client,
    entry_ids: list[str],
    target_cid: str,
) -> dict:
    """移动文件/目录到目标目录

    请求: POST /files/move
    参数: pid={target_cid}&fid[0]={id1}&fid[1]={id2}&move_proid={timestamp}

    Args:
        client: API 客户端
        entry_ids: 要移动的文件/目录 ID 列表
        target_cid: 目标目录 CID

    Returns:
        {moved: [id列表]}
    """
    if not entry_ids:
        raise ValidationError("entry_ids 不能为空")
    if not target_cid:
        raise ValidationError("target_cid 不能为空")

    import time
    data: dict[str, str] = {
        "pid": target_cid,
        "move_proid": f"{int(time.time() * 1000)}_{entry_ids[0]}",
    }
    for i, eid in enumerate(entry_ids):
        data[f"fid[{i}]"] = eid

    body = client.form_post("/files/move", data=data, timeout=60)
    if not body.get("state"):
        raise APIError(
            body.get("error", "移动失败"),
            response=body,
        )
    return {"moved": entry_ids}
