"""笔录工具箱 · 交易明细格式化端到端测试（Edge headless + CDP）。

流程：启动本地服务 → 打开页面 → 进入交易明细页 → 通过 CDP 给隐藏文件输入框塞入两真实 PDF
      → 校验解析条数/统计/不计收支禁选/搜索筛选 → 取消勾选一条 → 导出支出与收入 Word
      → 校验生成文件存在、大小合理、文档文本包含模板首句。
用法：python tools\\e2e_bill.py
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request

import websocket  # pip install websocket-client
from docx import Document  # 仅测试环境校验 docx；生产不依赖

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ART = os.path.join(ROOT, "test-artifacts", "bill")
OUT_DIR = os.path.join(ART, "output")
PY = sys.executable

WECHAT_PDF = r"E:\wechatrecord\xwechat_files\wxid_gn19xayz7un121_2fe9\msg\file\2026-11\微信支付交易明细证明(20260101-20261129)_20261129005557.pdf"
ALIPAY_PDF = r"E:\wechatrecord\xwechat_files\wxid_gn19xayz7un121_2fe9\msg\file\2026-11\支付宝交易明细(20260101-20261129).pdf"

EDGE_CANDIDATES = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]

failures = []


def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"  [ok] {name}", flush=True)
    else:
        failures.append(name + (("：" + detail) if detail else ""))
        print(f"  [FAIL] {name} {detail}", flush=True)


def log(msg: str) -> None:
    print(f"[bill-e2e {time.strftime('%H:%M:%S')}] {msg}", flush=True)


def find_edge() -> str:
    for p in EDGE_CANDIDATES:
        if os.path.isfile(p):
            return p
    raise SystemExit("未找到 Edge（msedge.exe）")


class CDP:
    def __init__(self, ws_url: str):
        self.ws = websocket.create_connection(ws_url, timeout=60)
        self.nid = 0

    def send(self, method: str, params: dict | None = None, timeout: float = 60):
        self.nid += 1
        nid = self.nid
        self.ws.send(json.dumps({"id": nid, "method": method, "params": params or {}}))
        deadline = time.time() + timeout
        while time.time() < deadline:
            self.ws.settimeout(max(1.0, deadline - time.time()))
            raw = self.ws.recv()
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            if msg.get("id") == nid:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} 失败: {msg['error']}")
                return msg.get("result") or {}
        raise TimeoutError(f"CDP {method} 超时")

    def js(self, expression: str, timeout: float = 120):
        res = self.send(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True, "userGesture": True},
            timeout=timeout,
        )
        if "exceptionDetails" in res:
            raise RuntimeError(f"页面 JS 异常: {res['exceptionDetails'].get('text')} :: {expression[:160]}")
        return (res.get("result") or {}).get("value")

    def wait_js(self, expression: str, timeout: float = 30, interval: float = 0.4):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            try:
                last = self.js(expression, timeout=20)
                if last:
                    return last
            except Exception as exc:  # 页面渲染期间可能短暂异常
                last = str(exc)
            time.sleep(interval)
        raise TimeoutError(f"等待条件超时：{expression}（最后结果：{last}）")

    def shot(self, name: str) -> str:
        res = self.send("Page.captureScreenshot", {"format": "png", "captureBeyondViewport": False})
        path = os.path.join(ART, name)
        with open(path, "wb") as fh:
            import base64

            fh.write(base64.b64decode(res["data"]))
        log(f"截图 {path}")
        return path

    def set_file(self, selector: str, path: str) -> None:
        doc = self.send("DOM.getDocument", {"depth": 1})
        node = self.send("DOM.querySelector", {"nodeId": doc["root"]["nodeId"], "selector": selector})
        node_id = node.get("nodeId")
        if not node_id:
            raise RuntimeError(f"找不到文件输入框：{selector}")
        self.send("DOM.setFileInputFiles", {"files": [path], "nodeId": node_id})

    def close(self) -> None:
        try:
            self.ws.close()
        except Exception:
            pass


def wait_json(url: str, timeout: float = 30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=3) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception:
            time.sleep(0.3)
    raise TimeoutError(f"等待 {url} 超时")


def post(url: str, payload: dict, timeout: float = 120) -> dict:
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def txt_text(path):
    with open(path, "r", encoding="utf-8-sig") as fh:
        return fh.read()


def docx_text(path: str) -> str:
    document = Document(path)
    parts = [p.text for p in document.paragraphs]
    for table in document.tables:
        for row in table.rows:
            for cell in row.cells:
                parts.append(cell.text)
    return "\n".join(parts)


def chapter(name: str) -> None:
    log("=" * 20 + " " + name)


def main() -> int:
    if os.path.isdir(ART):
        shutil.rmtree(ART, ignore_errors=True)
    os.makedirs(OUT_DIR, exist_ok=True)
    for path, label in ((WECHAT_PDF, "微信"), (ALIPAY_PDF, "支付宝")):
        if not os.path.isfile(path):
            raise SystemExit(f"缺少{label}测试 PDF：{path}")

    # 测试隔离：数据/安装目录指向 test-artifacts/runtime，避免污染真实用户数据
    runtime_root = os.path.join(ART, "runtime")
    child_env = dict(os.environ)
    child_env["RTB_DATA_DIR"] = os.path.join(runtime_root, "data")
    child_env["RTB_INSTALL_DIR"] = os.path.join(runtime_root, "install")
    os.makedirs(child_env["RTB_DATA_DIR"], exist_ok=True)
    os.makedirs(child_env["RTB_INSTALL_DIR"], exist_ok=True)

    log("启动本地服务…")
    srv = subprocess.Popen(
        [PY, os.path.join(ROOT, "run.py"), "--headless", "--print-port"],
        cwd=ROOT,
        env=child_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    port = None
    t0 = time.time()
    while time.time() - t0 < 40:
        line = srv.stdout.readline()
        if not line:
            break
        line = line.strip()
        if line.startswith("PORT "):
            port = int(line.split()[1])
            break
    if not port:
        srv.kill()
        raise SystemExit("无法启动本地服务（没读到 PORT）")
    base = f"http://127.0.0.1:{port}"
    log(f"服务端口 {port}")
    post(base + "/api/settings.save", {"settings": {"output_dir": OUT_DIR}})

    edge = find_edge()
    import tempfile

    profile = tempfile.mkdtemp(prefix="rt-edge-bill-")
    edge_proc = subprocess.Popen(
        [
            edge,
            "--headless=new",
            "--remote-debugging-port=9444",
            f"--user-data-dir={profile}",
            "--no-first-run",
            "--disable-extensions",
            "--window-size=1280,940",
            base + "/?e2e=1",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        targets = wait_json("http://127.0.0.1:9444/json/list", 30)
        page = next((t for t in targets if t.get("type") == "page" and "127.0.0.1" in (t.get("url") or "")), None)
        if page is None:
            raise RuntimeError("没有找到页面 target")
        cdp = CDP(page["webSocketDebuggerUrl"])
        cdp.send("Page.enable")
        cdp.send("Runtime.enable")
        time.sleep(1.2)

        chapter("进入交易明细页")
        cdp.wait_js("!!document.querySelector('[data-testid=\"home-card-bill\"]')", 30)
        cdp.js("document.querySelector('[data-testid=\"home-card-bill\"]').click(); true")
        cdp.wait_js("/交易明细格式化/.test(document.body.innerText)", 20)
        cdp.wait_js("!!window.__RT_E2E_BILL", 20)
        cdp.shot("10-bill-empty.png")

        chapter("导入微信支付明细")
        cdp.set_file('[data-testid="bill-file-wechat"]', WECHAT_PDF)
        cdp.wait_js("(() => { const s = window.__RT_E2E_BILL.state(); return s.rows > 0 && !s.busy; })()", 60)
        time.sleep(0.5)

        chapter("导入支付宝明细")
        cdp.set_file('[data-testid="bill-file-alipay"]', ALIPAY_PDF)
        cdp.wait_js("window.__RT_E2E_BILL.state().rows >= 493", 90)
        time.sleep(0.5)
        state = cdp.js("window.__RT_E2E_BILL.state()")
        log(f"页面状态：{state}")
        check("解析出 493 条明细（微信 301 + 支付宝 192）", state["rows"] == 493, str(state["rows"]))
        body = cdp.js("document.body.innerText") or ""
        check("统计卡显示支出 429 条", "429" in body, "")
        check("统计卡显示收入 40 条", "40" in body, "")
        check("统计卡显示不计收支 24 条", "24" in body, "")
        check("不计收支共 24 条", state.get("other") == 24, str(state.get("other")))
        disabled = cdp.js(
            "(() => { const rows=[...document.querySelectorAll('.bill-row-other .bill-check')];"
            " return rows.length && rows.every(el => el.disabled); })()"
        )
        check("渲染出的不计收支条目全部禁用", bool(disabled))
        cdp.shot("11-bill-preview.png")

        chapter("筛选与搜索")
        tabs = cdp.js(
            "(() => { const items=[...document.querySelectorAll('.segmented-item')];"
            " const hit=items.find(e=>e.innerText.trim()==='支出'); if(!hit) return false; hit.click(); return true; })()"
        )
        check("切换到「支出」筛选", bool(tabs))
        time.sleep(0.3)
        view_text = cdp.js("document.querySelector('.bill-view-count') ? document.querySelector('.bill-view-count').innerText : ''")
        check("支出筛选后列表为 429 条", "429" in (view_text or ""), view_text or "")
        cdp.js(
            """(() => { const input=document.querySelector('.bill-toolbar-search input');
            if(!input) return false; input.value='旅途易购';
            input.dispatchEvent(new Event('input',{bubbles:true})); return true; })()"""
        )
        time.sleep(0.4)
        searching = cdp.js("document.body.innerText.includes('旅途易购')")
        check("搜索关键词命中明细", bool(searching))
        cdp.shot("12-bill-filter.png")
        cdp.js(
            """(() => { const input=document.querySelector('.bill-toolbar-search input');
            if(!input) return false; input.value='';
            input.dispatchEvent(new Event('input',{bubbles:true})); return true; })()"""
        )
        cdp.js(
            "(() => { const items=[...document.querySelectorAll('.segmented-item')];"
            " const hit=items.find(e=>e.innerText.trim()==='全部'); if(hit) hit.click(); return true; })()"
        )
        time.sleep(0.4)

        chapter("取消勾选一条支出")
        before = cdp.js("window.__RT_E2E_BILL.state().selected")
        cdp.js(
            """(() => { const row=document.querySelector('.bill-row[data-direction="expense"] .bill-check');
            if(!row) return false; row.click(); return true; })()"""
        )
        time.sleep(0.3)
        after = cdp.js("window.__RT_E2E_BILL.state().selected")
        check("取消勾选后选中数减 1", after == before - 1, f"{before} -> {after}")

        chapter("导出支出 Word（分开导出）")
        mode_text = cdp.js(
            "(() => { const el=document.querySelector('.bill-export-mode'); return el ? el.innerText : ''; })()"
        )
        check("导出方式选择器存在", "分开导出" in (mode_text or ""), mode_text or "")
        cdp.js("document.querySelector('[data-testid=\"bill-export-expense\"]').click(); true")
        cdp.wait_js(
            "(() => { const s=window.__RT_E2E_BILL.state();"
            " return s.resultError || (s.result && s.result.files.some(f=>f.direction==='expense')); })()",
            240,
        )
        err = cdp.js("window.__RT_E2E_BILL.state().resultError")
        if err:
            raise RuntimeError(f"导出支出明细失败：{err}")
        result = cdp.js("window.__RT_E2E_BILL.state().result")
        log(f"支出分开导出：{result.get('dir')} files={[(f.get('name'), f.get('count')) for f in result.get('files', [])]}")
        files = [f for f in (result.get("files") or []) if not f.get("skipped")]
        check("分开导出支出 2 个文件（微信+支付宝）", len(files) == 2, str(len(files)))
        wechat_doc = next((f for f in files if f.get("platformLabel") == "微信支付"), {})
        alipay_doc = next((f for f in files if f.get("platformLabel") == "支付宝"), {})
        check("文件名写明微信支付", "微信支付_支出明细_" in (wechat_doc.get("name") or ""), wechat_doc.get("name") or "")
        check("文件名写明支付宝", "支付宝_支出明细_" in (alipay_doc.get("name") or ""), alipay_doc.get("name") or "")
        total_count = sum(int(f.get("count") or 0) for f in files)
        check("支出合计 428（493 - 24 不计收支 - 1 取消勾选 - 40 收入）", total_count == 428, str(total_count))
        check("微信支出文档存在", bool(wechat_doc.get("path")) and os.path.isfile(wechat_doc.get("path") or ""))
        if wechat_doc.get("path") and os.path.isfile(wechat_doc["path"]):
            wechat_text = docx_text(wechat_doc["path"])
            check("微信文档不含商品说明", "商品说明" not in wechat_text)
            check("微信支出文档包含「我微信一共转账」", "我微信一共转账" in wechat_text)
            check("微信支出 docx 大于 10KB", os.path.getsize(wechat_doc["path"]) > 10 * 1024)
        if alipay_doc.get("path") and os.path.isfile(alipay_doc["path"]):
            alipay_text = docx_text(alipay_doc["path"])
            check("支付宝文档包含商品说明", "商品说明：" in alipay_text)
        cdp.js("(() => { const el=document.querySelector('[data-testid=\"bill-result\"]'); if(el) el.scrollIntoView({block:'center'}); return true; })()")
        time.sleep(0.3)
        cdp.shot("13-bill-export-expense.png")

        chapter("切换合并导出并导出支出")
        switched = cdp.js(
            "(() => { const items=[...document.querySelectorAll('.segmented-item')];"
            " const hit=items.find(e=>e.innerText.trim()==='合并导出'); if(!hit) return false; hit.click(); return true; })()"
        )
        check("切换到「合并导出」", bool(switched))
        time.sleep(0.3)
        cdp.js("document.querySelector('[data-testid=\"bill-export-expense\"]').click(); true")
        cdp.wait_js(
            "(() => { const s=window.__RT_E2E_BILL.state();"
            " return s.resultError || (s.result && s.result.files.some(f=>f.direction==='expense' && f.name.indexOf('合并') >= 0)); })()",
            240,
        )
        err_m = cdp.js("window.__RT_E2E_BILL.state().resultError")
        if err_m:
            raise RuntimeError(f"合并导出支出失败：{err_m}")
        result_m = cdp.js("window.__RT_E2E_BILL.state().result")
        files_m = [f for f in (result_m.get("files") or []) if not f.get("skipped")]
        log(f"合并导出支出：{[(f.get('name'), f.get('count')) for f in files_m]}")
        check("合并导出支出 1 个文件", len(files_m) == 1, str(len(files_m)))
        merged = files_m[0] if files_m else {}
        check("合并文件名", "微信支付宝合并_支出明细_" in (merged.get("name") or ""), merged.get("name") or "")
        check("合并支出条数 428", merged.get("count") == 428, str(merged.get("count")))
        if merged.get("path") and os.path.isfile(merged["path"]):
            merged_text = docx_text(merged["path"])
            check("合并文档含两个说明段", merged_text.count("一共转账") == 2 and "我支付宝一共转账" in merged_text and "我微信一共转账" in merged_text, str(merged_text.count("一共转账")))
            check("合并文档含商品说明（支付宝段）", "商品说明：" in merged_text)
            check("合并文档含微信段", "我通过微信向对方转账" in merged_text)
        cdp.shot("13b-bill-export-merge.png")
        # 切回分开导出，供后续收入导出断言
        cdp.js(
            "(() => { const items=[...document.querySelectorAll('.segmented-item')];"
            " const hit=items.find(e=>e.innerText.trim()==='分开导出'); if(hit) hit.click(); return true; })()"
        )
        time.sleep(0.3)

        chapter("切换纯文本 TXT 导出")
        switched_txt = cdp.js(
            "(() => { const items=[...document.querySelectorAll('.segmented-item')];"
            " const hit=items.find(e=>e.innerText.trim()==='纯文本 TXT'); if(!hit) return false; hit.click(); return true; })()"
        )
        check("切换到「纯文本 TXT」", bool(switched_txt))
        time.sleep(0.3)
        cdp.js("document.querySelector('[data-testid=\"bill-export-expense\"]').click(); true")
        cdp.wait_js(
            "(() => { const s=window.__RT_E2E_BILL.state();"
            " return s.resultError || (s.result && s.result.files.some(f=>f.direction==='expense' && /\.txt$/.test(f.name))); })()",
            240,
        )
        err_txt = cdp.js("window.__RT_E2E_BILL.state().resultError")
        if err_txt:
            raise RuntimeError(f"TXT 导出失败：{err_txt}")
        result_txt = cdp.js("window.__RT_E2E_BILL.state().result") or {}
        files_txt = [f for f in (result_txt.get("files") or []) if not f.get("skipped")]
        log(f"TXT 导出支出：{[(f.get('name'), f.get('count')) for f in files_txt]}")
        check("TXT 分开导出 2 个文件", len(files_txt) == 2 and all((f.get("name") or "").endswith(".txt") for f in files_txt),
              ", ".join(f.get("name") or "" for f in files_txt))
        wechat_txt = next((f for f in files_txt if "微信支付" in (f.get("name") or "")), None)
        alipay_txt = next((f for f in files_txt if f.get("name", "").startswith("支付宝_")), None)
        if wechat_txt and os.path.isfile(wechat_txt.get("path") or ""):
            wtext = txt_text(wechat_txt["path"])
            check("微信 TXT 含说明段且无商品说明", "我微信一共转账" in wtext and "商品说明" not in wtext)
        if alipay_txt and os.path.isfile(alipay_txt.get("path") or ""):
            atext = txt_text(alipay_txt["path"])
            check("支付宝 TXT 含商品说明", "商品说明：" in atext, atext[:120])
        cdp.shot("13c-bill-export-txt.png")
        # 切回 Word 格式，供后续收入导出断言
        cdp.js(
            "(() => { const items=[...document.querySelectorAll('.segmented-item')];"
            " const hit=items.find(e=>e.innerText.trim()==='Word 文档'); if(hit) hit.click(); return true; })()"
        )
        time.sleep(0.3)

        chapter("导出收入 Word（分开导出）")
        cdp.js("document.querySelector('[data-testid=\"bill-export-income\"]').click(); true")
        cdp.wait_js(
            "(() => { const s=window.__RT_E2E_BILL.state();"
            " return s.resultError || (s.result && s.result.files.some(f=>f.direction==='income')); })()",
            240,
        )
        err2 = cdp.js("window.__RT_E2E_BILL.state().resultError")
        if err2:
            raise RuntimeError(f"导出收入明细失败：{err2}")
        result2 = cdp.js("window.__RT_E2E_BILL.state().result")
        files2 = [f for f in ((result2 or {}).get("files") or []) if not f.get("skipped")]
        log(f"收入分开导出：{[(f.get('name'), f.get('count')) for f in files2]}")
        check("分开导出收入 2 个文件（微信+支付宝）", len(files2) == 2, str(len(files2)))
        income_total = sum(int(f.get("count") or 0) for f in files2)
        check("收入合计 40", income_total == 40, str(income_total))
        for f in files2:
            if f.get("path") and os.path.isfile(f["path"]):
                text2 = docx_text(f["path"])
                expect2 = "我微信一共收到" if f.get('platformLabel') == "微信支付" else "我支付宝一共收到"
                check(f"收入文档 {f.get('platformLabel')} 含「{expect2}」", expect2 in text2)
                if f.get("platformLabel") == "微信支付":
                    check("微信收入文档不含商品说明", "商品说明" not in text2)
        cdp.shot("14-bill-export-income.png")

        chapter("按住左键拖动批量勾选")
        cdp.js("(() => { const el=document.querySelector('.bill-row'); if(el) el.scrollIntoView({block:'center'}); return true; })()")
        time.sleep(0.3)
        coords = cdp.js(
            "(() => { const list=document.querySelector('[data-testid=\"bill-rows\"]'); if(!list) return null;"
            " const lr=list.getBoundingClientRect(); const blankX=Math.max(4, lr.left-40);"
            " const rows=[...document.querySelectorAll('.bill-row:not(.bill-row-other)')].slice(0,5);"
            " return {blankX, rows: rows.map(el=>{const r=el.getBoundingClientRect(); return {x:r.left+30, y:r.top+r.height/2};})}; })()"
        )
        check("可定位 5 行明细用于拖动", isinstance(coords, dict) and len(coords.get("rows") or []) >= 3,
              str(len(coords.get("rows") or []) if coords else 0))
        if isinstance(coords, dict) and len(coords.get("rows") or []) >= 3:
            first_row, third_row = coords["rows"][0], coords["rows"][2]
            press_x = coords["blankX"]
            blank_hit = cdp.js(
                "(() => { const list=document.querySelector('[data-testid=\"bill-rows\"]'); if(!list) return false;"
                " const lr=list.getBoundingClientRect(); const el=document.elementFromPoint(Math.max(4, lr.left-40), %d);"
                " return !!(el && !el.closest('.bill-row')); })()" % int(first_row["y"])
            )
            check("拖动起点位于列表左侧空白", bool(blank_hit))
            before_sel = cdp.js("window.__RT_E2E_BILL.state().selected")
            cdp.send("Input.dispatchMouseEvent", {"type": "mousePressed", "x": press_x, "y": first_row["y"], "button": "left", "buttons": 1, "clickCount": 1})
            for i in range(1, 9):
                t = i / 8.0
                cdp.send("Input.dispatchMouseEvent", {
                    "type": "mouseMoved",
                    "x": press_x + (third_row["x"] - press_x) * t,
                    "y": first_row["y"] + (third_row["y"] - first_row["y"]) * t,
                    "button": "left",
                    "buttons": 1,
                })
                time.sleep(0.05)
            cdp.send("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": third_row["x"], "y": third_row["y"], "button": "left", "buttons": 0, "clickCount": 1})
            time.sleep(0.4)
            after_sel = cdp.js("window.__RT_E2E_BILL.state().selected")
            changed = cdp.js(
                "(() => { const rows=[...document.querySelectorAll('.bill-row:not(.bill-row-other)')].slice(0,5);"
                " const un=rows.filter(r=>!r.classList.contains('bill-row-checked')).length; return {un, total: rows.length}; })()"
            )
            check("拖动后出现批量切换", after_sel != before_sel and abs(after_sel - before_sel) >= 2, f"{before_sel} -> {after_sel} {changed}")
            cdp.js("(() => { const b=document.querySelector('[data-testid=\"bill-select-all\"]'); if(b) b.click(); return true; })()")
            time.sleep(0.3)
        cdp.shot("16-bill-drag-select.png")

        chapter("模板置顶与在线编辑")
        top_ok = cdp.js(
            "(() => { const tpl=document.querySelector('[data-testid=\"bill-template\"]');"
            " const page=document.querySelector('.bill-page'); if(!tpl||!page) return false;"
            " const idx=[...page.children].indexOf(tpl); return idx >= 1 && idx <= 2; })()"
        )
        check("自定义模板区在页面最上方", bool(top_ok))
        cdp.js("(() => { const b=document.querySelector('[data-testid=\"bill-template\"] .collapse-head'); if(b) b.click(); return true; })()")
        time.sleep(0.3)
        check("微信/支付宝 4 份模板都有「在线编辑」按钮",
              cdp.js("document.querySelectorAll('[data-testid^=\"bill-template-edit-\"]').length") == 4)
        check("模板按平台分组", "微信支付" in (cdp.js("document.querySelector('[data-testid=\"bill-template\"]').innerText") or "")
              and "支付宝" in (cdp.js("document.querySelector('[data-testid=\"bill-template\"]').innerText") or ""))
        cdp.js("document.querySelector('[data-testid=\"bill-template-edit-alipay-expense\"]').click(); true")
        cdp.wait_js("!!document.querySelector('[data-testid=\"bill-template-editor\"]')", 20)
        prefill = cdp.js("document.querySelector('[data-testid=\"bill-template-editor\"]').value") or ""
        check("支付宝支出模板预填文本", "{{序号}}" in prefill and "商品说明" in prefill and "我支付宝一共转账" in prefill)
        custom_text = (
            "测试说明：共 {{笔数}} 笔，合计 {{总金额}} 元。\n"
            "{{序号}}、{{时间}}，我通过支付宝向对方转账{{金额}}元，交易对方：{{交易对方}}，交易单号：{{交易单号}}，商品说明：{{商品说明}}。"
        )
        cdp.js(
            "(() => { const el=document.querySelector('[data-testid=\"bill-template-editor\"]');"
            " el.value=%s; el.dispatchEvent(new Event('input',{bubbles:true})); return true; })()"
            % json.dumps(custom_text)
        )
        cdp.shot("17-bill-template-editor.png")
        cdp.js("(() => { const btn=[...document.querySelectorAll('.dialog-foot .btn')].find(b=>b.innerText.includes('保存模板')); if(!btn) return false; btn.click(); return true; })()")
        cdp.wait_js("!document.querySelector('[data-testid=\"bill-template-editor\"]')", 30)
        time.sleep(0.6)
        tpl_text = cdp.js("(() => { const el=document.querySelector('[data-testid=\"bill-template\"]'); return el ? el.innerText : ''; })()") or ""
        check("保存后显示自定义模板", "自定义模板" in tpl_text)
        cdp.js("(() => { const items=[...document.querySelectorAll('.segmented-item')]; const hit=items.find(e=>e.innerText.trim()==='分开导出'); if(hit) hit.click(); return true; })()")
        time.sleep(0.3)
        cdp.js("document.querySelector('[data-testid=\"bill-export-expense\"]').click(); true")
        cdp.wait_js(
            "(() => { const s=window.__RT_E2E_BILL.state();"
            " return s.resultError || (s.result && s.result.files.some(f=>f.direction==='expense')); })()",
            240,
        )
        err_tpl = cdp.js("window.__RT_E2E_BILL.state().resultError")
        if err_tpl:
            raise RuntimeError(f"自定义模板导出失败：{err_tpl}")
        res_tpl = cdp.js("window.__RT_E2E_BILL.state().result") or {}
        files_tpl = [f for f in (res_tpl.get("files") or []) if not f.get("skipped")]
        check("自定义模板可正常导出", len(files_tpl) >= 1, str(len(files_tpl)))
        alipay_file = [f for f in files_tpl if f.get("platformLabel") == "支付宝"]
        if alipay_file and alipay_file[0].get("path") and os.path.isfile(alipay_file[0]["path"]):
            custom_doc = docx_text(alipay_file[0]["path"])
            check("自定义模板文案生效（仅支付宝）", "测试说明：共" in custom_doc)
            wechat_file = [f for f in files_tpl if f.get("platformLabel") == "微信支付"]
            if wechat_file and wechat_file[0].get("path") and os.path.isfile(wechat_file[0]["path"]):
                wechat_doc = docx_text(wechat_file[0]["path"])
                check("微信模板未受影响", "测试说明" not in wechat_doc and "我微信一共转账" in wechat_doc,
                      wechat_doc[:80])
        cdp.js(
            "fetch('/api/bill.template.reset',{method:'POST',headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify({platform:'alipay',direction:'expense'})}).then(r=>r.json()).catch(()=>{})"
        )
        time.sleep(1.0)
        cdp.shot("18-bill-template-saved.png")

        chapter("模板区与清空按钮存在")
        has_template = cdp.js("!!document.querySelector('[data-testid=\"bill-template\"]')")
        check("自定义模板折叠区存在", bool(has_template))
        cdp.js("(() => { const b=document.querySelector('[data-testid=\"bill-template\"] .collapse-head'); if(b){b.click(); return true;} return false; })()")
        time.sleep(0.3)
        tpl_text = cdp.js("document.body.innerText") or ""
        check("模板说明包含 {{序号}}", "{{序号}}" in tpl_text)
        cdp.js("(() => { const el=document.querySelector('[data-testid=\"bill-template\"]'); if(el) el.scrollIntoView({block:'center'}); return true; })()")
        time.sleep(0.3)
        cdp.shot("15-bill-template.png")

        cdp.close()
        log("交易明细 E2E 完成")
        if failures:
            log(f"失败 {len(failures)} 项：" + "；".join(failures))
            return 1
        log("全部通过 ✅")
        return 0
    finally:
        try:
            edge_proc.kill()
        except Exception:
            pass
        try:
            srv.kill()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
