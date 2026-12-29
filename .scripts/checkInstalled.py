#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
对比「本机已安装的软件包版本」与「仓库 PKGBUILD 版本」(不联网)。

与根目录 checkUpdate.py 的分工:
  checkUpdate.py     PKGBUILD 版本 vs 上游最新版本 (GitHub / 自定义接口)
  checkInstalled.py  本机已安装版本 vs 仓库 PKGBUILD 版本 (本脚本)

工作流程:
  1. 递归扫描仓库根目录 (脚本位于 .scripts/, 上级即仓库根, 可用 -r 指定)
     下的所有 PKGBUILD, 跳过 src/ pkg/ .git/ __pycache__/ 构建残留目录
  2. 静态解析 pkgname / pkgver / pkgrel / epoch, 拼出完整版本
     epoch:pkgver-pkgrel (epoch 缺省或为 0 时省略, 与 pacman 显示规则一致)
  3. pacman -Q 一次性取本机全部已安装包, 按包名匹配
  4. 用 pacman 自带的 vercmp 按 Arch 版本比较规则比较两个完整版本,
     与 makepkg / pacman 的升级判断完全一致
  5. 分类输出:
       [可更新]   本机是旧版           -> 提示当前版本和新版
       [本机更新] 本机版本比仓库 PKGBUILD 新 -> 列出包名和版本
       [一致]     版本相同             -> 汇总显示
       未安装的包 -> 忽略 (默认不显示, -v 查看)

用法:
  python3 .scripts/checkInstalled.py             # 检查本仓库
  python3 .scripts/checkInstalled.py -r <目录>    # 检查其他 PKGBUILD 仓库
  python3 .scripts/checkInstalled.py -v           # 同时列出未安装的包
  ./checkInstalled.py --no-color                  # 禁用颜色 (等效 NO_COLOR)

退出码:
  0 = 无版本差异 (全部一致或全部未安装)
  1 = 存在可更新 / 本机更新的包, 或有 PKGBUILD 解析失败
  2 = 脚本自身错误 (找不到 pacman / vercmp / 目录不存在等)

依赖: python3 + pacman (vercmp 随 pacman 一同安装), 仅标准库。
"""

import argparse
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path


# ---------------------------------------------------------------- 常量

# 递归扫描时跳过的目录名 (构建残留 / 版本库), 出现在路径任意层即跳过
SKIP_DIRS = {"src", "pkg", ".git", "__pycache__"}

# PKGBUILD 顶层字段行: pkgname=xxx ...
# 行内注释前必须有空白, 避免误伤值里紧贴的 '#'; 值不含 '#' 的场景不受影响
FIELD_RE_CACHE = {
    name: re.compile(rf"^\s*{name}\s*=\s*(.*?)(?:\s+#.*)?$")
    for name in ("pkgname", "pkgver", "pkgrel", "epoch")
} # 字典推导式 从整段文本里面找出这几个字段

# 数组元素: pkgname=('a' "b") 中带引号的项
ARRAY_ITEM_RE = re.compile(r"""['"]([^'"\s]+)['"]""")

# pacman 合法包名字符: 字母 数字 @ . _ + -
PKGNAME_RE = re.compile(r"^[A-Za-z0-9@._+-]+$")

# 静态解析无法求值的值 (引用了变量 / 命令替换)
UNRESOLVABLE_RE = re.compile(r"[$`]")


# ---------------------------------------------------------------- ANSI 颜色

USE_COLOR = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


def c(text: str, code: str) -> str:
    if not USE_COLOR:
        return text
    return f"\033[{code}m{text}\033[0m"


def green(t): return c(t, "32")
def yellow(t): return c(t, "33")
def red(t): return c(t, "31")
def cyan(t): return c(t, "36")
def dim(t): return c(t, "2")
def bold(t): return c(t, "1")


def info(msg: str) -> None:
    """进度/提示, 走 stderr, 不污染重定向的报告内容。"""
    print(dim(msg), file=sys.stderr)


def warn(msg: str) -> None:
    print(f"{yellow('警告')}: {msg}", file=sys.stderr)


# ---------------------------------------------------------------- 数据结构

@dataclass
class RepoPkg:
    name: str        # pkgname (split package 时为其中一个)
    version: str     # 完整版本 epoch:pkgver-pkgrel
    pkgver: str
    pkgrel: str
    epoch: str
    path: Path       # PKGBUILD 绝对路径


# ---------------------------------------------------------------- PKGBUILD 解析

def _field(text: str, name: str) -> str | None:
    """取某字段第一次赋值的原始值 (不去引号, 不去掉行内注释以外的内容)。"""
    # 用编译好的正则缓存匹配文档的每一行直到命中后返回, 没命中返回 None
    pattern = FIELD_RE_CACHE[name]  
    for line in text.splitlines():
        match = pattern.match(line)
        if match:
            return match.group(1).strip()
    return None


def _strip_quotes(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


def parse_pkgbuild(path: Path) -> tuple[list[RepoPkg], str | None]:
    """解析单个 PKGBUILD, 返回 (包列表, 错误信息); 出错时列表为空。

    只做静态解析, 不 source 执行 —— PKGBUILD 里可能有任意 shell 代码。
    引用了变量的 pkgver (如 pkgver=${_ver}) 无法静态求值, 按解析失败处理。
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return [], f"读取失败: {exc}"

    names_raw = _field(text, "pkgname")
    pkgver_raw = _field(text, "pkgver")
    pkgrel_raw = _field(text, "pkgrel")
    epoch_raw = _field(text, "epoch")

    if not names_raw:
        return [], "缺少 pkgname 字段"
    if not pkgver_raw:
        return [], "缺少 pkgver 字段"
    if not pkgrel_raw:
        return [], "缺少 pkgrel 字段"
    if UNRESOLVABLE_RE.search(pkgver_raw) or UNRESOLVABLE_RE.search(pkgrel_raw):
        return [], "pkgver/pkgrel 引用了变量或命令替换, 无法静态解析"

    # pkgname 可能是单值, 也可能是数组 pkgname=('a' 'b') (split package)
    if names_raw.startswith("("):
        names = ARRAY_ITEM_RE.findall(names_raw)
        if not names:  # 无引号数组 pkgname=(a b), 退化为空白切分
            names = [ #列表推导式
                _strip_quotes(item)
                for item in names_raw.strip("()").split()  #逐次切分出 a b
            ]
    else:
        names = [_strip_quotes(names_raw)]
    names = [name for name in names if name] #让name非空, 去掉空字符串
    if not names:
        return [], "pkgname 为空"

    epoch = _strip_quotes(epoch_raw).strip() if epoch_raw else "" #python特性 ""=> False, 
    if epoch and not epoch.isdigit(): 
        return [], f"epoch 不是纯数字: {epoch!r}"

    pkgver = _strip_quotes(pkgver_raw)
    pkgrel = _strip_quotes(pkgrel_raw)

    pkgs: list[RepoPkg] = []
    for name in names:
        if not PKGNAME_RE.match(name):
            return [], f"pkgname 含非法字符: {name!r}"
        version = (
            f"{epoch}:{pkgver}-{pkgrel}"
            if epoch and epoch != "0"
            else f"{pkgver}-{pkgrel}"
        )
        pkgs.append(RepoPkg(name, version, pkgver, pkgrel, epoch or "0", path))
    return pkgs, None


