"""二级代码检索引擎（rg -> Python 回退）：默认过滤 .gitignore 与常见构建/依赖噪音，显式指定子路径时按需放行。"""

from __future__ import annotations

import os
import re
import shutil
import asyncio
import fnmatch
from pathlib import Path
from collections.abc import Sequence

from gsuid_core.ai_core.planning.workspace import _is_inside, default_sanitized_workspace_env

from .proc import run_isolated_process
from .permissions import get_ceiling_root, validate_raw_path_syntax, check_secret_or_git_guard

# 任何情况都跳过遍历的 VCS 内部目录
_ALWAYS_SKIP_DIRS: frozenset[str] = frozenset({".git", ".hg", ".svn"})

# 默认屏蔽的常见噪音目录（即便仓库未写 .gitignore 也不撑爆上下文；显式指定该路径时仍可查看）
DEFAULT_IGNORE_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "__pycache__",
        ".venv",
        "venv",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".tox",
        ".nox",
        ".eggs",
        ".ipynb_checkpoints",
        "htmlcov",
        ".hypothesis",
        ".uv-cache",
        ".pdm-build",
        "node_modules",
        ".next",
        ".nuxt",
        ".svelte-kit",
        ".parcel-cache",
        ".turbo",
        ".vite",
        ".cache",
        "bower_components",
        "coverage",
        "dist",
        "build",
        "out",
        "target",
        ".gradle",
        "cmake-build-debug",
        "cmake-build-release",
        ".idea",
        ".vscode",
        ".vs",
        ".coder_logs",
        "_pr_review",
    }
)
DEFAULT_IGNORE_DIR_SUFFIXES: tuple[str, ...] = (".egg-info", ".dist-info")
DEFAULT_IGNORE_FILENAMES: frozenset[str] = frozenset(
    {
        ".DS_Store",
        "Thumbs.db",
        "package-lock.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "uv.lock",
        "poetry.lock",
        "pdm.lock",
        "Cargo.lock",
        "composer.lock",
        "Gemfile.lock",
    }
)
DEFAULT_IGNORE_FILE_SUFFIXES: tuple[str, ...] = (
    ".pyc",
    ".pyo",
    ".pyd",
    ".so",
    ".dll",
    ".dylib",
    ".exe",
    ".class",
    ".o",
    ".a",
    ".lib",
    ".wasm",
    ".map",
    ".min.js",
    ".min.css",
    ".bundle.js",
    ".chunk.js",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".ico",
    ".pdf",
    ".zip",
    ".tar",
    ".gz",
    ".7z",
    ".woff",
    ".woff2",
    ".ttf",
    ".otf",
    ".mp3",
    ".mp4",
)

# rg 预剪枝热路径（完整安全拦截由输出阶段统一走 check_secret_or_git_guard 保证）
_RG_FAST_SKIPS: tuple[str, ...] = (
    "!**/.env*",
    "!**/*.db*",
    "!**/*.sqlite*",
    "!**/*.key",
    "!**/*.pem",
    "!data/GsCoder/**",
)
_RG_LINE_RE = re.compile(r"^(.+?)([:-])(\d+)\2(.*)$")
_RG_SINGLE_RE = re.compile(r"^(\d+)([:-])(.*)$")


def is_noise_dir_name(name: str) -> bool:
    return name in DEFAULT_IGNORE_DIRS or name.endswith(DEFAULT_IGNORE_DIR_SUFFIXES)


def is_noise_filename(name: str) -> bool:
    if name in DEFAULT_IGNORE_FILENAMES:
        return True
    low = name.lower()
    return low.endswith(DEFAULT_IGNORE_FILE_SUFFIXES)


def load_gitignore_patterns_sync(root: Path) -> list[tuple[str, bool]]:
    """解析仓库根 .gitignore 简单规则，返回 [(pattern, dir_only)] 供无 rg 回退与目录概览复用。"""
    gi = root / ".gitignore"
    if not gi.is_file():
        return []
    try:
        raw = gi.read_text(encoding="utf-8", errors="replace")[:65536]
    except OSError:
        return []
    out: list[tuple[str, bool]] = []
    for line in raw.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or s.startswith("!"):
            continue
        dir_only = s.endswith("/")
        pat = s.rstrip("/").lstrip("/")
        if pat:
            out.append((pat, dir_only))
    return out


