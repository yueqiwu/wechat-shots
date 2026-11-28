#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""deploy_site_pc_bt.py — 把 website-pc/（Windows 版专属官网）部署到宝塔服务器。

服务器目录: C:/wwwroot/qipaclub.top/record-toolbox
公网地址  : https://qipaclub.top/record-toolbox/

文本文件（html/css/js/svg）走 CreateFile + SaveFileBody；
图片等二进制走分片上传（chunk_upload），与 APK/zip 上传同一套接口。
"""

import argparse
import json
import os
import sys
import time

import requests

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

import release_bt as bt  # noqa: E402

DEFAULT_WEBSITE = os.path.join(os.path.dirname(ROOT), "website-pc")
SERVER_DIR = os.environ.get("BT_PC_SERVER_DIR", "C:/wwwroot/qipaclub.top/record-toolbox")
PUBLIC_URL = os.environ.get("BT_PC_PUBLIC_BASE", "https://qipaclub.top/record-toolbox/")

TEXT_EXT = {".html", ".css", ".js", ".svg", ".txt", ".xml", ".webmanifest", ".map"}
BINARY_EXT = {".jpg", ".jpeg", ".png", ".webp", ".ico", ".woff2"}


def iter_files(site_dir):
    for dirpath, _dirnames, filenames in os.walk(site_dir):
        for name in sorted(filenames):
            local = os.path.join(dirpath, name)
            rel = os.path.relpath(local, site_dir).replace("\\", "/")
            ext = os.path.splitext(name)[1].lower()
            if ext in TEXT_EXT:
                yield rel, local, "text"
            elif ext in BINARY_EXT:
                yield rel, local, "binary"
            else:
                print("  [skip] %s（未知类型）" % rel)


def deploy(site_dir, server_dir):
    files = list(iter_files(site_dir))
    if not files:
        sys.exit("website-pc 目录没有可部署文件: " + site_dir)
    print("[deploy] %d 个文件 → %s" % (len(files), server_dir))
    total = time.time()
    for rel, local, kind in files:
        remote = "%s/%s" % (server_dir, rel)
        t0 = time.time()
        if kind == "text":
            with open(local, "r", encoding="utf-8") as fh:
                text = fh.read()
            bt.write_text_file(remote, text)
            size = len(text.encode("utf-8"))
        else:
            size = os.path.getsize(local)
            # 先确保远端目录存在（子目录：assets/）
            pos = remote.rfind("/")
            if pos > 0:
                bt.ensure_dir(remote[:pos])
            bt.chunk_upload(local, remote)
        print("  ✓ %-28s %8d bytes  %.2fs" % (rel, size, time.time() - t0))
    print("[deploy] 完成，用时 %.1f 秒" % (time.time() - total))


def get(url, timeout=60):
    resp = requests.get(url, timeout=timeout, headers={"Cache-Control": "no-cache"})
    return resp.status_code, resp.content


def verify():
    print("[verify] 公网验证 %s" % PUBLIC_URL)
    checks = []

    status, body = get(PUBLIC_URL)
    text = body.decode("utf-8", errors="replace")
    markers = ["笔录工具箱", "Windows", "聊天记录", "交易明细", "Word", "TXT"]
    ok = status == 200 and all(m in text for m in markers)
    checks.append(ok)
    print("  首页        : HTTP %s  %d bytes  %s" % (status, len(body), "OK" if ok else "内容缺失!"))

    for name, needle in [("styles.css", "--blue"), ("app.js", "record-toolbox-version.json")]:
        status, body = get(PUBLIC_URL + name)
        text = body.decode("utf-8", errors="replace")
        ok = status == 200 and needle in text
        checks.append(ok)
        print("  %-11s: HTTP %s  %d bytes  %s" % (name, status, len(body), "OK" if ok else "异常"))

    for name, magic in [("assets/logo.png", b"\x89PNG"), ("assets/shot-home.jpg", b"\xff\xd8\xff")]:
        status, body = get(PUBLIC_URL + name)
        ok = status == 200 and body.startswith(magic) and len(body) > 5000
        checks.append(ok)
        print("  %-11s: HTTP %s  %d bytes  %s" % (name, status, len(body), "OK" if ok else "异常"))

    status, body = get(PUBLIC_URL + "favicon.svg")
    checks.append(status == 200 and b"<svg" in body)

    status, body = get("https://qipaclub.top/wechat-shots-app/record-toolbox-version.json")
    try:
        info = json.loads(body.decode("utf-8"))
        ok = status == 200 and bool(info.get("version")) and bool(info.get("zip"))
    except Exception:  # noqa: BLE001
        ok = False
    checks.append(ok)
    print("  版本清单    : HTTP %s  %s  %s" % (status, "OK" if ok else "异常", info.get("version") if ok else ""))

    passed = sum(1 for c in checks if c)
    print("[verify] %d/%d 通过" % (passed, len(checks)))
    return passed == len(checks)


def main():
    ap = argparse.ArgumentParser(description="部署 Windows 版官网到宝塔服务器")
    ap.add_argument("--website-dir", default=DEFAULT_WEBSITE)
    ap.add_argument("--server-dir", default=SERVER_DIR)
    ap.add_argument("--verify-only", action="store_true")
    ap.add_argument("--skip-verify", action="store_true")
    args = ap.parse_args()

    server_dir = args.server_dir.replace("\\", "/").rstrip("/")
    print("=" * 72)
    print("PC 官网部署 : %s" % args.website_dir)
    print("服务器      : %s" % server_dir)
    print("公网        : %s" % PUBLIC_URL)
    print("=" * 72)

    t0 = time.time()
    if not args.verify_only:
        bt.ensure_dir(server_dir)
        deploy(args.website_dir, server_dir)
    ok = True
    if not args.skip_verify:
        ok = verify()
        print("总耗时 %.1f 秒" % (time.time() - t0))
    sys.exit(0 if ok else 2)


if __name__ == "__main__":
    main()