def find_pkgbuilds(root: Path) -> list[Path]:
    """递归收集仓库内所有 PKGBUILD, 跳过构建残留目录。"""
    result = []
    for pb in sorted(root.rglob("PKGBUILD")):
        # 用any搜索生成器丢弃在SKIP——DIRS文件夹里的
        if any(part in SKIP_DIRS for part in pb.relative_to(root).parts[:-1]):
            continue
        result.append(pb)
    return result


# ---------------------------------------------------------------- 系统查询

def get_installed() -> dict[str, str]:
    """pacman -Q 全量已安装包 -> {包名: 版本}; 失败抛 RuntimeError。"""
    try:
        proc = subprocess.run(
            ["pacman", "-Q"], capture_output=True, text=True, check=False
        )
    except FileNotFoundError:
        raise RuntimeError("找不到 pacman (本脚本只能在 Arch 系发行版上使用)") from None

    installed: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        parts = line.split(maxsplit=1)
        if len(parts) == 2:
            installed[parts[0]] = parts[1].strip()

    if proc.returncode != 0 and not installed:
        # 没装任何包时 pacman -Q 也返回非零, 视为空表而非致命错误
        if proc.stderr.strip():
            raise RuntimeError(f"pacman -Q 失败: {proc.stderr.strip()}")
    return installed


def vercmp(a: str, b: str) -> int:
    """按 Arch 版本规则比较, 返回 -1 / 0 / 1 (a<b / a==b / a>b)。

    直接复用 pacman 自带的 vercmp 二进制 (结果打在 stdout, 退出码恒为 0),
    避免在 Python 里重实现 rpmvercmp 算法引入误差。
    """
    if a == b:
        return 0
    try:
        proc = subprocess.run(
            ["vercmp", a, b], capture_output=True, text=True, check=False
        )
    except FileNotFoundError:
        raise RuntimeError("找不到 vercmp (应随 pacman 一同安装)") from None
    result = proc.stdout.strip()
    if result not in ("-1", "0", "1"):
        raise RuntimeError(f"vercmp 输出无法解析: {proc.stdout!r}")
    return int(result)


# ---------------------------------------------------------------- 报告

def _rel(path: Path, root: Path) -> str:
    try:
        return str(path.relative_to(root))
    except ValueError:
        return str(path)