def matches_gitignore(rel_posix: str, name: str, is_dir: bool, patterns: Sequence[tuple[str, bool]]) -> bool:
    for pat, dir_only in patterns:
        if dir_only and not is_dir:
            continue
        if "/" in pat:
            if fnmatch.fnmatch(rel_posix, pat) or fnmatch.fnmatch(rel_posix, f"{pat}/*"):
                return True
        elif fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(rel_posix, pat):
            return True
    return False


def is_ignored_entry(
    rel_posix: str,
    name: str,
    is_dir: bool,
    gi_patterns: Sequence[tuple[str, bool]],
) -> bool:
    if is_dir:
        return is_noise_dir_name(name) or matches_gitignore(rel_posix, name, True, gi_patterns)
    return is_noise_filename(name) or matches_gitignore(rel_posix, name, False, gi_patterns)


def _target_explicitly_enters_ignored(
    rel_target: str,
    is_dir: bool,
    gi_patterns: Sequence[tuple[str, bool]],
) -> tuple[bool, frozenset[str]]:
    """判断调用方是否显式把 path 指进了被屏蔽的噪音/gitignore 路径，返回 (显式放行, 目标路径段集合)。"""
    if rel_target in ("", "."):
        return False, frozenset()
    parts = [p for p in rel_target.replace("\\", "/").split("/") if p and p != "."]
    part_set = frozenset(parts)
    if any(is_noise_dir_name(p) for p in parts):
        return True, part_set
    if not is_dir and parts and is_noise_filename(parts[-1]):
        return True, part_set
    prefix = ""
    for idx, p in enumerate(parts):
        prefix = f"{prefix}/{p}" if prefix else p
        seg_is_dir = is_dir or idx < len(parts) - 1
        if matches_gitignore(prefix, p, seg_is_dir, gi_patterns):
            return True, part_set
    return False, part_set


def _resolve_search_target(
    root: Path,
    rel_path: str,
    exclude_dirs: Sequence[Path] = (),
) -> tuple[Path | None, Path, list[Path], str, bool, list[tuple[str, bool]], str]:
    root_res = root.resolve()
    excl_res = [d.resolve() for d in exclude_dirs]
    clean = rel_path.strip() or "."
    syn_err = validate_raw_path_syntax(clean)
    if syn_err:
        return None, root_res, excl_res, ".", False, [], syn_err
    try:
        target = (root_res / os.path.normpath(clean)).resolve()
    except OSError as exc:
        return None, root_res, excl_res, ".", False, [], f"非法路径：{exc}"
    if not _is_inside(target, root_res):
        return None, root_res, excl_res, ".", False, [], f"搜索路径越界拒绝：{rel_path}"
    if not target.exists():
        return None, root_res, excl_res, ".", False, [], f"搜索目标不存在：{rel_path}"
    sec_err = check_secret_or_git_guard(target, get_ceiling_root(), for_write=False)
    if sec_err:
        return None, root_res, excl_res, ".", False, [], sec_err
    rel_target = "." if target == root_res else target.relative_to(root_res).as_posix()
    gi_patterns = load_gitignore_patterns_sync(root_res)
    return target, root_res, excl_res, rel_target, target.is_dir(), gi_patterns, ""


def _is_allowed_rel_path(norm: str, root_res: Path, ceiling: Path, excl_resolved: Sequence[Path]) -> bool:
    if not norm or validate_raw_path_syntax(norm):
        return False
    cand = (root_res / norm).resolve()
    if not _is_inside(cand, root_res) or any(_is_inside(cand, ex) for ex in excl_resolved):
        return False
    return not check_secret_or_git_guard(cand, ceiling, for_write=False)


