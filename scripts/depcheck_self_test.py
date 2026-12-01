#!/usr/bin/env python3
"""共享库依赖核对 API 的端到端自测（仅标准库，建议 `python3 -I` 运行）。

覆盖场景：
  1. 受理选择：摘要匹配才受理；无产物 409、摘要不匹配 409、未知发布号 404；
  2. 完整核对：DT_NEEDED + GNU 版本需求逐层满足 -> complete，回显选中 SHA256；
  3. 同名库遮蔽：搜索顺序中第一个命中即定案，后面目录里更新的同名库不回退；
     缺版本时报告 hit_dir（旧库目录）与引用链；
  4. 缺库：报告 missing_library 与完整引用链；
  5. 循环引用：可终止、检测出环，且回边上每条版本需求都被核对；
  6. 核对期间换稿（核心）：DEPCHECK_DELAY_SECONDS 在途窗口内换稿（旧产物被
     删除），报告仍以受理时选中的文件为准并给出其 SHA256；
  7. 输入校验：非法摘要、库名含路径分隔符被拒。

用法：
  python3 -I scripts/depcheck_self_test.py [--base-url URL]
不带 --base-url 时脚本自行用 uvicorn 在临时端口启动服务并在结束后清理，
第三方库目录可用 VERIFY_SELFTEST_PYLIBS 指定（与 self_test.py 相同约定）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SAMPLES = ROOT / "samples"

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name} {detail}")


def http(method: str, url: str, data: bytes | None = None,
         filename: str | None = None) -> tuple[int, object]:
    if data is None:
        req = urllib.request.Request(url, method=method)
    else:
        boundary = "----depcheck-boundary-9f3a"
        body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="source"; '
            f'filename="{filename or "source.c"}"\r\n'
            "Content-Type: text/x-c\r\n\r\n"
        ).encode() + data + f"\r\n--{boundary}--\r\n".encode()
        req = urllib.request.Request(
            url, data=body, method=method,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def jget(url: str) -> tuple[int, dict]:
    code, raw = http("GET", url)
    return code, json.loads(raw.decode()) if raw else {}


def post_json(url: str, payload: dict) -> tuple[int, dict]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


def upload(base: str, rid: str, source_path: Path) -> tuple[int, dict]:
    code, raw = http("POST", f"{base}/releases/{rid}/source",
                     data=source_path.read_bytes(), filename=source_path.name)
    return code, json.loads(raw.decode())


def wait_status(base: str, rid: str, want: set[str], timeout: float = 60.0) -> dict:
    deadline = time.monotonic() + timeout
    last: dict = {}
    while time.monotonic() < deadline:
        _, raw = http("GET", f"{base}/releases/{rid}")
        last = json.loads(raw.decode())
        if last.get("status") in want:
            return last
        time.sleep(0.15)
    raise AssertionError(f"等待状态 {want} 超时：{json.dumps(last, ensure_ascii=False)[:300]}")


def current_sha256(base: str, rid: str) -> str:
    code, blob, _ = download(f"{base}/releases/{rid}/download")
    assert code == 200, f"前置条件失败：下载 {rid} 返回 {code}"
    return hashlib.sha256(blob).hexdigest()


def download(url: str) -> tuple[int, bytes, str]:
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            return r.status, r.read(), r.headers.get("Content-Disposition", "")
    except urllib.error.HTTPError as e:
        return e.code, e.read(), ""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default=None)
    args = ap.parse_args()

    proc = None
    tmpdir = None
    if args.base_url:
        base = args.base_url.rstrip("/")
        owns_server = False
    else:
        owns_server = True
        tmpdir = tempfile.mkdtemp(prefix="depcheck-selftest-")
        port = 8766
        env = os.environ.copy()
        env["DATA_DIR"] = tmpdir
        # 2 秒在途窗口，稳定观测“核对期间换稿”。
        env["DEPCHECK_DELAY_SECONDS"] = "2"
        env["VERIFY_DELAY_SECONDS"] = "0"
        pylibs = os.environ.get("VERIFY_SELFTEST_PYLIBS", "").strip()
        launcher = Path(tmpdir) / "_launcher.py"
        launcher.write_text(
            "import runpy, sys\n"
            + (f"sys.path.insert(0, {pylibs!r})\n" if pylibs else "")
            + "sys.argv = ['uvicorn', 'app.main:app', '--host', '127.0.0.1', "
            f"'--port', '{port}', '--workers', '1']\n"
            "runpy.run_module('uvicorn', run_name='__main__')\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-I", str(launcher)],
            cwd=str(ROOT), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        base = f"http://127.0.0.1:{port}"
        for _ in range(100):
            try:
                urllib.request.urlopen(f"{base}/health", timeout=1)
                break
            except OSError:
                if proc.poll() is not None:
                    out = proc.stdout.read().decode() if proc.stdout else ""
                    raise SystemExit(f"服务启动失败：\n{out}")
                time.sleep(0.2)
        else:
            proc.kill()
            raise SystemExit("服务启动超时")

    dep_url = lambda rid: f"{base}/releases/{rid}/dependency-check"

    try:
        # 准备一个通过核验、可下载的发布号。
        rid = "dep-demo"
        code, _ = upload(base, rid, SAMPLES / "hello_pass.c")
        assert code == 201
        st = wait_status(base, rid, {"passed", "failed", "mismatch"})
        assert st["status"] == "passed", json.dumps(st, ensure_ascii=False)[:300]
        sha = current_sha256(base, rid)

        # 先从服务端报告取得产物真实的 DT_NEEDED / 版本需求，后续清单围绕它构造。
        probe = post_json(dep_url(rid), {
            "expected_sha256": sha,
            "library_dirs": [],
        })[1]
        needed = probe["artifact_dt_needed"]
        ver_needs = probe["artifact_version_needs"]
        check("产物 DT_NEEDED 非空（GNU ELF）", len(needed) > 0, str(needed))
        libc_versions = ver_needs.get("libc.so.6", [])
        check("读到 GNU 版本需求", len(libc_versions) >= 2, str(ver_needs))
        check("空库目录 -> 缺库 incomplete",
              probe["status"] == "incomplete"
              and probe["summary"]["missing_libraries"] == len(needed),
              json.dumps(probe["summary"], ensure_ascii=False))

        print("== 1. 受理选择与冲突 ==")
        code, body = post_json(dep_url("no-such-rel"), {
            "expected_sha256": sha, "library_dirs": []})
        check("未知发布号 404", code == 404, str(code))
        code, body = post_json(dep_url(rid), {
            "expected_sha256": "0" * 64, "library_dirs": []})
        check("摘要不匹配 409 且回显当前摘要",
              code == 409 and body.get("detail", {}).get("current_sha256") == sha,
              str(body)[:200])
        code, _ = post_json(dep_url(rid), {
            "expected_sha256": "not-a-sha256", "library_dirs": []})
        check("非法摘要格式 400（pydantic 校验后置规则）", code == 400, str(code))
        # 换稿使下载关闭后受理 -> 409
        upload(base, rid, SAMPLES / "compile_fail.c")
        wait_status(base, rid, {"failed"})
        code, _ = post_json(dep_url(rid), {
            "expected_sha256": sha, "library_dirs": []})
        check("无可下载产物时受理被拒 409", code == 409, str(code))
        # 恢复通过态，摘要可能变化（重新编译），重新取摘要
        upload(base, rid, SAMPLES / "hello_pass.c")
        wait_status(base, rid, {"passed"})
        sha = current_sha256(base, rid)

        print("== 2. 完整核对：逐层满足，回显选中 SHA256 ==")
        # 构造：libc 提供全部所需版本；再挂一个多层依赖 libA -> libB -> libX
        # （通过让产物只 NEEDED libc 的事实，libA 这支用另一发布链路验证；
        #  这里先验证真实 DT_NEEDED 全满足）。
        full_dirs = [{
            "path": "/usr/lib/target",
            "libraries": [
                {"file": lib, "provided_versions": ver_needs.get(lib, []),
                 "needs": []}
                for lib in needed
            ],
        }]
        code, body = post_json(dep_url(rid), {
            "expected_sha256": sha, "library_dirs": full_dirs})
        check("完整核对返回 200", code == 200, str(code))
        check("status=complete", body.get("status") == "complete", str(body.get("status")))
        check("报告回显受理选中的 SHA256", body.get("selected_sha256") == sha, str(body.get("selected_sha256")))
        check("pinned_at_acceptance=true", body.get("pinned_at_acceptance") is True)
        check("resolved 含全部 NEEDED 库",
              {x["file"] for x in body["resolved_libraries"]} == set(needed))
        check("无缺项、无环",
              body["summary"]["missing_count"] == 0
              and body["summary"]["cycles_detected"] == 0)

        print("== 3. 同名库遮蔽 + 缺版本标出命中目录 ==")
        # 第一个目录放“旧 libc”（缺一个版本），第二个目录放完整 libc；
        # 期望命中第一个且不回退 -> missing_version 且 hit_dir 指向旧库目录。
        old_versions = [v for v in libc_versions if v != libc_versions[-1]]
        shadow_dirs = [
            {"path": "/opt/oldmachine/lib", "libraries": [
                {"file": "libc.so.6", "provided_versions": old_versions, "needs": []}]},
            {"path": "/opt/newmachine/lib", "libraries": [
                {"file": "libc.so.6",
                 "provided_versions": libc_versions, "needs": []}]},
        ]
        code, body = post_json(dep_url(rid), {
            "expected_sha256": sha, "library_dirs": shadow_dirs})
        check("遮蔽场景 200", code == 200, str(code))
        check("因旧库缺版本 -> incomplete", body["status"] == "incomplete")
        mv = [m for m in body["missing"] if m["kind"] == "missing_version"]
        check("缺版本项指向被要求的新版本",
              len(mv) == 1 and mv[0]["required_version"] == libc_versions[-1],
              str(mv))
        check("缺版本标出实际命中目录（旧库目录）",
              mv and mv[0]["hit_dir"] == "/opt/oldmachine/lib", str(mv))
        check("命中解析只取第一个目录的同名库",
              body["resolved_libraries"][0]["dir"] == "/opt/oldmachine/lib")
        check("缺项带引用链（起点为产物）",
              mv and mv[0]["chain"][0].startswith("artifact(")
              and mv[0]["chain"][-1] == "libc.so.6", str(mv[0]["chain"] if mv else None))

        print("== 4. 缺库与多层引用链 ==")
        # 用一个额外的库链验证逐层展开：把 libc 描述为依赖不存在的 libdeep.so.2
        chain_dirs = [{
            "path": "/usr/lib/target",
            "libraries": [
                {"file": "libc.so.6", "provided_versions": libc_versions, "needs": [
                    {"file": "libmid.so.1", "versions": ["MID_1.0"]}]},
                {"file": "libmid.so.1", "provided_versions": ["MID_1.0"], "needs": [
                    {"file": "libdeep.so.2", "versions": ["DEEP_2.0"]}]},
            ],
        }]
        code, body = post_json(dep_url(rid), {
            "expected_sha256": sha, "library_dirs": chain_dirs})
        ml = [m for m in body["missing"] if m["kind"] == "missing_library"]
        check("深层缺库被发现",
              len(ml) == 1 and ml[0]["file"] == "libdeep.so.2", str(ml))
        check("缺库引用链完整",
              ml and ml[0]["chain"] == [
                  ml[0]["chain"][0], "libc.so.6", "libmid.so.1", "libdeep.so.2"],
              str(ml[0]["chain"] if ml else None))

        print("== 5. 循环引用：终止 + 环检测 + 回边版本仍核对 ==")
        cycle_dirs = [{"path": "/opt/cycle", "libraries": [
            {"file": "libc.so.6", "provided_versions": libc_versions, "needs": [
                {"file": "libA.so", "versions": ["VA_1"]}]},
            {"file": "libA.so", "provided_versions": ["VA_1"], "needs": [
                {"file": "libB.so", "versions": ["VB_1"]}]},
            {"file": "libB.so", "provided_versions": ["VB_1"], "needs": [
                {"file": "libA.so", "versions": ["VA_9"]}]},
        ]}]
        code, body = post_json(dep_url(rid), {
            "expected_sha256": sha, "library_dirs": cycle_dirs})
        check("循环引用请求正常返回（未死循环）", code == 200, str(code))
        check("检测出环 libA.so",
              [c["file"] for c in body["cycles"]] == ["libA.so"],
              str(body["cycles"]))
        mv = [m for m in body["missing"] if m["kind"] == "missing_version"]
        check("回边版本需求 VA_9 被核对并报缺",
              any(m["file"] == "libA.so" and m["required_version"] == "VA_9"
                  for m in mv), str(mv))
        check("回边缺项引用链闭合到环起点",
              mv and mv[0]["chain"][-2:] == ["libB.so", "libA.so"]
              and mv[0]["chain"].count("libA.so") == 2,
              str(mv[0]["chain"] if mv else None))
        # 环上版本全部满足 -> complete 但仍报告环
        cycle_dirs[0]["libraries"][1]["provided_versions"].append("VA_9")
        code, body = post_json(dep_url(rid), {
            "expected_sha256": sha, "library_dirs": cycle_dirs})
        check("环上版本满足时 complete",
              body["status"] == "complete" and not body["missing"],
              str(body["summary"]))
        check("环仍被报告", body["summary"]["cycles_detected"] == 1)

        print("== 6. 核对期间换稿：报告以受理时文件为准 ==")
        # 先确保一份通过产物，记录其摘要。
        sha_before = current_sha256(base, rid)
        # 发起核对（服务端 DEPCHECK_DELAY_SECONDS=2 在途窗口），
        # 在窗口内换成必失败的源码 -> 旧产物被立即删除、下载关闭。
        import threading
        result_box: dict = {}

        def fire_check() -> None:
            result_box["code"], result_box["body"] = post_json(
                dep_url(rid),
                {"expected_sha256": sha_before,
                 "library_dirs": full_dirs})

        t = threading.Thread(target=fire_check)
        t.start()
        time.sleep(0.6)  # 确保已受理（快照已复制）
        code2, st2 = upload(base, rid, SAMPLES / "compile_fail.c")
        check("窗口内换稿成功且下载立即关闭",
              code2 == 201 and st2["download_open"] is False, str(code2))
        wait_status(base, rid, {"failed"})
        code3, _ = jget(f"{base}/releases/{rid}/download")
        check("换稿后下载已 409", code3 == 409, str(code3))
        t.join(timeout=30)
        check("在途核对仍返回 200（未被换稿打断）",
              result_box.get("code") == 200, str(result_box.get("code")))
        body = result_box.get("body", {})
        check("报告 SHA256 为受理时选中文件的摘要",
              body.get("selected_sha256") == sha_before,
              f"{body.get('selected_sha256')} vs {sha_before}")
        check("报告标记 pinned_at_acceptance",
              body.get("pinned_at_acceptance") is True)
        check("报告结论不受换稿影响（complete）",
              body.get("status") == "complete", str(body.get("status")))
        # 换稿后用旧摘要再请求 -> 409 冲突
        code, body = post_json(dep_url(rid), {
            "expected_sha256": sha_before, "library_dirs": full_dirs})
        check("换稿后旧摘要不再可受理 -> 409", code == 409, str(code))

        print("== 7. 输入校验 ==")
        # 恢复通过态
        upload(base, rid, SAMPLES / "hello_pass.c")
        wait_status(base, rid, {"passed"})
        sha = current_sha256(base, rid)
        code, _ = post_json(dep_url(rid), {
            "expected_sha256": sha,
            "library_dirs": [{"path": "/x", "libraries": [
                {"file": "../evil.so", "provided_versions": [], "needs": []}]}]})
        check("库名含路径分隔符被拒 400", code == 400, str(code))
        code, body = post_json(dep_url(rid), {
            "expected_sha256": sha,
            "library_dirs": [{"path": "/x", "libraries": [
                {"file": "libc.so.6", "provided_versions": libc_versions, "needs": [
                    {"file": "a/b.so", "versions": []}]}]}]})
        check("依赖名含路径分隔符被拒 400", code == 400, str(code))

    finally:
        if owns_server and proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
            if tmpdir:
                shutil.rmtree(tmpdir, ignore_errors=True)

    print(f"\n结果：{PASS} 项通过，{FAIL} 项失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
