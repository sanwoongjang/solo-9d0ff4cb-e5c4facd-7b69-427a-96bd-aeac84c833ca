"""ELF 共享库依赖读取与逐层核对。

两部分职责：

1. ``read_elf_dependencies``：调用 ``readelf -d`` 读取 DT_NEEDED，
   调用 ``readelf -V`` 读取 .gnu.version_r 中的 GNU 版本需求
   （File -> 该引用要求的版本标签集合）。
2. ``resolve_dependencies``：按调用方给出的目标机库目录搜索顺序做逐层核对。
   纯函数、不碰文件系统，便于单测。

核对规则（与需求一一对应）：

* 同名库只取**搜索顺序中最先找到**的文件；即使该文件缺版本，也不回退到
  后面目录里的同名库（“缺版本时也照此处理”）。
* 逐层展开每个命中库自身的依赖；每个库只展开一次，保证循环引用下可终止。
* 循环引用时，回边引用的版本需求**照样逐条核对**（版本检查先于循环短路）。
* 缺库给出完整引用链；缺版本额外标出实际命中的目录，方便查出旧库。
"""

from __future__ import annotations

import os
import re
import subprocess
from collections import deque
from pathlib import Path
from typing import Any

# readelf -d 中形如：
#   0x0000000000000001 (NEEDED) Shared library: [libc.so.6]
NEEDED_RE = re.compile(r"\(NEEDED\)\s+Shared library:\s+\[([^\]]+)\]")

# readelf -V 的 .gnu.version_r 段内，每个被引用库一行，例如：
#   000000: Version: 1  File: libc.so.6  Cnt: 2
# 其下每个版本需求一行，例如（Name 行地址带 0x 前缀，File 行不带）：
#   0x0010:   Name: GLIBC_2.2.5  Flags: none  Version: 3
_HEXADDR = r"(?:0x)?[0-9a-fA-F]+"
VERNEED_FILE_RE = re.compile(
    rf"^\s*{_HEXADDR}:\s*Version:\s*\d+\s+File:\s*(\S+)\s+Cnt:\s*\d+"
)
VERNEED_NAME_RE = re.compile(
    rf"^\s*{_HEXADDR}:\s*Name:\s*(\S+)\s+Flags:"
)
# 段标题行（顶格），用于在 readelf -V 的多段输出中锁定 .gnu.version_r。
SECTION_TITLE_RE = re.compile(r"^[A-Za-z].*section '.*'")

ELF_MAGIC = b"\x7fELF"


class ELFParseError(Exception):
    """目标文件不是合法 ELF 或 readelf 解析失败。"""


def parse_dynamic_needed(text: str) -> list[str]:
    """解析 ``readelf -d`` 输出，按出现顺序返回 DT_NEEDED 库名。"""
    needed: list[str] = []
    for line in text.splitlines():
        m = NEEDED_RE.search(line)
        if m and m.group(1) not in needed:
            needed.append(m.group(1))
    return needed


def parse_version_needs(text: str) -> dict[str, list[str]]:
    """解析 ``readelf -V`` 输出，返回 {被引用库: [版本标签...]}。

    只读取 .gnu.version_r（Version needs section），忽略 .gnu.version 等
    其它版本段；同一库的版本标签按输出顺序去重。
    """
    result: dict[str, list[str]] = {}
    in_needs_section = False
    current_file: str | None = None
    for line in text.splitlines():
        if SECTION_TITLE_RE.match(line):
            in_needs_section = "Version needs section" in line
            current_file = None
            continue
        if not in_needs_section:
            continue
        m = VERNEED_FILE_RE.match(line)
        if m:
            current_file = m.group(1)
            result.setdefault(current_file, [])
            continue
        m = VERNEED_NAME_RE.match(line)
        if m and current_file is not None:
            name = m.group(1)
            if name not in result[current_file]:
                result[current_file].append(name)
    return result


def _run_readelf(args: list[str], timeout: int) -> str:
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout,
            # 固定语言环境，避免 readelf 诊断/表头被本地化。
            env={**os.environ, "LC_ALL": "C", "LANG": "C"},
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ELFParseError(f"readelf 执行失败：{type(exc).__name__}: {exc}") from exc
    if proc.returncode != 0:
        raise ELFParseError(
            f"readelf 返回非零状态 {proc.returncode}；"
            f"stderr={proc.stderr.strip()[:500]}"
        )
    return proc.stdout


