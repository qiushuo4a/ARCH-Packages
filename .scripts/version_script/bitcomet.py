"""从 BitComet 官网获取 Linux 版的最新版本号。"""

import re
import urllib.request


VERSION_URL = "https://www.bitcomet.com/en"
REQUEST_TIMEOUT = 20


def check_version_interface() -> tuple[str, str]:
    """返回 (Linux 版本号, 官网链接);请求或解析失败时抛出异常。"""
    request = urllib.request.Request(
        VERSION_URL,
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) ",
            "Accept": "text/html",
        },
    )
    with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
        charset = response.headers.get_content_charset() or "utf-8"
        html = response.read().decode(charset, errors="replace")

    match = re.search(
        r"""(?<![\w-])data-linux-version\s*=\s*(["'])([0-9]+(?:\.[0-9]+)+)\1""",
        html,
        re.IGNORECASE,
    )
    if not match:
        raise ValueError("BitComet 官网中未找到有效的 data-linux-version 版本号")
    return match.group(2), VERSION_URL


if __name__ == "__main__":
    print(check_version_interface()[0])