def _build_rg_common_flags(
    root_res: Path,
    rel_target: str,
    glob_pattern: str,
    excl_resolved: Sequence[Path],
    *,
    explicit_ignored: bool,
    target_parts: frozenset[str],
    is_dir: bool,
) -> list[str]:
    flags: list[str] = []
    if explicit_ignored or not is_dir:
        flags.append("--no-ignore-vcs")
    for g in _RG_FAST_SKIPS:
        flags.extend(["-g", g])
    for skip_d in DEFAULT_IGNORE_DIRS:
        if skip_d not in _ALWAYS_SKIP_DIRS and skip_d in target_parts:
            continue
        flags.extend(["-g", f"!**/{skip_d}/**", "-g", f"!{skip_d}/**"])
    for suf in DEFAULT_IGNORE_DIR_SUFFIXES:
        if not any(p.endswith(suf) for p in target_parts):
            flags.extend(["-g", f"!**/*{suf}/**", "-g", f"!*{suf}/**"])
    if not explicit_ignored and is_dir:
        for fname in DEFAULT_IGNORE_FILENAMES:
            flags.extend(["-g", f"!**/{fname}", "-g", f"!{fname}"])
        for suf in DEFAULT_IGNORE_FILE_SUFFIXES:
            flags.extend(["-g", f"!**/*{suf}", "-g", f"!*{suf}"])
    if glob_pattern.strip():
        flags.extend(["-g", glob_pattern.strip()])
    for ex in excl_resolved:
        if _is_inside(ex, root_res) and ex != root_res:
            flags.extend(["-g", f"!{ex.relative_to(root_res).as_posix()}/**"])
    return flags


def _filter_rel_lines_sync(raw_out: str, root_res: Path, excl_resolved: Sequence[Path]) -> list[str]:
    ceiling = get_ceiling_root()
    out = [
        norm
        for line in raw_out.splitlines()
        if (norm := line.strip().replace("\\", "/")) and _is_allowed_rel_path(norm, root_res, ceiling, excl_resolved)
    ]
    out.sort()
    return out


def _filter_rg_grep_lines_sync(
    raw_out: str,
    root_res: Path,
    excl_resolved: Sequence[Path],
    target_rel_file: str = "",
) -> list[str]:
    ceiling = get_ceiling_root()
    out: list[str] = []
    last_allowed = False
    for raw_ln in raw_out.splitlines():
        if not raw_ln.strip():
            continue
        if raw_ln == "--":
            if last_allowed and out and out[-1] != "--":
                out.append("--")
            continue
        m = _RG_LINE_RE.match(raw_ln)
        if m is not None:
            raw_fp, sep, line_no, snippet = m.group(1), m.group(2), m.group(3), m.group(4)
            cand_fp = (root_res / raw_fp).resolve()
            norm_fp = (
                target_rel_file.replace("\\", "/")
                if (not cand_fp.exists() and target_rel_file and target_rel_file != ".")
                else raw_fp.replace("\\", "/")
            )
        elif target_rel_file and target_rel_file != ".":
            m_single = _RG_SINGLE_RE.match(raw_ln)
            if m_single is None:
                continue
            norm_fp = target_rel_file.replace("\\", "/")
            line_no, sep, snippet = m_single.group(1), m_single.group(2), m_single.group(3)
        else:
            last_allowed = False
            continue
        if not _is_allowed_rel_path(norm_fp, root_res, ceiling, excl_resolved):
            last_allowed = False
            continue
        last_allowed = True
        out.append(f"{norm_fp}{sep}{line_no}{sep}{snippet[:300]}")
    if out and out[-1] == "--":
        out.pop()
    return out