def read_elf_dependencies(
    path: Path | str, readelf_bin: str = "readelf", timeout: int = 60
) -> tuple[list[str], dict[str, list[str]]]:
    """读取 ELF 的 DT_NEEDED 与 GNU 版本需求。

    返回 ``(needed, version_needs)``，其中 ``version_needs`` 的键一定是
    ``needed`` 中出现过的库名（无版本需求的库不会出现在字典里）。
    """
    path = Path(path)
    try:
        with path.open("rb") as fh:
            magic = fh.read(4)
    except OSError as exc:
        raise ELFParseError(f"无法打开产物文件：{exc}") from exc
    if magic != ELF_MAGIC:
        raise ELFParseError("选中的产物不是 ELF 文件（魔数不匹配）")

    dyn_text = _run_readelf([readelf_bin, "-d", str(path)], timeout)
    ver_text = _run_readelf([readelf_bin, "-V", str(path)], timeout)
    needed = parse_dynamic_needed(dyn_text)
    raw_ver_needs = parse_version_needs(ver_text)
    # 只保留真正出现在 DT_NEEDED 中、且确实声明了版本需求的库，
    # 保持与 needed 相同的键顺序。
    version_needs = {
        lib: list(raw_ver_needs[lib])
        for lib in needed
        if raw_ver_needs.get(lib)
    }
    return needed, version_needs


# --------------------------------------------------------------------------- #
# 逐层核对（纯函数）
# --------------------------------------------------------------------------- #


def _build_first_match_index(
    library_dirs: list[dict[str, Any]],
) -> dict[str, tuple[str, dict[str, Any]]]:
    """按目录搜索顺序建立 文件名 -> (命中目录, 库描述) 索引。

    同名库只保留最先找到的那一个：目录按提交顺序遍历，目录内同名条目
    同样以先出现者为准，后续条目直接遮蔽。
    """
    index: dict[str, tuple[str, dict[str, Any]]] = {}
    for d in library_dirs:
        dir_path = d["path"]
        for lib in d["libraries"]:
            index.setdefault(lib["file"], (dir_path, lib))
    return index


def resolve_dependencies(
    artifact_needed: list[str],
    artifact_version_needs: dict[str, list[str]],
    library_dirs: list[dict[str, Any]],
    artifact_label: str = "artifact",
) -> dict[str, Any]:
    """对选中 ELF 做逐层共享库核对，返回可直接序列化的报告。

    参数
    ----
    artifact_needed:
        产物 DT_NEEDED 库名列表（搜索起点）。
    artifact_version_needs:
        产物对各库的 GNU 版本需求 ``{库名: [版本标签]}``。
    library_dirs:
        目标机库目录清单，按搜索顺序排列；每个目录
        ``{"path": ..., "libraries": [{"file", "provided_versions",
        "needs": [{"file", "versions"}]}]}``。
    artifact_label:
        引用链起点的显示名（通常带产物 SHA256 前缀）。
    """
    index = _build_first_match_index(library_dirs)

    resolved: dict[str, dict[str, Any]] = {}
    edges: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    cycles: list[dict[str, Any]] = []
    expanded: set[str] = set()

    # 队列元素：(被依赖库名, 该引用要求的版本集合, 已走过的节点链)
    # 节点链首元素为产物本身，例如 ["artifact(ab12…)", "libA.so"]。
    queue: deque[tuple[str, list[str], list[str]]] = deque()
    for lib in artifact_needed:
        queue.append(
            (lib, list(artifact_version_needs.get(lib, [])), [artifact_label])
        )

    while queue:
        need_file, want_versions, chain = queue.popleft()
        full_chain = [*chain, need_file]
        hit = index.get(need_file)

        edge: dict[str, Any] = {
            "from": chain[-1],
            "required_file": need_file,
            "required_versions": list(want_versions),
            "found": hit is not None,
            "hit_dir": hit[0] if hit else None,
            "missing_versions": [],
        }

        if hit is None:
            # 缺库：无法继续展开这一支。
            edges.append(edge)
            missing.append(
                {
                    "kind": "missing_library",
                    "file": need_file,
                    "chain": full_chain,
                }
            )
            continue

        hit_dir, lib_spec = hit
        if need_file not in resolved:
            resolved[need_file] = {
                "dir": hit_dir,
                "provided_versions": list(lib_spec.get("provided_versions", [])),
            }

        # 版本需求逐条核对——循环回边也会走到这里，保证每条引用都核对。
        provided = set(lib_spec.get("provided_versions", []))
        for ver in want_versions:
            if ver not in provided:
                edge["missing_versions"].append(ver)
                # 缺版本：标出实际命中的目录（旧库所在位置），不回退搜索。
                missing.append(
                    {
                        "kind": "missing_version",
                        "file": need_file,
                        "required_version": ver,
                        "hit_dir": hit_dir,
                        "chain": full_chain,
                    }
                )
        edges.append(edge)

        if need_file in chain:
            # 回边 -> 循环引用。版本需求已在上方核对；记录环后不再重复展开。
            cycles.append({"file": need_file, "chain": full_chain})
            continue
        if need_file in expanded:
            continue
        expanded.add(need_file)

        for sub in lib_spec.get("needs", []):
            queue.append(
                (sub["file"], list(sub.get("versions", [])), full_chain)
            )

    return {
        "status": "incomplete" if missing else "complete",
        "search_order": [d["path"] for d in library_dirs],
        # 同名库命中结果即“最先找到”的文件，按命中先后排列。
        "resolved_libraries": [
            {"file": name, **info} for name, info in resolved.items()
        ],
        "edges_checked": edges,
        "cycles": cycles,
        "missing": missing,
    }
