#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""期末四门题库轻量同步校验与打包脚本（零重型构建器）。

默认纯只读校验：
  1. 调用 node --check 校验四门 HTML 内联 <script> 语法；
  2. 校验四门核心 JSON 变量题量基线与计算思维 MOCK_PAPERS 索引/分值完整性；
  3. 扫描禁词与内部残留（显式保护百度网盘链接与提取码 1111 不被列为禁词）；
  4. 计算并输出发布白名单文件的 SHA-256 哈希清单；
  5. 检测根 sw.js 的 cache-first 缓存策略并打印风险提醒（绝不自动修改原文件）。

可选参数：
  --pack-zip <输出路径>  全部校验通过后，仅打包 manifest.json 白名单文件（不覆盖原文件）。
  --force                仅允许覆盖已存在的 --pack-zip 目标文件（仍禁止覆盖仓库内源文件）。
  --json <输出路径>      导出完整校验报告与 SHA-256 哈希清单 JSON。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any


SCRIPT_RE = re.compile(r"<script\b([^>]*)>(.*?)</script>", re.IGNORECASE | re.DOTALL)
SRC_ATTR_RE = re.compile(r"\bsrc\s*=", re.IGNORECASE)
TEXT_EXTS = {".html", ".htm", ".js", ".mjs", ".css", ".json", ".md", ".txt"}