def _python_walk_files(
    root: Path,
    target: Path,
    glob_pattern: str,
    cap: int,
    exclude_dirs: Sequence[Path] = (),
    *,
    gi_patterns: Sequence[tuple[str, bool]] = (),
    explicit_ignored: bool = False,
) -> tuple[list[str], bool]:
    root_res = root.resolve()
    ceiling = get_ceiling_root()
    excl_res = [d.resolve() for d in exclude_dirs]

    def _match_glob(rel: str, fname: str) -> bool:
        return not glob_pattern or fnmatch.fnmatch(rel, glob_pattern) or fnmatch.fnmatch(fname, glob_pattern)

    if target.is_file():
        t_res = target.resolve()
        if not _is_inside(t_res, root_res) or any(_is_inside(t_res, ex) for ex in excl_res):
            return [], False
        if check_secret_or_git_guard(t_res, ceiling, for_write=False):
            return [], False
        rel = t_res.relative_to(root_res).as_posix()
        return ([rel], False) if _match_glob(rel, target.name) else ([], False)

    items: list[str] = []
    for dirpath, dirnames, filenames in os.walk(str(target), followlinks=False):
        cur_dir = Path(dirpath).resolve()
        if not _is_inside(cur_dir, root_res) or any(_is_inside(cur_dir, ex) for ex in excl_res):
            dirnames[:] = []
            continue
        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            if d in _ALWAYS_SKIP_DIRS or is_noise_dir_name(d):
                continue
            sub_p = Path(dirpath) / d
            if sub_p.is_symlink():
                continue
            sub_res = sub_p.resolve()
            if not _is_inside(sub_res, root_res) or any(_is_inside(sub_res, ex) for ex in excl_res):
                continue
            if check_secret_or_git_guard(sub_res, ceiling, for_write=False):
                continue
            sub_rel = sub_res.relative_to(root_res).as_posix()
            if not explicit_ignored and matches_gitignore(sub_rel, d, True, gi_patterns):
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            if not explicit_ignored and is_noise_filename(fname):
                continue
            raw_f = Path(dirpath) / fname
            if raw_f.is_symlink():
                continue
            full = raw_f.resolve()
            if (
                not _is_inside(full, root_res)
                or any(_is_inside(full, ex) for ex in excl_res)
                or check_secret_or_git_guard(full, ceiling, for_write=False)
            ):
                continue
            try:
                rel = full.relative_to(root_res).as_posix()
            except (OSError, ValueError):
                continue
            if not explicit_ignored and matches_gitignore(rel, fname, False, gi_patterns):
                continue
            if _match_glob(rel, fname):
                items.append(rel)
                if len(items) >= cap:
                    return items, True
    return items, False


async def list_workspace_files(
    root: Path,
    rel_path: str = ".",
    glob_pattern: str = "",
    max_results: int = 1000,
    exclude_dirs: Sequence[Path] = (),
) -> str:
    """列出工作区内的文件路径（默认跳过 .gitignore 与常见噪音目录/文件，显式指定子路径时按需放行）。"""
    target, root_res, excl_res, rel_target, is_dir, gi_patterns, err = await asyncio.to_thread(
        _resolve_search_target, root, rel_path, exclude_dirs
    )
    if target is None:
        return f"错误：{err}"

    explicit_ignored, target_parts = _target_explicitly_enters_ignored(rel_target, is_dir, gi_patterns)
    rg_bin = shutil.which("rg")
    matched: list[str] = []
    truncated = False
    rg_ran_clean = False

    if rg_bin and is_dir:
        cmd = [
            rg_bin,
            "--files",
            *_build_rg_common_flags(
                root_res,
                rel_target,
                glob_pattern,
                excl_res,
                explicit_ignored=explicit_ignored,
                target_parts=target_parts,
                is_dir=is_dir,
            ),
            rel_target,
        ]
        code, out, _, _ = await run_isolated_process(
            argv=cmd, cwd=root, env=default_sanitized_workspace_env(), timeout=30.0
        )
        if code in (0, 1):
            rg_ran_clean = True
            if code == 0 and out.strip():
                lines = await asyncio.to_thread(_filter_rel_lines_sync, out, root_res, excl_res)
                truncated = len(lines) > max_results
                matched = lines[:max_results]

    if not rg_ran_clean and not matched:
        matched, truncated = await asyncio.to_thread(
            _python_walk_files,
            root,
            target,
            glob_pattern.strip(),
            max_results,
            excl_res,
            gi_patterns=gi_patterns,
            explicit_ignored=explicit_ignored,
        )

    if not matched:
        return f"在 `{rel_target}` 下未找到匹配文件。"
    body = "\n".join(matched)
    if truncated:
        body += f"\n…[结果已达上限 {max_results} 个文件，请传更具体的 path 或 glob_pattern 缩小范围]"
    return body