def render_report(
    root: Path,
    pkgbuild_count: int,
    outdated: list[tuple[RepoPkg, str]],   # (仓库包, 本机旧版本)
    ahead: list[tuple[RepoPkg, str]],      # (仓库包, 本机新版本)
    same: list[tuple[RepoPkg, str]],
    missing: list[RepoPkg],
    parse_errors: list[tuple[Path, str]],
    verbose: bool,
) -> None:
    installed_total = len(outdated) + len(ahead) + len(same)

    for path, error in parse_errors:
        warn(f"PKGBUILD 解析失败 {_rel(path, root)}: {error}")
    if parse_errors:
        print()

    print(
        bold(
            f"仓库 {root}: {pkgbuild_count} 个 PKGBUILD"
            f" (有效 {installed_total + len(missing)} 个包),"
            f" 本机已安装 {installed_total} 个"
        )
    )
    print()

    if outdated:
        width = max(len(pkg.name) for pkg, _ in outdated)
        print(bold(yellow(f"◆ 可更新 ({len(outdated)})")))
        for pkg, inst in outdated:
            # pkgver 相同仅 pkgrel 变化 = 打包修订, 单独标注
            note = ""
            if inst.rsplit("-", 1)[0] == pkg.version.rsplit("-", 1)[0]:
                note = dim("  (仅 pkgrel 打包修订变化)")
            print(
                f"  {yellow(pkg.name.ljust(width))}"
                f"  本机 {inst} → 仓库 {green(pkg.version)}{note}"
            )
            print(dim(f"  {' ' * width}  ({_rel(pkg.path, root)})"))
        print()

    if ahead:
        width = max(len(pkg.name) for pkg, _ in ahead)
        print(bold(cyan(f"◆ 版本超前 ({len(ahead)})")))
        for pkg, inst in ahead:
            print(
                f"  {cyan(pkg.name.ljust(width))}"
                f"  本机 {inst} > 仓库 {pkg.version}"
            )
        print()

    if same:
        print(bold(green(f"◆ 一致 ({len(same)}) — 版本相同")))
        for pkg, _inst in same:
            print(dim(f"  {pkg.name}  {pkg.version}"))
        print()

    if verbose and missing:
        print(bold(f"◆ 未安装 — 已忽略 ({len(missing)})"))
        for pkg in missing:
            print(dim(f"  {pkg.name}  (仓库 {pkg.version})"))
        print()

    print(
        dim(
            f"汇总: 可更新 {len(outdated)}, 本机更新 {len(ahead)},"
            f" 一致 {len(same)}, 未安装忽略 {len(missing)},"
            f" 解析失败 {len(parse_errors)}"
        )
    )


# ---------------------------------------------------------------- 入口

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="checkInstalled",
        description="对比本机已安装软件包版本与仓库 PKGBUILD 版本 (不联网)",
    )
    parser.add_argument(
        "-r", "--repo-root", type=Path, default=None, metavar="<dir>",
        help="PKGBUILD 仓库根目录 (默认: 脚本所在 .scripts 的上级目录)",
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true",
        help="额外列出被忽略的未安装包",
    )
    parser.add_argument(
        "--no-color", action="store_true",
        help="禁用 ANSI 颜色 (等效于 NO_COLOR 环境变量)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    global USE_COLOR
    args = build_parser().parse_args(argv) #argv = None 时argparse默认取 sys.argv[1:]
    if args.no_color:
        USE_COLOR = False

    root = (args.repo_root or Path(__file__).resolve().parent.parent).resolve()
    if not root.is_dir():
        print(red(f"错误: 目录不存在: {root}"), file=sys.stderr)
        return 2

    pkgbuilds = find_pkgbuilds(root)
    if not pkgbuilds:
        print(red(f"错误: {root} 下没有找到 PKGBUILD"), file=sys.stderr)
        return 2

    # 解析所有 PKGBUILD; 重名包保留先出现的, 其余告警忽略
    repo_pkgs: dict[str, RepoPkg] = {}
    parse_errors: list[tuple[Path, str]] = []
    for pb in pkgbuilds:    # 先判断后赋值
        pkgs, error = parse_pkgbuild(pb)
        if error:
            parse_errors.append((pb, error))
            continue
        for pkg in pkgs:
            if pkg.name in repo_pkgs:
                info(
                    f"忽略重复包名 {pkg.name}: {_rel(pb, root)} 与"
                    f" {_rel(repo_pkgs[pkg.name].path, root)} 重复"
                )
                continue
            repo_pkgs[pkg.name] = pkg

    try:
        installed = get_installed()
    except RuntimeError as exc:
        print(red(f"错误: {exc}"), file=sys.stderr)
        return 2

    outdated: list[tuple[RepoPkg, str]] = []
    ahead: list[tuple[RepoPkg, str]] = []
    same: list[tuple[RepoPkg, str]] = []
    missing: list[RepoPkg] = []

    for pkg in repo_pkgs.values():
        inst = installed.get(pkg.name)
        if inst is None:
            missing.append(pkg)   # 未安装 -> 忽略
            continue
        try:
            result = vercmp(inst, pkg.version)
        except RuntimeError as exc:
            parse_errors.append((pkg.path, str(exc)))
            continue
        if result < 0:
            outdated.append((pkg, inst))
        elif result > 0:
            ahead.append((pkg, inst))
        else:
            same.append((pkg, inst))

    render_report(
        root, len(pkgbuilds), outdated, ahead, same, missing,
        parse_errors, args.verbose,
    )
    return 1 if (outdated or ahead or parse_errors) else 0


if __name__ == "__main__":
    raise SystemExit(main())
