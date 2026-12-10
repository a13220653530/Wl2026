"""与 GitHub 仓库的数据同步模块。

本地 SQLite 为主存储，GitHub 仓库作为远端备份。
数据以 vehicles.json 存于仓库根目录。

两点兼容性说明（针对代理/网关环境）：
1. 使用 requests 库而非 urllib：urllib 在本类代理环境中不走系统代理，
   会直接超时；requests 会遵循环境代理与自定义 CA。
2. 写入使用 GitHub 官方 Git Data API（POST /git/blobs → POST /git/trees
   → POST /git/commits → PATCH /git/refs），不依赖 Contents API 的 PUT，
   因为部分网关会阻断 PUT 方法。
读取仍使用 Contents API（GET）。
"""
import json
import base64
import os
import time
from typing import Tuple, Dict, Any, List

import requests

GITHUB_API = "https://api.github.com"
REMOTE_PATH = "vehicles.json"

# 兼容使用自定义 CA 证书的环境（如沙箱代理）
_CA_BUNDLE = (os.environ.get("REQUESTS_CA_BUNDLE")
              or os.environ.get("CURL_CA_BUNDLE"))
if _CA_BUNDLE and os.path.exists(_CA_BUNDLE):
    os.environ.setdefault("REQUESTS_CA_BUNDLE", _CA_BUNDLE)
    _VERIFY = _CA_BUNDLE
else:
    _VERIFY = True


class SyncError(Exception):
    pass


def _api_request(url: str, token: str, method: str = "GET",
                 body: Dict[str, Any] = None) -> Tuple[int, Any]:
    """带重试的 GitHub API 请求。

    网络环境可能存在间歇性波动（同一请求时快时慢），因此采用短超时 +
    多次重试策略，避免单次抖动导致整次同步失败。
    """
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "vehicle-collab-app",
    }
    last_error = None
    for attempt in range(8):
        try:
            resp = requests.request(method, url, headers=headers, json=body,
                                    timeout=(5, 10), verify=_VERIFY)
            try:
                data = resp.json() if resp.content else {}
            except ValueError:
                data = resp.text[:500]
            if resp.status_code in (502, 503, 504) and attempt < 7:
                last_error = (resp.status_code, data)
                time.sleep(1.0 * (attempt + 1))
                continue
            return resp.status_code, data
        except requests.exceptions.Timeout:
            last_error = (0, "请求超时")
            if attempt < 7:
                time.sleep(0.6 * (attempt + 1))
                continue
            raise SyncError("请求 GitHub 超时，请检查网络后重试")
        except requests.exceptions.RequestException as e:
            last_error = (0, str(e)[:200])
            if attempt < 7:
                time.sleep(0.6 * (attempt + 1))
                continue
            raise SyncError(f"网络请求失败: {str(e)[:150]}")
    if last_error:
        return last_error
    raise SyncError("请求失败")


def _get_branch_head(owner: str, repo: str, token: str, branch: str) -> Tuple[str, str]:
    """返回 (head_commit_sha, base_tree_sha)。"""
    url = f"{GITHUB_API}/repos/{owner}/{repo}/git/ref/heads/{branch}"
    status, data = _api_request(url, token)
    if status == 404:
        raise SyncError(f"仓库分支 {branch} 不存在，请检查分支名")
    if status != 200:
        raise SyncError(f"读取分支失败: HTTP {status} - {data}")
    head_sha = ((data or {}).get("object") or {}).get("sha")
    if not head_sha:
        raise SyncError("读取分支失败：返回中缺少 commit sha")

    url = f"{GITHUB_API}/repos/{owner}/{repo}/git/commits/{head_sha}"
    status, commit = _api_request(url, token)
    if status != 200:
        raise SyncError(f"读取最新提交失败: HTTP {status} - {commit}")
    tree_sha = ((commit or {}).get("tree") or {}).get("sha")
    if not tree_sha:
        raise SyncError("读取最新提交失败：返回中缺少 tree sha")
    return head_sha, tree_sha


def push_to_github(vehicles: List[Dict[str, Any]], owner: str, repo: str,
                   token: str, branch: str = "main",
                   commit_message: str = "Sync vehicle data") -> Dict[str, Any]:
    """把本地全量数据推送到 GitHub（Git Data API）。"""
    content = json.dumps(vehicles, ensure_ascii=False, indent=2)
    head_sha, base_tree = _get_branch_head(owner, repo, token, branch)

    # 1) 创建 blob（文件内容）
    status, blob = _api_request(
        f"{GITHUB_API}/repos/{owner}/{repo}/git/blobs", token, method="POST",
        body={"content": content, "encoding": "utf-8"},
    )
    if status not in (200, 201):
        raise SyncError(f"创建文件对象失败: HTTP {status} - {blob}")
    blob_sha = blob.get("sha")

    # 2) 创建 tree（基于原树，只替换目标文件，保留仓库其他内容）
    status, tree = _api_request(
        f"{GITHUB_API}/repos/{owner}/{repo}/git/trees", token, method="POST",
        body={
            "base_tree": base_tree,
            "tree": [{
                "path": REMOTE_PATH,
                "mode": "100644",
                "type": "blob",
                "sha": blob_sha,
            }],
        },
    )
    if status not in (200, 201):
        raise SyncError(f"创建目录树失败: HTTP {status} - {tree}")
    tree_sha = tree.get("sha")

    # 3) 创建 commit
    status, commit = _api_request(
        f"{GITHUB_API}/repos/{owner}/{repo}/git/commits", token, method="POST",
        body={"message": commit_message, "tree": tree_sha, "parents": [head_sha]},
    )
    if status not in (200, 201):
        raise SyncError(f"创建提交失败: HTTP {status} - {commit}")
    commit_sha = commit.get("sha")

    # 4) 移动分支指针
    status, ref = _api_request(
        f"{GITHUB_API}/repos/{owner}/{repo}/git/refs/heads/{branch}", token,
        method="PATCH", body={"sha": commit_sha, "force": False},
    )
    if status != 200:
        raise SyncError(f"更新分支失败: HTTP {status} - {ref}")

    return {
        "content": {"path": REMOTE_PATH, "sha": blob_sha},
        "commit": {"sha": commit_sha},
    }


def pull_from_github(owner: str, repo: str, token: str,
                     branch: str = "main") -> List[Dict[str, Any]]:
    """从 GitHub 拉取全量数据（Contents API GET）。"""
    url = f"{GITHUB_API}/repos/{owner}/{repo}/contents/{REMOTE_PATH}?ref={branch}"
    status, result = _api_request(url, token)
    if status == 404:
        return []
    if status != 200:
        raise SyncError(f"拉取失败: HTTP {status} - {result}")
    encoded = (result or {}).get("content", "")
    try:
        decoded = base64.b64decode(encoded).decode("utf-8")
        data = json.loads(decoded)
    except Exception as e:
        raise SyncError(f"解析远端数据失败: {e}")
    if not isinstance(data, list):
        raise SyncError("远端数据格式不正确，预期为列表")
    return data