def extract_js_json_var(source: str, var_name: str) -> Any:
    """从 JS 源码中按括号深度提取 `var/let/const <name> = <JSON>;` 的对象或数组。"""
    m = re.search(rf"\b(?:var|const|let)\s+{re.escape(var_name)}\s*=\s*", source)
    if not m:
        raise ValueError(f"未找到变量定义: {var_name}")

    i = m.end()
    n = len(source)
    while i < n and source[i].isspace():
        i += 1
    if i >= n or source[i] not in "[{":
        raise ValueError(f"变量 {var_name} 起始不是 JSON 数组或对象")

    start = i
    depth = 0
    in_str: str | None = None
    escaped = False

    while i < n:
        ch = source[i]
        if in_str is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_str:
                in_str = None
        else:
            if ch in ('"', "'"):
                in_str = ch
            elif ch in "[{":
                depth += 1
            elif ch in "]}":
                depth -= 1
                if depth == 0:
                    return json.loads(source[start : i + 1])
        i += 1

    raise ValueError(f"变量 {var_name} 括号未闭合")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def check_html_scripts(html_path: Path, node_bin: str) -> tuple[list[dict[str, Any]], list[str]]:
    raw = html_path.read_text(encoding="utf-8")
    details: list[dict[str, Any]] = []
    errors: list[str] = []

    matches = list(SCRIPT_RE.finditer(raw))
    if not matches:
        errors.append(f"{html_path.name}: 未检测到任何 <script> 标签")
        return details, errors

    with tempfile.TemporaryDirectory(prefix="xjg_check_") as tmpdir:
        for idx, m in enumerate(matches):
            attrs = m.group(1) or ""
            body = m.group(2) or ""
            start_line = raw[: m.start()].count("\n") + 1
            if SRC_ATTR_RE.search(attrs) or not body.strip():
                details.append(
                    {"index": idx, "line": start_line, "status": "skipped", "chars": len(body)}
                )
                continue

            js_file = Path(tmpdir) / f"{html_path.parent.name}_{idx}.js"
            js_file.write_text(body, encoding="utf-8")
            proc = subprocess.run(
                [node_bin, "--check", str(js_file)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            if proc.returncode == 0:
                details.append(
                    {"index": idx, "line": start_line, "status": "ok", "chars": len(body)}
                )
            else:
                msg = (proc.stderr or proc.stdout).strip().splitlines()
                brief = " | ".join(msg[:4]) if msg else f"exit={proc.returncode}"
                details.append(
                    {
                        "index": idx,
                        "line": start_line,
                        "status": "error",
                        "chars": len(body),
                        "error": brief,
                    }
                )
                errors.append(f"{html_path.name} <script[{idx}]> (L{start_line}) 语法错误: {brief}")

    return details, errors


def check_course_baselines(
    root: Path, courses_cfg: dict[str, Any]
) -> tuple[dict[str, Any], list[str], list[str]]:
    stats: dict[str, Any] = {}
    errors: list[str] = []
    warnings: list[str] = []

    def expect_eq(course: str, label: str, actual: Any, expected: Any) -> None:
        if actual != expected:
            errors.append(f"[{course}] {label} 实测={actual}，基线预期={expected}")

    # 1. history
    if "history" in courses_cfg:
        cfg = courses_cfg["history"]
        p = root / cfg["path"]
        raw = p.read_text(encoding="utf-8")
        exp = cfg["expected"]
        choice = extract_js_json_var(raw, "CHOICE")
        subj = extract_js_json_var(raw, "SUBJ")
        know = extract_js_json_var(raw, "KNOW")
        meta = know.get("meta", {}) if isinstance(know, dict) else {}
        s = {
            "choice": len(choice),
            "subj": len(subj),
            "total": len(choice) + len(subj),
            "know_total_points": meta.get("total_points"),
            "know_timeline_events": meta.get("timeline_events"),
        }
        stats["history"] = s
        expect_eq("history", "CHOICE", s["choice"], exp["CHOICE"])
        expect_eq("history", "SUBJ", s["subj"], exp["SUBJ"])
        expect_eq("history", "total", s["total"], exp["total"])
        expect_eq("history", "KNOW.meta.total_points", s["know_total_points"], exp["know_total_points"])
        expect_eq("history", "KNOW.meta.timeline_events", s["know_timeline_events"], exp["know_timeline_events"])

    # 2. quiz
    if "quiz" in courses_cfg:
        cfg = courses_cfg["quiz"]
        p = root / cfg["path"]
        raw = p.read_text(encoding="utf-8")
        exp = cfg["expected"]
        questions = extract_js_json_var(raw, "QUESTIONS")
        fills = extract_js_json_var(raw, "FILLS")
        mock_papers = extract_js_json_var(raw, "MOCK_PAPERS")
        fill_topic = extract_js_json_var(raw, "FILL_TOPIC")

        oob = 0
        dup = 0
        score_issues: list[str] = []
        ids = [mp.get("id") for mp in mock_papers]
        for mp in mock_papers:
            qs = mp.get("qs", [])
            seen: set[str] = set()
            c_cnt = 0
            f_cnt = 0
            score_sum = 0
            for it in qs:
                t = it.get("t")
                score_sum += it.get("score", 0)
                if t == "c":
                    c_cnt += 1
                    qi = it.get("qi")
                    if not isinstance(qi, int) or qi < 0 or qi >= len(questions):
                        oob += 1
                    key = f"c:{qi}"
                elif t == "f":
                    f_cnt += 1
                    fi = it.get("fi")
                    if not isinstance(fi, int) or fi < 0 or fi >= len(fills):
                        oob += 1
                    key = f"f:{fi}"
                else:
                    oob += 1
                    key = f"u:{it}"
                if key in seen:
                    dup += 1
                seen.add(key)
            if (
                c_cnt != exp["mock_paper_choice"]
                or f_cnt != exp["mock_paper_fill"]
                or score_sum != exp["mock_paper_score"]
            ):
                score_issues.append(f"卷{mp.get('id')}(c={c_cnt},f={f_cnt},分={score_sum})")

        s = {
            "questions": len(questions),
            "fills": len(fills),
            "total": len(questions) + len(fills),
            "fill_topic_len": len(fill_topic),
            "mock_papers": len(mock_papers),
            "mock_ids": ids,
            "mock_oob": oob,
            "mock_dup": dup,
        }
        stats["quiz"] = s
        expect_eq("quiz", "QUESTIONS", s["questions"], exp["QUESTIONS"])
        expect_eq("quiz", "FILLS", s["fills"], exp["FILLS"])
        expect_eq("quiz", "total", s["total"], exp["total"])
        expect_eq("quiz", "MOCK_PAPERS 数量", s["mock_papers"], exp["mock_papers"])
        expected_ids = list(range(exp["mock_id_min"], exp["mock_id_max"] + 1))
        if ids != expected_ids:
            errors.append(f"[quiz] MOCK_PAPERS ID={ids}，预期={expected_ids}")
        if oob:
            errors.append(f"[quiz] MOCK_PAPERS 存在 {oob} 处越界或未知题型引用")
        if dup:
            errors.append(f"[quiz] MOCK_PAPERS 存在 {dup} 处卷内重复题号")
        if score_issues:
            errors.append(f"[quiz] MOCK_PAPERS 题量或总分异常: {', '.join(score_issues)}")
        if len(fill_topic) != len(fills):
            warnings.append(
                f"[quiz] FILL_TOPIC 长度 {len(fill_topic)} 与 FILLS 长度 {len(fills)} 不一致（下标 {len(fill_topic)} 起未纳入专项练）"
            )

    # 3. military
    if "military" in courses_cfg:
        cfg = courses_cfg["military"]
        p = root / cfg["path"]
        raw = p.read_text(encoding="utf-8")
        exp = cfg["expected"]
        data = extract_js_json_var(raw, "DATA")
        kp = extract_js_json_var(raw, "KP")
        kp_count = sum(len(ch.get("items", [])) for ch in kp)
        s = {
            "chapters": len(data.get("chapters", [])),
            "questions": len(data.get("questions", [])),
            "kp_items": kp_count,
        }
        stats["military"] = s
        expect_eq("military", "chapters", s["chapters"], exp["chapters"])
        expect_eq("military", "questions", s["questions"], exp["questions"])
        expect_eq("military", "kp_items", s["kp_items"], exp["kp_items"])

    # 4. policy
    if "policy" in courses_cfg:
        cfg = courses_cfg["policy"]
        p = root / cfg["path"]
        raw = p.read_text(encoding="utf-8")
        exp = cfg["expected"]
        questions = extract_js_json_var(raw, "QUESTIONS")
        s = {"questions": len(questions)}
        stats["policy"] = s
        expect_eq("policy", "QUESTIONS", s["questions"], exp["QUESTIONS"])

    return stats, errors, warnings


def inspect_sw(sw_path: Path) -> dict[str, Any]:
    if not sw_path.exists():
        return {"exists": False, "cache_name": None, "cache_first": False, "html_network_first": False}
    txt = sw_path.read_text(encoding="utf-8", errors="replace")
    m_cache = re.search(r"var\s+CACHE\s*=\s*['\"]([^'\"]+)['\"]", txt)
    cache_name = m_cache.group(1) if m_cache else None
    html_network_first = bool(
        re.search(r"isHtml|mode\s*===\s*['\"]navigate['\"]", txt)
        and re.search(r"fetch\s*\(\s*e\.request\s*\)\s*\.then", txt)
    )
    has_match_first = bool(re.search(r"caches\.match\s*\([\s\S]{0,120}\breturn\s+r\s*\|\|\s*fetch\s*\(", txt))
    caches_all_get = bool(re.search(r"caches\.open\(CACHE\)[\s\S]{0,80}c\.put\(e\.request", txt))
    return {
        "exists": True,
        "cache_name": cache_name,
        "html_network_first": html_network_first,
        "cache_first": has_match_first and not html_network_first,
        "caches_all_get": caches_all_get,
    }


def list_unlisted_files(root: Path, publish_set: set[str], ignored_dirs: set[str]) -> list[str]:
    unlisted: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in sorted(dirnames) if d not in ignored_dirs]
        for fn in sorted(filenames):
            rel = (Path(dirpath) / fn).relative_to(root).as_posix()
            if rel not in publish_set:
                unlisted.append(rel)
    return unlisted


def pack_zip_safe(
    root: Path,
    publish_files: list[str],
    out_zip: Path,
    force: bool,
) -> tuple[Path, int, str]:
    out_zip = out_zip.resolve()
    root_resolved = root.resolve()
    publish_abs = {(root_resolved / rel).resolve() for rel in publish_files}

    if out_zip in publish_abs:
        raise RuntimeError(f"拒绝打包：输出路径与仓库发布源文件冲突: {out_zip}")
    if out_zip.exists() and not force:
        raise RuntimeError(f"拒绝覆盖已存在的压缩包: {out_zip}（如需覆盖请显式加 --force）")

    out_zip.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix="xjg_pack_", suffix=".zip", dir=str(out_zip.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for rel in publish_files:
                src = root_resolved / rel
                zf.write(src, arcname=rel)
        with zipfile.ZipFile(tmp_path, "r") as zf:
            bad = zf.testzip()
            if bad is not None:
                raise RuntimeError(f"压缩包完整性校验失败，损坏条目: {bad}")
            count = len(zf.namelist())
        os.replace(tmp_path, out_zip)
        return out_zip, count, sha256_file(out_zip)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="xuanji-ge 期末四门题库轻量校验与打包脚本")
    parser.add_argument("--manifest", type=Path, default=Path(__file__).with_name("manifest.json"))
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    parser.add_argument("--pack-zip", type=Path, default=None, help="全部校验通过后打包白名单文件到指定 ZIP")
    parser.add_argument("--force", action="store_true", help="允许覆盖已存在的 --pack-zip 目标文件")
    parser.add_argument("--json", type=Path, default=None, help="导出完整 JSON 报告路径")
    args = parser.parse_args()

    manifest_path = args.manifest.resolve()
    root = args.root.resolve()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    errors: list[str] = []
    warnings: list[str] = []

    # 保护规则：禁止将百度网盘链接/提取码/1111 误配进 forbidden_terms
    forbidden_terms: list[str] = manifest.get("forbidden_terms", [])
    warn_terms: list[str] = manifest.get("warn_terms", [])
    excluded_terms: list[str] = manifest.get("excluded_from_forbidden", [])
    for bad in forbidden_terms:
        for kept in excluded_terms:
            if kept.lower() in bad.lower() or bad.lower() in kept.lower():
                errors.append(f"配置错误：forbidden_terms 误包含受保护关键词 {kept!r}（冲突项：{bad!r}）")

    node_bin = shutil.which("node")
    if not node_bin:
        errors.append("未找到 node 可执行文件，无法执行 <script> 语法校验")

    # 1. 发布白名单文件存在性 + SHA-256
    publish_files: list[str] = manifest.get("publish_files", [])
    file_hashes: list[dict[str, Any]] = []
    for rel in publish_files:
        p = root / rel
        if not p.exists():
            errors.append(f"缺少发布文件: {rel}")
            continue
        size = p.stat().st_size
        if size == 0:
            errors.append(f"发布文件为空: {rel}")
        file_hashes.append({"path": rel, "bytes": size, "sha256": sha256_file(p)})

    # 2. 四门 HTML <script> 语法校验
    script_results: dict[str, Any] = {}
    if node_bin:
        for key, cfg in manifest.get("courses", {}).items():
            p = root / cfg["path"]
            if not p.exists():
                continue
            details, s_errs = check_html_scripts(p, node_bin)
            script_results[key] = details
            errors.extend(s_errs)

    # 3. 核心 JSON 题量基线与 MOCK_PAPERS 完整性
    baseline_stats: dict[str, Any] = {}
    try:
        baseline_stats, b_errs, b_warns = check_course_baselines(root, manifest.get("courses", {}))
        errors.extend(b_errs)
        warnings.extend(b_warns)
    except Exception as exc:
        errors.append(f"题量基线解析异常: {exc}")

    # 4. 禁词扫描 + 提示词扫描
    forbidden_hits: list[dict[str, Any]] = []
    warn_hits: list[dict[str, Any]] = []
    for rel in publish_files:
        p = root / rel
        if not p.exists() or p.suffix.lower() not in TEXT_EXTS:
            continue
        txt = p.read_text(encoding="utf-8", errors="replace")
        for term in forbidden_terms:
            cnt = txt.count(term)
            if cnt:
                forbidden_hits.append({"path": rel, "term": term, "count": cnt})
                errors.append(f"禁词命中 [{rel}]: {term!r} × {cnt}")
        for term in warn_terms:
            cnt = txt.count(term)
            if cnt:
                warn_hits.append({"path": rel, "term": term, "count": cnt})

    # 5. 受保护内容确认（百度网盘与提取码 1111）
    allowlist_status: list[dict[str, Any]] = []
    for item in manifest.get("allowlist_kept", []):
        p = root / item["path"]
        ok = True
        missing: list[str] = []
        if not p.exists():
            ok = False
            missing = list(item.get("must_contain", []))
        else:
            txt = p.read_text(encoding="utf-8", errors="replace")
            for needle in item.get("must_contain", []):
                if needle not in txt:
                    ok = False
                    missing.append(needle)
        allowlist_status.append({"path": item["path"], "ok": ok, "missing": missing})
        if not ok:
            errors.append(f"受保护内容缺失 [{item['path']}]: {missing}")

    # 6. 未列清单文件提示 & sw.js 风险评估
    ignored_dirs = set(manifest.get("ignored_repo_dirs", [".git", "scripts", "_backup"]))
    unlisted = list_unlisted_files(root, set(publish_files), ignored_dirs)
    for rel in unlisted:
        warnings.append(f"仓库内存在未列入 publish_files 的文件: {rel}")

    sw_info = inspect_sw(root / manifest.get("sw_file", "sw.js"))

    # 7. 打印精炼报告
    print("=== xuanji-ge 轻量同步校验报告（只读） ===")
    print(f"仓库根目录: {root}")
    print("\n[1] 四门 HTML <script> 语法校验 (node --check)")
    for key, details in script_results.items():
        ok_n = sum(1 for d in details if d["status"] == "ok")
        err_n = sum(1 for d in details if d["status"] == "error")
        mark = "OK" if err_n == 0 else "FAIL"
        print(f"  - {key:8s}: {mark} ({ok_n} 个内联脚本通过, {err_n} 个失败)")

    print("\n[2] 核心 JSON 题量基线")
    if "history" in baseline_stats:
        h = baseline_stats["history"]
        print(
            f"  - history : 选择 {h['choice']} + 主观 {h['subj']} = {h['total']} | 知识点 {h['know_total_points']} | 年表 {h['know_timeline_events']}"
        )
    if "quiz" in baseline_stats:
        q = baseline_stats["quiz"]
        print(
            f"  - quiz    : 选择 {q['questions']} + 填空 {q['fills']} = {q['total']} | 模拟卷 {q['mock_papers']} 套 ({q['mock_ids'][0]}–{q['mock_ids'][-1]}) | 越界 {q['mock_oob']} / 重复 {q['mock_dup']} | FILL_TOPIC {q['fill_topic_len']}"
        )
    if "military" in baseline_stats:
        m = baseline_stats["military"]
        print(f"  - military: {m['chapters']} 章 | 题目 {m['questions']} | 知识点 {m['kp_items']}")
    if "policy" in baseline_stats:
        po = baseline_stats["policy"]
        print(f"  - policy  : 题目 {po['questions']}")

    print("\n[3] 禁词扫描与受保护链接")
    print(f"  - 禁词命中: {len(forbidden_hits)} 处")
    for hit in forbidden_hits:
        print(f"      ! {hit['path']} -> {hit['term']!r} × {hit['count']}")
    for st in allowlist_status:
        print(f"  - 受保护内容 [{st['path']}]: {'OK（网盘链接与提取码 1111 完整保留）' if st['ok'] else 'MISSING ' + str(st['missing'])}")
    if warn_hits:
        print(f"  - 提示词统计（不阻断，共 {len(warn_hits)} 项）:")
        for wh in warn_hits:
            print(f"      * {wh['path']} -> {wh['term']!r} × {wh['count']}")

    print("\n[4] SHA-256 发布哈希清单")
    for fh in file_hashes:
        print(f"  {fh['sha256']}  {fh['bytes']:>9d} B  {fh['path']}")

    print("\n[5] 根 sw.js 缓存风险提醒（仅评估，不改动）")
    if sw_info["exists"]:
        print(f"  - CACHE 版本: {sw_info['cache_name']}")
        if sw_info.get("html_network_first"):
            print("  - 状态: OK（HTML 导航已采用 network-first，断网回退缓存；静态资源保留 cache-first）")
        elif sw_info["cache_first"]:
            print(
                "  - 风险: 根 sw.js 为 cache-first（先查 caches.match，且 caches_all_get="
                f"{sw_info['caches_all_get']}）。若用户已安装玄机阁根 PWA，访问 /xuanji-ge/history/、"
                "/xuanji-ge/quiz/ 等子路径可能长期命中旧缓存，除非递增 CACHE 版本或改为 HTML network-first。"
            )
            print("  - 建议: 当前先不动根 sw.js；若后续要彻底避免题库更新卡旧版，建议将同源 HTML 导航请求改为 network-first（失败回退缓存）并递增 CACHE 版本号。")
        else:
            print("  - 状态: 未检测到典型 cache-first 阻断模式。")
    else:
        print("  - 未找到 sw.js")

    if warnings:
        print(f"\n[警告] {len(warnings)} 条:")
        for w in warnings:
            print(f"  - {w}")

    if errors:
        print(f"\n[失败] 共 {len(errors)} 条错误:")
        for e in errors:
            print(f"  - {e}")

    report = {
        "ok": len(errors) == 0,
        "root": str(root),
        "scripts": script_results,
        "baselines": baseline_stats,
        "forbidden_hits": forbidden_hits,
        "warn_hits": warn_hits,
        "allowlist_status": allowlist_status,
        "files": file_hashes,
        "unlisted_files": unlisted,
        "sw_info": sw_info,
        "warnings": warnings,
        "errors": errors,
    }

    pack_info: dict[str, Any] | None = None
    if args.pack_zip is not None:
        if errors:
            print("\n[打包已中止] 校验存在错误，拒绝打包过期或带问题的版本。")
        else:
            zpath, zcnt, zsha = pack_zip_safe(root, publish_files, args.pack_zip, args.force)
            zsize = zpath.stat().st_size
            pack_info = {"path": str(zpath), "entries": zcnt, "bytes": zsize, "sha256": zsha}
            report["pack_zip"] = pack_info
            print(f"\n[打包完成] {zpath}")
            print(f"  - 条目数: {zcnt}（仅白名单，不含 .git/scripts/_backup） | 大小: {zsize} B | SHA-256: {zsha}")

    if args.json is not None:
        args.json.resolve().parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n[JSON 报告] 已写入 {args.json.resolve()}")

    return 0 if len(errors) == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
