"""从商汤小浣熊下载目录接口获取 Linux amd64 版的最新版本号。"""

import json
import re
import urllib.request


CATALOG_URL = "https://xiaohuanxiong.com/download/catalog"
TARGET_ID = "linux-x64"  # xiaohuanxiong 目录中 Linux amd64 平台的 id
REQUEST_TIMEOUT = 20


def _version_key(version: str) -> tuple:
    """把版本号转成可比较的键,数字段按数值比较(如 1.3.10 > 1.3.4)。"""
    parts = re.split(r"[.\-_+]", version.strip().lstrip("vV"))
    key = []
    for part in parts:
        match = re.fullmatch(r"(\d+)(.*)", part)
        if match:
            key.append((0, int(match.group(1)), match.group(2)))
        else:
            key.append((1, 0, part))
    return tuple(key)


def check_version_interface() -> tuple[str, str]:
    """返回 (Linux amd64 最新版本号, 下载目录链接);请求或解析失败时抛出异常。"""
    request = urllib.request.Request(
        CATALOG_URL,
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) ",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
        charset = response.headers.get_content_charset() or "utf-8"
        body = response.read().decode(charset, errors="replace")

    try:
        catalog = json.loads(body)
    except json.JSONDecodeError as exc:
        raise ValueError(f"下载目录接口返回的不是有效 JSON: {exc}") from exc
    if not isinstance(catalog, dict):
        raise ValueError("下载目录接口返回格式异常")

    entries = []
    for section in ("options", "history"):
        items = catalog.get(section)
        if isinstance(items, list):
            entries.extend(item for item in items if isinstance(item, dict))

    # 目录接口中的版本并非按版本大小排列,需要逐个比较取最大值
    versions = []
    for entry in entries:
        if entry.get("id") != TARGET_ID:
            continue
        version = str(entry.get("version") or "").strip()
        if version:
            versions.append(version)

    if not versions:
        raise ValueError(f"下载目录中未找到 {TARGET_ID} 的版本信息")
    return max(versions, key=_version_key), CATALOG_URL


if __name__ == "__main__":
    print(check_version_interface()[0])
