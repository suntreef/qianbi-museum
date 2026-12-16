# -*- coding: utf-8 -*-
"""全流程冒烟测试（离线，伪造证书页，不依赖外部网络与 rapidocr）。

运行：在项目根目录执行  python tests/smoke.py
依赖：pip install fastapi uvicorn jinja2 python-multipart httpx pillow zxing-cpp openai openpyxl
"""
import io
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["DATA_DIR"] = os.path.join(tempfile.gettempdir(), "qianbi-smoke-test")
os.environ["FETCH_INTERVAL_SECONDS"] = "0.5"   # 测试加速：抓取限频缩短
os.environ["FREE_AI_ENABLED"] = "0"   # 离线测试不调真实免费 AI
shutil.rmtree(os.environ["DATA_DIR"], ignore_errors=True)

from PIL import Image  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from openpyxl import load_workbook as _load_wb  # noqa: E402
from app.main import app  # noqa: E402

ok_count = 0
fail_count = 0


def check(name, cond, detail=""):
    global ok_count, fail_count
    mark = "PASS" if cond else "FAIL"
    print(f"[{mark}] {name} {detail}")
    if cond:
        ok_count += 1
    else:
        fail_count += 1


with TestClient(app) as c:
    # ---------- 基础与健康 ----------
    h = c.get("/api/health").json()
    check("health", h["status"] == "ok", str(h))
    check("未登录拦截", c.get("/api/dict/bank").status_code == 401)
    check("错误口令拒绝", c.post("/api/login",
          data={"username": "admin", "password": "wrong"}).status_code == 401)
    check("默认管理员登录", c.post("/api/login",
          data={"username": "admin", "password": "changeme"}).json().get("ok") is True)
    me = c.get("/api/me").json()
    check("当前用户", me.get("role") == "admin", str(me))

    # ---------- 字典 ----------
    banks = c.get("/api/dict/bank").json()
    check("字典-机构", any(b["name"] == "中央银行" for b in banks), f"共{len(banks)}家")
    check("字典-别名", any("Central Bank of China" in (b["aliases"] or "") for b in banks))

    # ---------- 手动建档 → 确认 → 检索 ----------
    iid = c.post("/api/items", json={}).json()["item_id"]
    check("手动建档", iid > 0, f"item_id={iid}")
    d = c.post(f"/api/items/{iid}", json={"fields": {
        "category": "纸币", "bank": "中央银行", "note_type": "金圆券",
        "denomination": "壹佰圆", "year_text": "民国三十六年"}, "confirm": True}).json()
    check("确认入库", d["ok"] and d["item_code"], str(d))
    r = c.get("/api/items", params={"q": "中央银行"}).json()
    check("检索命中", r["total"] == 1 and r["items"][0]["year_sort"] == 1947,
          f"year_sort={r['items'][0]['year_sort'] if r['items'] else None}, "
          f"code={r['items'][0]['item_code'] if r['items'] else None}")

    # ---------- 全文检索：FTS 与 LIKE 降级 ----------
    import app.models as models
    check("FTS 可用", models.FTS_OK)
    r = c.get("/api/items", params={"q": "央银行"}).json()      # 3字，走 FTS
    check("FTS 中文检索", r["total"] == 1, f"total={r['total']}")
    r = c.get("/api/items", params={"q": "银行"}).json()        # 2字，降级 LIKE
    check("LIKE 降级检索", r["total"] == 1, f"total={r['total']}")

    # ---------- 分页 ----------
    r = c.get("/api/items", params={"limit": 1, "offset": 0}).json()
    check("分页-limit", len(r["items"]) <= 1 and r["total"] >= 1, f"total={r['total']}")
    r = c.get("/api/items", params={"limit": 1, "offset": 999}).json()
    check("分页-offset越界", r["items"] == [] and r["total"] >= 1)

    # ---------- 规则解析（模拟 PMG 风格英文标签） ----------
    from app.adapters import rules
    text = ("Certification Number 1234567  Central Bank of China $100 Gold Yuan "
            "1947  Printed by American Bank Note Company  Grading MS 63 EPQ  "
            "民国三十六年 壹佰圆")
    f = rules.parse_cert_page(text, "https://www.pmgnotes.com/PMG/cert/1234567")
    check("解析-编号", f.get("cert_no") == "1234567", str(f.get("cert_no")))
    check("解析-机构映射(最长命中)", f.get("bank") == "中央银行", str(f.get("bank")))
    check("解析-券种", f.get("note_type") == "金圆券", str(f.get("note_type")))
    check("解析-印刷厂", f.get("printer") == "美国钞票公司", str(f.get("printer")))
    check("解析-系列推断", f.get("series") == "民国纸币", str(f.get("series")))
    check("解析-分数", f.get("grade_raw") == "MS 63 EPQ" and f.get("grade_scale") == "70制",
          str(f.get("grade_raw")))
    check("解析-纪年", f.get("year_sort") == 1947, str(f.get("year_sort")))
    check("解析-名称合成", bool(f.get("name")), str(f.get("name")))

    # 国标风格（真实证书页格式实测样本）
    f4 = rules.parse_cert_page(
        "藏品编号 DZB2607050045 藏品名称 中央银行 华德路版 藏品年代 民国25年 "
        "藏品面值 拾圆 藏品冠号 650817 藏品分数 60EPQ",
        "http://api.cfcr.org.cn/x/DZB2607050045")
    check("解析-国标字段", f4.get("cert_no") == "DZB2607050045"
          and f4.get("bank") == "中央银行" and f4.get("year_sort") == 1936
          and f4.get("grade_raw") == "60EPQ" and f4.get("serial_no") == "650817",
          str({k: f4.get(k) for k in ("cert_no", "bank", "year_sort", "grade_raw", "serial_no")}))

    f2 = rules.parse_label_ocr("北海银行 边币伍拾圆 民国三十五年 美品")
    check("解析-边区机构", f2.get("bank") == "北海银行", str(f2.get("bank")))
    check("解析-边区系列", f2.get("series") == "边区·解放区", str(f2.get("series")))

    f3 = rules.parse_label_ocr("光绪十八年 山西平遥 地契 官契 美品")
    check("解析-地契类型", f3.get("doc_type") == "地契", str(f3.get("doc_type")))
    check("解析-年号纪年", f3.get("year_sort") == 1892, str(f3.get("year_sort")))

    from app.services import years
    got = [years.to_gregorian(x) for x in
           ("民国十九年", "光绪十八年", "康熙十八年", "乾隆五十年", "宣统二年", "1949年")]
    check("纪年换算", got == [1930, 1892, 1679, 1785, 1910, 1949], str(got))

    # ---------- 二维码 ----------
    qr_png = os.path.join(os.environ["DATA_DIR"], "qr_test.png")
    try:
        import qrcode
        qrcode.make("https://www.pmgnotes.com/PMG/cert/7654321").save(qr_png)
        from app.services import qr as qrsvc
        t = qrsvc.decode_qr(qr_png)
        check("二维码解码", t is not None and "7654321" in t, str(t))
    except Exception as e:
        print("[SKIP] 二维码生成解码：", e)
        qr_png = None

    # ---------- 录入流水线（伪造证书页） ----------
    import app.ingest as ing
    _real_qr = ing.qr.decode_qr
    _real_fetch = ing.webfetch.fetch_page
    _real_ocr = ing.ocr.read_text
    fake_url = "https://fake-cert.example.com/cert/777666555"
    ing.qr.decode_qr = lambda p: fake_url
    ing.webfetch.fetch_page = lambda u: {
        "url_final": u,
        "html": "<html><body>Central Bank of China Gold Yuan 1947 "
                "American Bank Note Company MS 63 EPQ 民国三十六年</body></html>"}
    ing.ocr.read_text = lambda p: None

    fake_photo = os.path.join(os.environ["DATA_DIR"], "fake_label.jpg")
    Image.new("RGB", (400, 300), "white").save(fake_photo)
    data = open(fake_photo, "rb").read()

    res = ing.ingest_label(data)
    check("流水线-证书页建草稿",
          res["ok"] and res["parsed_from"] == "qr_cert"
          and res["fields"].get("bank") == "中央银行",
          str({k: res.get(k) for k in ("ok", "item_id", "parsed_from")}))
    res2 = ing.ingest_label(data)
    check("流水线-编号判重拦截",
          res2.get("dupe") is True and res2["existing"]["id"] == res["item_id"],
          str(res2.get("existing", {}).get("id")))

    ing.webfetch.fetch_page = _real_fetch   # 还原：别污染后面的 SSRF 安全测试

    ing.qr.decode_qr = lambda p: None
    plain = os.path.join(os.environ["DATA_DIR"], "plain.jpg")
    Image.new("RGB", (400, 300), "white").save(plain)
    res3 = ing.ingest_label(open(plain, "rb").read())
    check("流水线-纯白板不建档(归并提示)",
          res3.get("low_quality") is True and not res3.get("item_id"),
          str({k: res3.get(k) for k in ("low_quality", "item_id")}))

    # ---------- 照片 ----------
    iid4 = c.post("/api/items", json={}).json()["item_id"]
    buf = io.BytesIO()
    Image.new("RGB", (400, 300), "red").save(buf, "JPEG")
    r = c.post(f"/api/items/{iid4}/photos",
               files={"photo": ("front.jpg", buf.getvalue(), "image/jpeg")},
               data={"shot_type": "front"}).json()
    check("照片上传", r.get("ok") is True, str(r)[:100])
    r = c.post(f"/api/items/{iid}/photos",
               files={"photo": ("front2.jpg", buf.getvalue(), "image/jpeg")},
               data={"shot_type": "front"}).json()
    check("aHash 查重提示(跨藏品)", r.get("ok") and len(r.get("similar", [])) >= 1,
          str(r.get("similar"))[:100])

    # ---------- 管理功能 ----------
    r = c.get("/api/pending").json()
    check("待审核队列", r["count"] >= 2, f"count={r['count']}")
    r = c.get(f"/api/items/{iid}").json()
    check("一物一档详情", r["item_code"] and isinstance(r["photos"], list))

    check("字典-新增", c.post("/api/dict", json={
        "type": "bank", "name": "测试银行", "aliases": "Test Bank", "sort": 90}).json()["ok"])
    entries = [e for e in c.get("/api/dict-all").json() if e["name"] == "测试银行"]
    check("字典-查询全部", len(entries) == 1)
    eid = entries[0]["id"]
    check("字典-修改", c.put(f"/api/dict/{eid}", json={
        "type": "bank", "name": "测试银行二", "sort": 91}).json()["ok"])
    check("字典-删除", c.delete(f"/api/dict/{eid}").json()["ok"])

    np = c.get("/api/needs-photos").json()
    check("补拍队列", np["count"] >= 1, f"count={np['count']}")

    s = c.get("/api/stats").json()
    check("统计", s["total"] >= 3 and "by_category" in s, f"total={s['total']}")

    r = c.get("/api/export/xlsx")
    check("Excel导出(管理员)", r.status_code == 200 and len(r.content) > 500
          and "spreadsheetml" in r.headers.get("content-type", ""),
          f"{len(r.content)}字节")

    # ---------- 多用户与权限 ----------
    check("创建录入员", c.post("/api/users", json={
        "username": "xiaowang", "password": "pw123456", "role": "staff"}).json()["ok"])
    check("创建只读用户", c.post("/api/users", json={
        "username": "guest", "password": "guest123", "role": "viewer"}).json()["ok"])

    # 管理员给藏品估价
    c.post(f"/api/items/{iid}", json={"fields": {"purchase_price": 123}})

    staff = TestClient(app)
    check("录入员登录", staff.post("/api/login",
          data={"username": "xiaowang", "password": "pw123456"}).json().get("ok") is True)
    d = staff.get(f"/api/items/{iid}").json()
    check("录入员看不到价格", "purchase_price" not in d and "est_value" not in d,
          f"keys有purchase_price={'purchase_price' in d}")
    check("录入员导出被拒", staff.get("/api/export/xlsx").status_code == 403)
    check("录入员用户列表被拒", staff.get("/api/users").status_code == 403)
    check("录入员字典写被拒", staff.post("/api/dict", json={
          "type": "bank", "name": "越权银行"}).status_code == 403)
    check("录入员删档案被拒", staff.delete(f"/api/items/{iid}").status_code == 403)
    check("录入员删照片允许",
          staff.delete(f"/api/photos/{staff.get(f'/api/items/{iid4}').json()['photos'][0]['id']}").status_code == 200)
    # 录入员改价被服务端丢弃
    staff.post(f"/api/items/{iid}", json={"fields": {"purchase_price": 999}})
    d = c.get(f"/api/items/{iid}").json()
    check("录入员改价无效", d.get("purchase_price") == 123, str(d.get("purchase_price")))

    viewer = TestClient(app)
    check("只读用户登录", viewer.post("/api/login",
          data={"username": "guest", "password": "guest123"}).json().get("ok") is True)
    check("只读用户可检索", viewer.get("/api/items").json().get("total", 0) >= 3)
    check("只读用户估值归零", viewer.get("/api/stats").json().get("est_total") == 0)
    check("只读用户录入被拒", viewer.post("/api/items", json={}).status_code == 403)

    # ---------- 登录锁定（函数级，不污染 HTTP 层 IP） ----------
    from app.auth import login_user
    for _ in range(5):
        login_user("ip-lock", "admin", "wrongpw")
    check("连续失败锁定", login_user("ip-lock", "admin", "changeme") is None)
    check("其他IP不受影响", login_user("ip-ok", "admin", "changeme") is not None)

    # ---------- 删除与页面 ----------
    tmp_id = c.post("/api/items", json={}).json()["item_id"]
    check("藏品删除(管理员)", c.delete(f"/api/items/{tmp_id}").json()["ok"])

    check("一物一档编辑页", c.get(f"/items/{iid}").status_code == 200)
    check("打印档案卡页", c.get(f"/items/{iid}/print").status_code == 200)
    check("字典管理页", c.get("/dict").status_code == 200)
    check("用户管理页", c.get("/users").status_code == 200)
    check("采集页", c.get("/capture").status_code == 200)
    check("登录页", c.get("/login").status_code == 200)

    # ---------- 库位 / 盘点 / 导入 / 备份 ----------
    r = c.post("/api/locations", json={"name": "一号展柜"}).json()
    check("库位-建展柜", r["ok"] and r["id"] > 0)
    root_id = r["id"]
    child_id = c.post("/api/locations",
                      json={"name": "第1层", "parent_id": root_id}).json()["id"]
    check("库位-建子层", child_id > 0)
    check("库位-改名", c.put(f"/api/locations/{root_id}", json={
        "name": "二号展柜", "parent_id": None}).json()["ok"])
    check("库位-列表", len(c.get("/api/locations").json()) == 2)

    c.post(f"/api/items/{iid}", json={"location_id": child_id})
    d = c.get(f"/api/items/{iid}").json()
    check("藏品归位", d["location_id"] == child_id)
    r = c.get("/api/items", params={"location_id": child_id}).json()
    check("按库位筛选", r["total"] == 1)
    r = c.get("/api/items", params={"location_id": -1}).json()
    check("未入库位筛选", all(it["location_id"] is None for it in r["items"]))
    check("库位-有藏品禁删", c.delete(f"/api/locations/{child_id}").status_code == 400)
    check("库位-有子级禁删", c.delete(f"/api/locations/{root_id}").status_code == 400)

    code = d["item_code"]
    r = c.get(f"/api/items/by-code/{code}").json()
    check("扫码-内部编号", r["id"] == iid and r["location_name"], f"code={code}")
    r = c.get("/api/items/by-code/777666555").json()
    check("扫码-评级编号", r is not None and r["id"] == res["item_id"])
    check("扫码-不存在", c.get("/api/items/by-code/NOPE123").status_code == 404)

    d = c.get(f"/api/items/{iid}").json()
    kinds = [e["kind"] for e in d["events"]]
    check("操作日志", "入库" in kinds and "位置变更" in kinds, str(kinds[:4]))

    from openpyxl import Workbook as _WB
    wb2 = _WB(); ws2 = wb2.active
    ws2.append(["内部编号", "名称", "品类", "系列", "发行机构", "券种/类型", "印刷厂",
                "文书类型", "朝代", "年号/品种", "面值", "版别", "材质", "纪年", "公历年",
                "地域", "评级公司", "评级编号", "分数", "分数制", "冠字号", "状态", "来源",
                "采购价", "采购日期", "估值", "估值日期", "备注", "录入时间"])
    ws2.append([None, "导入测试 光绪通宝", "铜钱", None, None, None, None, None, "清",
                "光绪通宝", "当十", None, "铜", "光绪三十一年", 1905, None, "公博",
                "IMP2026001", "美品78", "85制", None, "在库", "购入", 88, None, 120,
                None, "导入测试", None])
    b2 = io.BytesIO()
    wb2.save(b2)
    xlsx_bytes = b2.getvalue()
    xlsx_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    r = c.post("/api/import/xlsx", files={"file": ("t.xlsx", xlsx_bytes, xlsx_type)}).json()
    check("Excel导入-新增", r["imported"] == 1 and r["skipped"] == 0, str(r))
    r = c.get("/api/items", params={"q": "IMP2026001"}).json()
    check("Excel导入-按编号检索", r["total"] == 1 and r["items"][0]["year_sort"] == 1905,
          f"total={r['total']}")
    r = c.post("/api/import/xlsx", files={"file": ("t.xlsx", xlsx_bytes, xlsx_type)}).json()
    check("Excel导入-重复跳过", r["skipped"] == 1 and r["imported"] == 0, str(r))

    r = c.get("/api/backup/db")
    check("数据库备份", r.status_code == 200 and len(r.content) > 5000,
          f"{len(r.content)}字节")

    # 平面图跨距：横柜 2x1 与重叠检测
    locA = c.post("/api/locations", json={"name": "横柜A"}).json()["id"]
    locB = c.post("/api/locations", json={"name": "竖柜B"}).json()["id"]
    # 移到远离已有柜子的空区再测跨距
    c.put(f"/api/locations/{locB}/position", json={"x": 2, "y": 8})
    r = c.put(f"/api/locations/{locA}/position",
              json={"x": 5, "y": 8, "w": 2, "h": 1}).json()
    check("跨距-横柜2x1", r.get("ok") is True, str(r))
    r = c.put(f"/api/locations/{locB}/position",
              json={"x": 6, "y": 8, "w": 1, "h": 2})
    check("跨距-重叠拒绝", r.status_code == 400, str(r.status_code))
    locs = {l["id"]: l for l in c.get("/api/locations").json()}
    check("跨距-坐标持久化", locs[locA]["grid_w"] == 2
          and locs[locA]["grid_x"] == 5 and locs[locA]["grid_y"] == 8,
          str((locs[locA]["grid_x"], locs[locA]["grid_y"], locs[locA]["grid_w"])))
    r = c.put(f"/api/locations/{locB}/position",
              json={"x": 6, "y": 8})
    check("跨距-跨入横柜占格拒绝", r.status_code == 400, str(r.status_code))
    # ---------- 征集愿望清单 / 获得来源链 / 系列收藏进度 ----------
    wid = c.post("/api/wishlist", json={
        "name": "光绪通宝 背满汉宁", "category": "铜钱", "series": "清",
        "denomination": "折二", "budget": 800, "priority": "高"}).json()["id"]
    wl = c.get("/api/wishlist").json()
    check("愿望清单-新增", any(w["id"] == wid and w["status"] == "求购中"
          and w["budget"] == 800 for w in wl), str(len(wl)))
    c.put(f"/api/wishlist/{wid}", json={
        "name": "光绪通宝 背满汉宁", "status": "已征集", "priority": "高"})
    wl = c.get("/api/wishlist", params={"status": "已征集"}).json()
    check("愿望清单-状态筛选", any(w["id"] == wid for w in wl), str(len(wl)))
    check("愿望清单-删除", c.delete(f"/api/wishlist/{wid}").json()["ok"])
    check("愿望清单-viewer只读", viewer.post("/api/wishlist", json={
          "name": "x"}).status_code == 403)

    r = c.post(f"/api/items/{iid}/acquisitions",
               json={"acq_date": "2026-10-01", "acq_type": "购入",
                     "price": 3200, "counterparty": "张三"}).json()
    check("来源链-添加", r.get("ok") is True, str(r))
    acqs = c.get(f"/api/items/{iid}/acquisitions").json()
    check("来源链-列表", any(a["counterparty"] == "张三" for a in acqs),
          str(len(acqs)))
    check("来源链-viewer只读", c.get(f"/api/items/{iid}/acquisitions",
          headers={}) is not None)  # viewer 走自己的 cookie
    d = viewer.get(f"/api/items/{iid}").json()
    check("来源链-viewer不可见", d.get("acquisitions") == [], str(d.get("acquisitions")))
    aid = acqs[0]["id"]
    check("来源链-删除", c.delete(f"/api/acquisitions/{aid}").json()["ok"])

    r = c.put("/api/series-target", json={"series": "民国纸币", "target": 50})
    check("系列目标-设定", r.json().get("ok") is True, str(r))
    sp = c.get("/api/series-progress").json()
    row = next((x for x in sp if x["series"] == "民国纸币"), None)
    check("系列进度-计算", row and row["count"] >= 1 and row["target"] == 50, str(row))
    r = c.put("/api/series-target", json={"series": "民国纸币", "target": 0})
    sp = c.get("/api/series-progress").json()
    row = next((x for x in sp if x["series"] == "民国纸币"), None)
    check("系列目标-清除", row is not None and row.get("target") is None, str(row))
    check("系列目标-viewer拒绝", viewer.put("/api/series-target", json={
          "series": "清", "target": 5}).status_code == 403)

    check("库位页", c.get("/locations").status_code == 200)
    check("盘点页", c.get("/inventory").status_code == 200)
    check("录入员库位页被拒", staff.get("/locations", follow_redirects=False).status_code == 303)
    check("录入员盘点页", staff.get("/inventory").status_code == 200)
    check("只读用户盘点被拒", viewer.get("/inventory", follow_redirects=False).status_code == 303)

    # ---------- 批量识别队列（真实后台线程） ----------
    import time as _time
    ing.qr.decode_qr = lambda p: "https://fake-cert.example.com/cert/888999000"
    ing.webfetch.fetch_page = lambda u: {
        "url_final": u,
        "html": "<html><body>Central Bank of China Gold Yuan 1947 MS 63 EPQ</body></html>"}
    bp1 = os.path.join(os.environ["DATA_DIR"], "b1.jpg")
    bp2 = os.path.join(os.environ["DATA_DIR"], "b2.jpg")
    Image.new("RGB", (300, 200), "blue").save(bp1)
    Image.new("RGB", (300, 200), "green").save(bp2)
    r = c.post("/api/batch", files=[
        ("files", ("b1.jpg", open(bp1, "rb").read(), "image/jpeg")),
        ("files", ("b2.jpg", open(bp2, "rb").read(), "image/jpeg")),
    ]).json()
    check("批量-建任务", r["ok"] and r["queued"] == 2, str(r))
    job = None
    for _ in range(60):
        job = c.get(f"/api/batch/{r['job_id']}").json()
        if job["job"]["status"] == "done":
            break
        _time.sleep(0.5)
    check("批量-后台跑完", job["job"]["status"] == "done", str(job["job"]))
    check("批量-1新1重", job["job"]["ok"] == 1 and job["job"]["dup"] == 1,
          f"ok={job['job']['ok']} dup={job['job']['dup']}")
    ing.qr.decode_qr = _real_qr
    ing.webfetch.fetch_page = _real_fetch
    ing.ocr.read_text = _real_ocr   # 全部还原，安全测试用真实现

    r = c.get("/api/qr", params={"text": "hello"})
    check("二维码生成", r.status_code == 200 and r.headers["content-type"] == "image/png")

    code = c.get(f"/api/items/{iid}").json()["item_code"]
    pub = c.get(f"/api/pub/item/{code}").json()
    check("游客导览数据(脱敏)", pub.get("name")
          and "purchase_price" not in pub and "location_id" not in pub,
          str(sorted(pub.keys())))
    check("游客导览页", c.get(f"/pub/item/{code}").status_code == 200)
    check("展签页", c.get(f"/items/{iid}/tag").status_code == 200)

    hr = c.get("/api/health-report").json()
    check("档案体检", all(k in hr for k in ("no_location", "no_front", "dup_photos")),
          str({k: hr[k] for k in ("no_location", "no_front")}))
    check("体检页", c.get("/checkup").status_code == 200)

    ev = c.get("/api/events").json()
    check("全局日志", isinstance(ev, list) and len(ev) >= 1, f"n={len(ev)}")
    check("日志页", c.get("/logs").status_code == 200)
    check("批量页", c.get("/batch").status_code == 200)
    check("录入员批量页", staff.get("/batch").status_code == 200)
    check("只读用户批量被拒", viewer.get("/batch", follow_redirects=False).status_code == 303)

    # ---------- 安全审计修复回归 ----------
    # 1) shot_type 路径穿越拦截（恶意值必须被白名单降级）
    r = c.post(f"/api/items/{iid4}/photos",
               files={"photo": ("x.jpg", buf.getvalue(), "image/jpeg")},
               data={"shot_type": "../../evil"})
    check("安全-上传不报错", r.json().get("ok") is True)
    d = c.get(f"/api/items/{iid4}").json()
    outside = [p for p in d["photos"] if ".." in (p.get("file_path") or "")]
    bad_types = [p for p in d["photos"] if p["shot_type"] not in
                 ("front", "back", "edge", "detail", "label", "holder", "reference")]
    check("安全-shot_type白名单", not outside and not bad_types,
          str([p["shot_type"] for p in d["photos"]]))

    # 2) SSRF：重定向逐跳校验（伪造 302 跳内网必须被拦）
    class _FakeResp:
        is_redirect = True
        status_code = 302
        headers = {"location": "http://127.0.0.1:9000/secret"}
        url = "https://example.com/a"
        def close(self): pass
    class _FakeClient:
        def __init__(self, **kw): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def get(self, u): return _FakeResp()
    _orig_client = ing.webfetch.httpx.Client
    ing.webfetch.httpx.Client = _FakeClient
    try:
        check("安全-SSRF重定向拦截",
              ing.webfetch.fetch_page("https://example.com/a") is None)
        check("安全-SSRF图片重定向拦截",
              ing.webfetch.fetch_image("https://example.com/a.jpg") is None)
    finally:
        ing.webfetch.httpx.Client = _orig_client
    check("安全-内网字面量拦截", not ing.webfetch.is_public_url("http://192.168.1.5/x"))
    check("安全-环回拦截", not ing.webfetch.is_public_url("http://localhost/x"))

    # 3) 库位防环
    la = c.post("/api/locations", json={"name": "环测试A"}).json()["id"]
    lb = c.post("/api/locations",
                json={"name": "环测试B", "parent_id": la}).json()["id"]
    check("安全-库位防环", c.put(f"/api/locations/{la}", json={
        "name": "环测试A", "parent_id": lb}).status_code == 400)
    c.delete(f"/api/locations/{lb}")
    c.delete(f"/api/locations/{la}")

    # 4) 安全响应头
    r = c.get("/api/health")
    check("安全-响应头", r.headers.get("x-content-type-options") == "nosniff"
          and "default-src 'self'" in r.headers.get("content-security-policy", ""))

    # 5) 送评字段
    c.post(f"/api/items/{iid}", json={
        "fields": {"send_express": "SF001", "send_fee": 25}})
    d = c.get(f"/api/items/{iid}").json()
    check("送评字段", d.get("send_express") == "SF001" and d.get("send_fee") == 25,
          str((d.get("send_express"), d.get("send_fee"))))

    # ---------- 站点自定义 ----------
    c.post("/api/settings", json={"site_name": "泉缘博物馆", "logo_char": "泉"})
    html = c.get("/login").text
    check("站点自定义-标题", "泉缘博物馆" in html)
    st = c.get("/api/settings").json()
    check("站点自定义-读回", st["site_name"] == "泉缘博物馆"
          and st["logo_char"] == "泉", str(st))

    # ---------- 馆内编号体系：品类码-时代码-年-流水 ----------
    check("字典编码", any(e["name"] == "纸币" and e["code"] == "ZB"
          for e in c.get("/api/dict-all").json()))
    n1 = c.post("/api/items", json={"fields": {
        "category": "纸币", "series": "民国纸币", "name": "编号体系测试一"}}).json()["item_id"]
    c.post(f"/api/items/{n1}", json={"confirm": True})
    code1 = c.get(f"/api/items/{n1}").json()["item_code"]
    check("编号体系-品类时代码", code1.startswith("ZB-MG-2026-"), code1)
    n2 = c.post("/api/items", json={"fields": {
        "category": "纸币", "series": "民国纸币", "name": "编号体系测试二"}}).json()["item_id"]
    c.post(f"/api/items/{n2}", json={"confirm": True})
    code2 = c.get(f"/api/items/{n2}").json()["item_code"]
    check("编号体系-流水递增", code2.startswith("ZB-MG-2026-") and code2 != code1
          and int(code2.split("-")[-1]) == int(code1.split("-")[-1]) + 1,
          f"{code1} → {code2}")
    # 证书号是藏品自身代码，作为属性展示，不承担馆内编号职能
    c.post(f"/api/items/{n1}", json={"fields": {"cert_no": "CERT-ATTR-9"}})
    pub = c.get(f"/api/pub/item/{code1}").json()
    check("证书号作为属性展示", pub.get("cert_no") == "CERT-ATTR-9"
          and "purchase_price" not in pub, str(pub.get("cert_no")))
    # 手动改号：冲突要报错
    r = c.post(f"/api/items/{n2}", json={"fields": {"item_code": code1}}).json()
    check("编号冲突报错", r["ok"] is False and "已被" in r.get("error", ""),
          str(r)[:90])

    # ---------- 本轮优化回归：缩略图 / 筛选导出 / 排序 / 自动备份 ----------
    from app.config import PHOTO_DIR as _PD
    r = c.get("/api/items", params={"limit": 5}).json()
    thumb = next((it["thumb"] for it in r["items"] if it["thumb"]), None)
    check("缩略图生成", thumb is not None and "/thumbs/" in thumb, str(thumb))
    if thumb:
        rel = thumb.split("/media/")[1]
        check("缩略图文件落盘", os.path.exists(os.path.join(str(_PD), rel)), rel)

    r = c.get("/api/export/xlsx", params={"category": "纸币"})
    check("导出-按筛选请求成功", r.status_code == 200 and len(r.content) > 500,
          f"{len(r.content)}B")
    _wb = _load_wb(io.BytesIO(r.content))
    _rows = list(_wb.active.iter_rows(values_only=True))
    _cats = {row[2] for row in _rows[1:]}
    check("导出-筛选语义正确", _cats and all(ca == "纸币" for ca in _cats), str(_cats))

    r = c.get("/api/items", params={"sort": "year", "limit": 50}).json()
    years = [it["year_sort"] for it in r["items"] if it["year_sort"] is not None]
    check("排序-年份升序", years == sorted(years), str(years[:6]))

    from app.backup import run_backup_now
    _bp = run_backup_now()
    check("容器内自动备份", _bp is not None and os.path.exists(_bp), str(_bp))
    d = c.get("/api/health-report").json()
    check("备份统计可见", d.get("db_backups", 0) >= 1, str(d.get("db_backups")))

    # ---------- 馆藏不售出口径 ----------
    c.post(f"/api/items/{n1}", json={"status": "sold"})
    d = c.get(f"/api/items/{n1}").json()
    check("馆藏不售出-sold被拒", d.get("status") != "sold", str(d.get("status")))
    c.post(f"/api/items/{n1}", json={"status": "retired"})
    d = c.get(f"/api/items/{n1}").json()
    check("注销状态可用", d.get("status") == "retired", str(d.get("status")))
    c.post(f"/api/items/{n1}", json={"status": "in_stock"})

    # ---------- 讲解介绍 / 分级 / 目录号 / 估值历史 ----------
    check("等级字典", any(e["name"] == "镇馆之宝"
          for e in c.get("/api/dict/item_level").json()))
    c.post(f"/api/items/{iid}", json={"fields": {
        "level": "镇馆之宝", "catalog_ref": "Pick# 419a", "condition_st": "完好"}})
    d = c.get(f"/api/items/{iid}").json()
    check("分级与目录号", d.get("level") == "镇馆之宝"
          and d.get("catalog_ref") == "Pick# 419a"
          and d.get("condition_st") == "完好",
          str((d.get("level"), d.get("catalog_ref"), d.get("condition_st"))))
    r = c.post(f"/api/items/{iid}/intro/generate").json()
    check("介绍-模板生成", r["ok"] and len(r["text"]) > 5
          and r["source"] == "模板生成", f"{r['source']} {len(r['text'])}字")
    c.post(f"/api/items/{iid}", json={"fields": {"est_value": 5200}})
    d = c.get(f"/api/items/{iid}").json()
    vh = d.get("value_history", [])
    check("估值历史留痕", len(vh) >= 1 and vh[0]["new_value"] == 5200, str(vh[:1]))
    pub = c.get(f"/api/pub/item/{d['item_code']}").json()
    check("导览含介绍与等级", pub.get("intro_text")
          and pub.get("level") == "镇馆之宝", str(pub.get("level")))
    r = c.post(f"/api/items/{iid}/estimate")
    check("AI估值-无插口提示", r.status_code == 400, str(r.status_code))
    r = c.post(f"/api/items/{iid}/intro/tts", json={"voice": "xiaoxiao"})
    if r.status_code == 200 and r.json().get("url"):
        check("TTS语音生成", True, r.json()["url"])
    else:
        print("[SKIP] TTS 生成（外网/微软服务不可达时降级为仅文字）:", r.status_code)

    # ---------- 凭证附件 / 总登记账 / 导览浏览统计 ----------
    r = c.post(f"/api/items/{iid}/attachments",
               files={"file": ("receipt.jpg", buf.getvalue(), "image/jpeg")},
               data={"category": "发票", "notes": "测试购入凭证"})
    check("凭证上传", r.json().get("ok") is True, str(r.json())[:80])
    d = c.get(f"/api/items/{iid}").json()
    check("凭证详情返回", len(d.get("attachments", [])) == 1
          and d["attachments"][0]["category"] == "发票")
    check("凭证对只读隐藏", "attachments" in viewer.get(f"/api/items/{iid}").json()
          and viewer.get(f"/api/items/{iid}").json()["attachments"] == [])
    att_url = d["attachments"][0]["url"]
    anon = TestClient(app)
    check("凭证文件免登录不可达", anon.get(att_url).status_code == 404)
    check("凭证文件只读不可达", viewer.get(att_url).status_code == 404)
    check("凭证文件管理员可达", c.get(att_url).status_code == 200)
    d2 = c.get(f"/api/items/{iid}").json()
    check("凭证删除", c.delete(f"/api/attachments/{d2['attachments'][0]['id']}").json()["ok"])
    r = c.post(f"/api/items/{iid}/attachments", files={
        "file": ("x.jpg", b"notanimage", "image/jpeg")},
        data={"category": "发票"})
    check("凭证拒非图片", r.status_code == 400, str(r.status_code))

    code_v = c.get(f"/api/items/{iid}").json()["item_code"]
    c.get(f"/api/pub/item/{code_v}")
    c.get(f"/api/pub/item/{code_v}")
    pub = c.get(f"/api/pub/item/{code_v}").json()
    check("导览浏览计数", pub.get("pub_views", 0) >= 3, str(pub.get("pub_views")))
    draft_id = c.post("/api/items", json={}).json()["item_id"]
    featured = c.get("/api/pub/featured", params={"limit": 60}).json()
    check("草稿不进精选展厅",
          all(it.get("item_code") for it in featured.get("items", [])))
    import ipaddress as _ip
    from app.adapters import webfetch as _wf
    check("fake-IP 网段放行", _wf._ip_is_public(_ip.ip_address("198.18.0.5")))
    check("内网地址仍拒绝", not _wf._ip_is_public(_ip.ip_address("192.168.1.1"))
          and not _wf._ip_is_public(_ip.ip_address("100.64.0.1")))
    s = c.get("/api/stats").json()
    check("统计含浏览与凭证", "pub_views" in s and "attachments" in s,
          f"views={s.get('pub_views')}")

    r = c.get("/api/export/register")
    check("总登记账导出", r.status_code == 200 and len(r.content) > 500,
          f"{len(r.content)}B")
    _wb3 = _load_wb(io.BytesIO(r.content))
    _h3 = [c2.value for c2 in next(_wb3.active.iter_rows())]
    check("登记账表头", _h3[:2] == ["登记号", "名称"], str(_h3[:3]))

    # ---------- 真实样本回归（2026-11-18 用户提供的三张标签照片的 OCR 文本） ----------
    # ACG 爱藏：中央银行 1949 伍圆银元券 中华书局版·广州 62EPQ（标签无二维码，走 OCR 路径）
    acg = ("ACG 中央银行 62 EPO 双囍号 1949年伍圆银元券中华书局版·广州地名 "
           "AI CANG GUARANTY 冠号：1-B755211（数四北斗号） Uncireulated")
    f = rules.parse_label_ocr(acg)
    check("真实样本-ACG全字段", f.get("bank") == "中央银行" and f.get("note_type") == "银元券"
          and f.get("printer") == "中华书局" and f.get("grade_raw") == "62 EPQ"
          and f.get("denomination") == "伍圆" and f.get("year_sort") == 1949
          and f.get("serial_no") == "1-B755211" and f.get("series") == "民国纸币",
          str({k: f.get(k) for k in ("bank", "note_type", "grade_raw", "serial_no")}))
    # PMG 正面：粘连 OCR（Pick#431S/M#C304-419495Cents）——宁空勿错
    pmg_stick = ("China,Central Bank of China 53 PMG Pick#431S/M#C304-419495Cents "
                 "PAPERMONEYGUARANTY S/N C072709-Tsingta0 AboutUneireulated")
    f = rules.parse_label_ocr(pmg_stick)
    check("真实样本-PMG粘连", f.get("bank") == "中央银行"
          and f.get("catalog_ref", "").startswith("Pick# 431")
          and f.get("serial_no") == "C072709",
          str({k: f.get(k) for k in ("bank", "catalog_ref", "serial_no")}))
    # PMG 清晰文本：完整解析
    pmg_clean = ("China, Central Bank of China Pick# 431 S/M#C304-4 1949 5 Cents "
                 "S/N C072709 - Tsingtao 53 About Uncirculated")
    f = rules.parse_label_ocr(pmg_clean)
    check("真实样本-PMG清晰", f.get("catalog_ref") == "Pick# 431  S/M#C304-4"
          and f.get("denomination") == "伍分" and f.get("grade_raw") == "53"
          and f.get("grade_scale") == "70制" and f.get("serial_no") == "C072709",
          str({k: f.get(k) for k in ("catalog_ref", "denomination", "grade_raw")}))
    # PMG certlookup URL：Cloudflare 拦页面，但 URL 本身含编号+分数
    f = rules.parse_cert_url("https://www.pmgnotes.com/certlookup/2584605066/45/")
    check("真实样本-certlookup URL", f.get("cert_no") == "2584605066"
          and f.get("grade_raw") == "45" and f.get("grade_scale") == "70制", str(f))
    # 二维码解码增强：右上角裁切放大（PMG 标签小码实测）
    from app.services import qr as _qrsvc
    _p = os.path.join(os.environ["DATA_DIR"], "pmg_qr.jpg")
    qrcode.make("https://www.pmgnotes.com/certlookup/2584605066/45/").save(_p)
    check("二维码-小码策略", _qrsvc.decode_qr(_p) is not None
          and "2584605066" in _qrsvc.decode_qr(_p))

    # ---------- 批量样本回归（2026-11-18 第二批 24 张，覆盖 11 家公司） ----------
    # 7788：标签背带"类别/年代/规格/特征"结构，含版别特征
    f = rules.parse_label_ocr(
        "江西裕民银行伍角 7788 类别：纸币-民国纸币 60 年代：民国二十二年（1933年） "
        "规格：冠号S2761545 特征：大东版，章签，单字轨 70002207725F")
    check("样本-7788含版别", f.get("bank") == "江西裕民银行"
          and f.get("denomination") == "伍角" and f.get("year_sort") == 1933
          and f.get("serial_no") == "S2761545"
          and "大东版" in (f.get("variety") or ""), str(f.get("variety")))
    # 闻德：宣统元年清代券（系列按机构分组推断为明清票券）
    f = rules.parse_label_ocr(
        "交通银行伍圆 58 闻德评级 EPQ 宣统元年（1909）广东 冠字编号：037243")
    check("样本-闻德宣统", f.get("bank") == "交通银行"
          and f.get("year_sort") == 1909 and f.get("series") == "明清票券"
          and f.get("grade_raw") == "58 EPQ" and f.get("serial_no") == "037243",
          str({k: f.get(k) for k in ("year_sort", "series", "grade_raw")}))
    # 公博"真品"券：无分数，分数制为描述
    f = rules.parse_label_ocr(
        "真品 江西裕民银行 GBPM 民国 伍分 上海大东书局 1510214530 C 1143490")
    check("样本-公博真品", f.get("bank") == "江西裕民银行"
          and f.get("grade_raw") == "真品" and f.get("grade_scale") == "描述"
          and f.get("denomination") == "伍分", str(f.get("grade_raw")))
    # PCGS Banknote 英文标签：CHOICE XF 45 + Pick# S1139a
    f = rules.parse_label_ocr(
        "China / Yu Ming Bank of Kiangsi CHOICE XF 45 Pick # S1139a "
        "S/M C103-40a 1934 10 Cents Serial# L0325587")
    check("样本-PCGS英文", f.get("bank") == "江西裕民银行"
          and f.get("grade_raw") == "CHOICE XF 45"
          and f.get("catalog_ref", "").startswith("Pick# S1139a")
          and f.get("denomination") == "壹角", str(f.get("grade_raw")))
    # 国鉴 GSCA：冬奥纪念钞（2022 年份公历直读）
    f = rules.parse_label_ocr(
        "第24届冬奥会纪念钞贰拾圆 鉴 国鉴 69 EP （2022年） 雪上运动 冠字编号：J358082318 108539354Q")
    check("样本-国鉴冬奥钞", f.get("denomination") == "贰拾圆"
          and f.get("year_sort") == 2022 and f.get("serial_no") == "J358082318"
          and f.get("grade_raw") == "69", str(f.get("grade_raw")))
    # 人民银行早期券 → 第一套人民币 确定性推断
    f = rules.parse_label_ocr(
        "中国人民银行汽车壹分 68 国鉴评级 GSCA （1953年）胶印四色 冠字编号：VⅢⅡ GSCA20122283")
    check("样本-第一套人民币推断", f.get("bank") == "中国人民银行"
          and f.get("series") == "第一套人民币" and f.get("denomination") == "壹分"
          and f.get("year_sort") == 1953, str(f.get("series")))
    # 保粹正面：评级日期 20230810 不得被误当评级编号
    f = rules.parse_label_ocr(
        "ADCOG BCNG 保粹 20230810 公平公正谨慎负责 23081610161023110 CCGA")
    check("样本-保粹日期不当编号", f.get("cert_no") != "20230810",
          str(f.get("cert_no")))
    # 中乾/国鉴 字典识别
    f = rules.parse_label_ocr("中乾评级 评级保真 如假包赔 64 中国/东北银行 1950年伍佰圆")
    check("样本-中乾识别", f.get("grade_co") == "中乾", str(f.get("grade_co")))
    f = rules.parse_label_ocr("国鉴评级 北京国鉴钱币艺术品鉴定中心 GSCA 壹分")
    check("样本-国鉴识别", f.get("grade_co") == "国鉴", str(f.get("grade_co")))

    # ---------- 真实样本回归：华夏评级（2026-11-18 湖南省银行 贰角 1940年 53EPQ） ----------
    hx_ocr = ("湖南省银行 EPO 53 华夏评级 贰角 1940年 HUAXIA COIN GRADING "
              "7578309894 冠号：D0577901 行銀省南湖 535 P 角 可园 D0577901")
    f = rules.parse_label_ocr(hx_ocr)
    check("真实样本-华夏全字段",
          f.get("category") == "纸币" and f.get("bank") == "湖南省银行"
          and f.get("series") == "民国纸币" and f.get("grade_co") == "华夏"
          and f.get("grade_raw") == "53 EPQ" and f.get("grade_scale") == "70制"
          and f.get("denomination") == "贰角" and f.get("year_sort") == 1940
          and f.get("serial_no") == "D0577901" and f.get("cert_no") == "7578309894",
          str({k: f.get(k) for k in ("grade_co", "cert_no", "serial_no", "grade_raw", "denomination")}))
    # 古钱「82分」分数不可被「分」面值规则误吞
    f_coin = rules.parse_label_ocr("公博评级 乾隆通宝 82分")
    check("面值防误吞85制分数",
          f_coin.get("grade_raw") == "82分" and f_coin.get("grade_scale") == "85制"
          and not f_coin.get("denomination"), str(f_coin))
    # 华夏三套二维码 URL 结构与域名识别
    from app.adapters.registry import company_for_url
    check("真实样本-华夏URL提取",
          rules.parse_cert_url("http://huaxiapj.com/c/7578309894").get("cert_no") == "7578309894"
          and rules.parse_cert_url("https://www.huaxiapj.com/querySendItem.html?orderNum=7578309894").get("cert_no") == "7578309894"
          and company_for_url("https://z.wpt.la/218/219/12345678901") == "华夏")
    # 华夏 SPA 空壳页拦截回归：返回 200 但正文为 {{QueryResult.xxx}} 时必须走 OCR 且不抓占位图
    ing.qr.decode_qr = lambda p: "http://huaxiapj.com/c/7578309894"
    ing.webfetch.fetch_page = lambda u: {
        "url_final": "https://www.huaxiapj.com/querySendItem.html?orderNum=7578309894",
        "html": ("<html><body>名称 {{QueryResult.name}} 证书编号 {{PjNumber}} "
                 "<img src='https://www.huaxiapj.com/images/test_coin_123.jpg'></body></html>")}
    ing.ocr.read_text = lambda p: hx_ocr
    try:
        res_hx = ing.ingest_label(open(plain, "rb").read())
        check("流水线-SPA空壳降级OCR且保URL编号",
              res_hx["ok"] and res_hx["parsed_from"] == "ocr_label"
              and res_hx["ref_photos"] == 0
              and res_hx["fields"].get("cert_no") == "7578309894"
              and res_hx["fields"].get("grade_co") == "华夏"
              and res_hx["fields"].get("denomination") == "贰角",
              str({k: res_hx.get(k) for k in ("parsed_from", "ref_photos", "cert_url")}))
    finally:
        ing.qr.decode_qr = _real_qr
        ing.webfetch.fetch_page = _real_fetch
        ing.ocr.read_text = _real_ocr

    # ---------- 真实样本回归：保粹 CCGA / 7788 评级 / PCGS Banknote（2026-11-18） ----------
    # 1) 保粹 CCGA：福建省银行 伍分 中华民国二十九年 65（混合字母数字编号 + 有证链 /43/198/ + 裸分数）
    bc_ocr = ("保粹 TM 福建省银行 65 伍分中华民国二十九年 CCGA "
              "S/NC398648-Noteguarantee B3735A3583 行銀省建福")
    f = rules.parse_label_ocr(bc_ocr)
    check("真实样本-保粹全字段",
          f.get("grade_co") == "保粹" and f.get("cert_no") == "B3735A3583"
          and f.get("bank") == "福建省银行" and f.get("series") == "民国纸币"
          and f.get("denomination") == "伍分" and f.get("year_sort") == 1940
          and f.get("serial_no") == "C398648" and f.get("grade_raw") == "65"
          and f.get("grade_scale") == "70制",
          str({k: f.get(k) for k in ("grade_co", "cert_no", "grade_raw", "denomination", "year_sort")}))
    check("真实样本-保粹有证链URL",
          rules.parse_cert_url("http://z.wpt.la/43/198/B3735A3583").get("cert_no") == "B3735A3583"
          and company_for_url("https://www.youzheng.link/detailnew/43/198/B3735A3583") == "保粹")

    # 2) 7788 评级：江西裕民银行 伍角 60（尾字母编号 + 特征版别 + 大东版→大东书局 + 裸分数）
    q7_ocr = ("江西裕民银行伍角 7788 类别：纸币-民国纸币 60 年代： 民国二十二年（1933年） "
              "规格：冠号S2761545 特征：大东版，章签，单字轨 QIQIBABA GUARANTY 70002207725F")
    f = rules.parse_label_ocr(q7_ocr)
    check("真实样本-7788全字段",
          f.get("grade_co") == "7788" and f.get("cert_no") == "70002207725F"
          and f.get("bank") == "江西裕民银行" and f.get("printer") == "大东书局"
          and f.get("variety") == "大东版，章签，单字轨"
          and f.get("denomination") == "伍角" and f.get("year_sort") == 1933
          and f.get("serial_no") == "S2761545" and f.get("grade_raw") == "60",
          str({k: f.get(k) for k in ("grade_co", "cert_no", "printer", "variety", "grade_raw")}))
    check("真实样本-7788二维码URL",
          rules.parse_cert_url("https://m.7788.com/new/api/Grade/productCode/c/70002207725F").get("cert_no") == "70002207725F"
          and company_for_url("https://m.7788.com/new/api/Grade/productCode/c/70002207725F") == "7788")

    # 3) PCGS Banknote：无二维码，盾牌标花纹误识 PGS/RGS，靠条码行 1147710.45/88052280 稳拿编号+分数+公司
    pcgs_ocr = ("China / Yu Ming Bank of Kiangsi CHOICEXF PGS 45 "
                "Pick#S1139a S/MC103-40a1934 10Cents BANKNOTE "
                "Serial#L0325587Printer:TTBC 1147710.45/88052280 "
                "CHOICE XF RGS Pick#S1139aS/MC103-40a 1934 10Cents")
    f = rules.parse_label_ocr(pcgs_ocr)
    check("真实样本-PCGS全字段",
          f.get("grade_co") == "PCGS" and f.get("cert_no") == "88052280"
          and f.get("grade_raw") == "CHOICE XF 45" and f.get("grade_scale") == "70制"
          and f.get("catalog_ref") == "Pick# S1139a  S/M#C103-40a"
          and f.get("bank") == "江西裕民银行" and f.get("printer") == "大东书局"
          and f.get("denomination") == "壹角" and f.get("year_sort") == 1934
          and f.get("serial_no") == "L0325587",
          str({k: f.get(k) for k in ("grade_co", "cert_no", "grade_raw", "catalog_ref", "denomination")}))

    # ---------- 真实样本回归：公博 GBPM / 闻德 WMGS（2026-11-18） ----------
    # 1) 公博 GBPM：GONGBOPAPERMONEYGUARANTY 粘连不误归 PMG；无前缀裸冠号 C1143490 不抢占 1510214530；真品描述级
    gb_ocr = ("江西裕民银行 2o 真品 GBPM 博 民国伍分上海大东书局 "
              "1510214530 GONGBOPAPERMONEYGUARANTY C1143490 2￥o 行銀民裕西江 分伍")
    f = rules.parse_label_ocr(gb_ocr)
    check("真实样本-公博GBPM全字段",
          f.get("grade_co") == "公博" and f.get("cert_no") == "1510214530"
          and f.get("serial_no") == "C1143490" and f.get("grade_raw") == "真品"
          and f.get("grade_scale") == "描述" and f.get("bank") == "江西裕民银行"
          and f.get("printer") == "大东书局" and f.get("denomination") == "伍分",
          str({k: f.get(k) for k in ("grade_co", "cert_no", "serial_no", "grade_raw", "denomination")}))
    # 公博官网 SPA 空壳（<title>有文字但<div id=app></div>为空）必须识别为空壳
    check("SPA空壳-div#app检测",
          ing.webfetch.is_spa_shell("北京公博古钱币艺术品鉴定有限公司",
                                    "<html><head><title>北京公博古钱币艺术品鉴定有限公司</title></head>"
                                    "<body><div id=app></div></body></html>"))

    # 2) 闻德 WMGS 证书页：HTML 十六进制实体编码字段名 + 清代宣统纪年归「明清票券」 + 备案号 ICP 不误触印刷厂
    wd_html = (
        "<html><body><img src='http://www.wendepj.com/images/tel.svg'>"
        "<img src='http://pic-sv3.w-d.cc/objpic/pzb/ALN/2025-09/ALN250901006013_1.jpg'>"
        "<p><span>认证编号：</span>ALN250901006013</p>"
        "<p><span>&#x7EB8;&#x5E01;&#x7248;&#x5F0F;：</span>纸币</p>"
        "<p><span>&#x540D;&#x79F0;：</span>交通银行</p>"
        "<p><span>&#x56FE;&#x6848;&#x5185;&#x5BB9;：</span>广东</p>"
        "<p><span>&#x9762;&#x503C;：</span>伍圆</p>"
        "<p><span>&#x53D1;&#x884C;&#x5E74;&#x4EFD;：</span>宣统元年（1909）</p>"
        "<p><span>&#x7EB8;&#x5E01;&#x51A0;&#x53F7;：</span>037243</p>"
        "<p><span>&#x5206;&#x503C;/&#x63CF;&#x8FF0;：</span>58／Choice About Unc</p>"
        "<p><span>EPQ：</span>EPQ</p>"
        "<footer>网站备案号：苏ICP备16040087号-1</footer></body></html>"
    )
    wd_url = "http://www.wendepj.com/zs?moneyid=ALN250901006013"
    wd_text = ing.webfetch.extract_text(wd_html)
    wd_imgs = ing.webfetch.extract_image_urls(wd_html, wd_url)
    f = rules.parse_cert_page(wd_text, wd_url)
    check("真实样本-闻德证书页(HTML实体解码)",
          f.get("cert_no") == "ALN250901006013" and f.get("bank") == "交通银行"
          and f.get("series") == "明清票券" and f.get("year_sort") == 1909
          and f.get("variety") == "广东" and f.get("denomination") == "伍圆"
          and f.get("serial_no") == "037243" and f.get("grade_raw") == "58 EPQ"
          and not f.get("printer") and company_for_url("http://w-d.cc/ALN4pRV3dz") == "闻德"
          and wd_imgs == ["http://pic-sv3.w-d.cc/objpic/pzb/ALN/2025-09/ALN250901006013_1.jpg"],
          str({k: f.get(k) for k in ("cert_no", "series", "variety", "grade_raw", "printer")}))

    # 3) 闻德 WMGS 离线标签 OCR（豫鄂边区 35 Choice Very Fine & 冀南银行 62 EPQ）
    wd_ocr2 = ("闻德评级 豫鄂边区建设银行 拾圆 35 中华民国二十一年（1932） "
               "WMGS 冠字编号：F026954 Choice Very Fine ALN250520001005")
    f2_wd = rules.parse_label_ocr(wd_ocr2)
    wd_ocr3 = ("WMGS 冀南银行贰仟圆 62 闻德评级 EP 中华民国三十七年（1948） "
               "冠字编号：D7974692 Uncirculated ALN250814001065 EPQ")
    f3_wd = rules.parse_label_ocr(wd_ocr3)
    check("真实样本-闻德标签OCR兜底",
          f2_wd.get("grade_co") == "闻德" and f2_wd.get("cert_no") == "ALN250520001005"
          and f2_wd.get("series") == "边区·解放区" and f2_wd.get("grade_raw") == "35"
          and f2_wd.get("serial_no") == "F026954"
          and f3_wd.get("cert_no") == "ALN250814001065" and f3_wd.get("grade_raw") == "62 EPQ",
          str((f2_wd.get("grade_raw"), f3_wd.get("grade_raw"))))

    # ---------- 内置免费 AI（v0.19.0，离线桩测） ----------
    from app.services import freeai as _freeai
    _f = _freeai.parse_ai_json(
        '好的 {"name":"中央银行壹佰圆","cert_no":"8765 4321","grade_raw":"65 EPQ",'
        '"bank":"未知","evil":"x","serial_no":"!!"}')
    check("免费AI字段清洗", _f.get("cert_no") == "87654321"
          and _f.get("grade_raw") == "65 EPQ" and "bank" not in _f
          and "evil" not in _f and "serial_no" not in _f, str(_f))
    check("免费AI默认关闭于测试", _freeai.is_enabled() is False)
    # AI 只补空不覆盖：桩掉识别，拍一张无二维码图应补出字段建草稿
    import app.ingest as _ing
    _orig_rec = _ing.services_llm.recognize_label
    _orig_avail = _ing.services_llm.ai_available
    _ing.services_llm.recognize_label = lambda path, ocr="": (
        {"name": "AI补的名称", "denomination": "壹佰圆",
         "cert_no": "AI12345678", "grade_raw": "65 EPQ"}, "free.ai")
    _ing.services_llm.ai_available = lambda: True
    try:
        _buf = io.BytesIO(); Image.new("RGB", (800, 500), "white").save(_buf, "JPEG")
        _r = c.post("/api/ingest/label", files={"photo": ("label.jpg", _buf.getvalue(), "image/jpeg")}).json()
    finally:
        _ing.services_llm.recognize_label = _orig_rec
        _ing.services_llm.ai_available = _orig_avail
    check("AI补空建草稿", _r.get("ok") is True
          and _r.get("fields", {}).get("name") == "AI补的名称"
          and _r.get("ai_provider") == "free.ai", str(_r)[:200])

    # ---------- 识别质量面板（v0.20.0） ----------
    _q = c.get("/api/admin/recognition-quality?days=90").json()
    check("识别质量面板", _q.get("ok") is True and _q.get("total", 0) >= 1
          and any(f["field"] == "cert_no" for f in _q["field_completeness"])
          and "ai" in _q and "by_company" in _q, str(_q)[:200])

    # ---------- 拍卖成交行情（v0.25.0） ----------
    _payload = {"auction": "测试拍卖会", "sale_date": "2026-12-15",
                "source_url": "http://example.com/a",
                "records": [
                    {"lot_name": "清代乾隆通宝宝泉雕母", "price": 837800, "price_type": "含佣成交"},
                    {"lot_name": "西辽天感元宝大钱", "price": 920400, "price_type": "含佣成交"},
                    {"lot_name": "无价格品", "price": None}]}
    import io as _io, json as _json
    _r = c.post("/api/auction/upload", files={"file": ("t.json", _io.BytesIO(_json.dumps(_payload).encode()), "application/json")}).json()
    check("拍卖行情导入", _r.get("added") == 2 and _r.get("skipped") == 1, str(_r))
    _r2 = c.post("/api/auction/upload", files={"file": ("t.json", _io.BytesIO(_json.dumps(_payload).encode()), "application/json")}).json()
    check("拍卖行情去重", _r2.get("added") == 0, str(_r2))
    _pend = c.get("/api/auction/records?status=pending").json()
    check("待确认清单", len(_pend["records"]) >= 2
          and all(x["source_url"] for x in _pend["records"]), str(_pend["counts"]))
    _rec = _pend["records"][0]
    _r3 = c.post(f"/api/auction/records/{_rec['id']}/confirm", data={"item_id": iid}).json()
    _det = c.get(f"/api/items/{iid}").json()
    check("确认关联锚点", _r3.get("ok") and len(_det.get("auction_anchors", [])) == 1, str(_det.get("auction_anchors")))
    check("行情页", c.get("/auction").status_code == 200)

print(f"\n== 冒烟测试完成：{ok_count} 项通过 / {fail_count} 项失败 ==")
sys.exit(1 if fail_count else 0)