def _python_grep(
    root: Path,
    target: Path,
    pattern: str,
    glob_pattern: str,
    *,
    context_lines: int,
    literal: bool,
    ignore_case: bool,
    max_lines: int,
    exclude_dirs: Sequence[Path] = (),
    gi_patterns: Sequence[tuple[str, bool]] = (),
    explicit_ignored: bool = False,
) -> tuple[list[str], str]:
    try:
        expr = re.compile(re.escape(pattern) if literal else pattern, re.IGNORECASE if ignore_case else 0)
    except re.error as exc:
        return [], f"正则表达式无效：{exc}"

    files, _ = _python_walk_files(
        root,
        target,
        glob_pattern,
        cap=5000,
        exclude_dirs=exclude_dirs,
        gi_patterns=gi_patterns,
        explicit_ignored=explicit_ignored,
    )
    out_lines: list[str] = []
    ctx_n = max(0, min(context_lines, 20))
    for rel in files:
        fpath = root / rel
        try:
            if fpath.stat().st_size > 2 * 1024 * 1024:
                continue
            raw_bytes = fpath.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw_bytes[:1024]:
            continue
        src_lines = raw_bytes.decode("utf-8", errors="replace").splitlines()
        hit_indices = [idx for idx, ln in enumerate(src_lines) if expr.search(ln) is not None]
        if not hit_indices:
            continue
        shown: set[int] = set()
        for h_idx in hit_indices:
            for cur in range(max(0, h_idx - ctx_n), min(len(src_lines), h_idx + ctx_n + 1)):
                if cur in shown:
                    continue
                shown.add(cur)
                sep = ":" if cur == h_idx else "-"
                out_lines.append(f"{rel}{sep}{cur + 1}{sep}{src_lines[cur][:300]}")
                if len(out_lines) >= max_lines:
                    return out_lines, ""
    return out_lines, ""


async def grep_workspace_files(
    root: Path,
    pattern: str,
    rel_path: str = ".",
    glob_pattern: str = "",
    *,
    context_lines: int = 2,
    literal: bool = False,
    ignore_case: bool = False,
    max_lines: int = 1000,
    exclude_dirs: Sequence[Path] = (),
) -> str:
    """在工作区内搜索代码文本或正则表达式（默认过滤 .gitignore 与常见噪音，显式指定路径可检索）。"""
    if not pattern:
        return "错误：pattern 不能为空"
    target, root_res, excl_res, rel_target, is_dir, gi_patterns, err = await asyncio.to_thread(
        _resolve_search_target, root, rel_path, exclude_dirs
    )
    if target is None:
        return f"错误：{err}"
    if not literal:
        try:
            re.compile(pattern)
        except re.error as exc:
            return f"错误：正则表达式无效：{exc}"

    explicit_ignored, target_parts = _target_explicitly_enters_ignored(rel_target, is_dir, gi_patterns)
    ctx_n = max(0, min(context_lines, 20))
    rg_bin = shutil.which("rg")
    out_lines: list[str] = []
    rg_handled = False

    if rg_bin:
        cmd = [
            rg_bin,
            "-n",
            "--no-heading",
            "--with-filename",
            "--color",
            "never",
            "--max-columns",
            "300",
            *_build_rg_common_flags(
                root_res,
                rel_target,
                glob_pattern,
                excl_res,
                explicit_ignored=explicit_ignored,
                target_parts=target_parts,
                is_dir=is_dir,
            ),
        ]
        if ctx_n > 0:
            cmd.extend(["-C", str(ctx_n)])
        if literal:
            cmd.append("-F")
        if ignore_case:
            cmd.append("-i")
        cmd.extend(["--", pattern, rel_target])
        code, out, _, _ = await run_isolated_process(
            argv=cmd, cwd=root, env=default_sanitized_workspace_env(), timeout=30.0
        )
        if code in (0, 1):
            rg_handled = True
            if code == 0 and out.strip():
                out_lines = await asyncio.to_thread(
                    _filter_rg_grep_lines_sync, out, root_res, excl_res, "" if is_dir else rel_target
                )

    if not rg_handled:
        py_hits, py_err = await asyncio.to_thread(
            _python_grep,
            root,
            target,
            pattern,
            glob_pattern.strip(),
            context_lines=ctx_n,
            literal=literal,
            ignore_case=ignore_case,
            max_lines=max_lines + 1,
            exclude_dirs=excl_res,
            gi_patterns=gi_patterns,
            explicit_ignored=explicit_ignored,
        )
        if py_err:
            return f"错误：{py_err}"
        out_lines = py_hits

    if not out_lines:
        return f"未找到匹配 `{pattern}` 的内容（范围：`{rel_target}`）。"
    truncated = len(out_lines) > max_lines
    body = "\n".join(out_lines[:max_lines])
    if truncated:
        body += f"\n…[搜索结果已截断至前 {max_lines} 行，请缩小 path/glob_pattern 或收紧关键词]"
    return body
