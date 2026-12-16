# -*- coding: utf-8 -*-
"""v0.25.0 标签正反面影像专项回归（离线，不依赖外部网络与真实 OCR）。"""
import io
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["FREE_AI_ENABLED"] = "0"
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="qm-v170-")
os.environ.pop("LLM_API_KEY", None)
os.environ.pop("PUB_TOKEN", None)
os.environ["APP_PASSWORD"] = "changeme"

from PIL import Image  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from app.main import app  # noqa: E402
from app.config import APP_VERSION  # noqa: E402
from app import ingest as ing  # noqa: E402
from app.models import get_conn  # noqa: E402

REAL_EXTRACT_IMAGES = ing.webfetch.extract_image_urls
passed = failed = 0


def ck(name, cond, extra=""):
    global passed, failed
    print(("[PASS] " if cond else "[FAIL] ") + name + "  " + str(extra))
    if cond:
        passed += 1
    else:
        failed += 1


def image(color):
    buf = io.BytesIO()
    Image.new("RGB", (420, 300), color).save(buf, "PNG")
    return buf.getvalue()


def db_photos(item_id):
    with get_conn() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM photo WHERE item_id=? ORDER BY id", (item_id,)).fetchall()]


def db_count():
    with get_conn() as conn:
        return conn.execute("SELECT COUNT(*) FROM item").fetchone()[0]


def no_external():
    ing.qr.decode_qr = lambda _: None
    ing.ocr.read_text = lambda _: ""


def rich_ocr(text):
    ing.qr.decode_qr = lambda _: None
    ing.ocr.read_text = lambda _: text


def official(cert_no, images):
    url = f"https://www.pmgnotes.com/PMG/cert/{cert_no}"
    html = ("<html><body>Certification Number " + cert_no +
            " Central Bank of China $100 Gold Yuan 1947 Grading MS 63 EPQ</body></html>")
    ing.qr.decode_qr = lambda _: url
    ing.ocr.read_text = lambda _: ""
    ing.webfetch.fetch_page = lambda _: {"url_final": url, "html": html}
    ing.webfetch.extract_image_urls = lambda *args, **kwargs: [
        f"https://img.example/{i}" for i in range(len(images))]
    ing.webfetch.fetch_image = lambda u: images[int(u.rsplit("/", 1)[1])]


def airmb_qr_page(cert_no, images):
    """模拟爱藏证书页：装饰 Logo 在前，两张正反面高清图在后。"""
    url = f"http://pj.airmb.com/dc/{cert_no}"
    html = f"""<html><body>
      <h1>{cert_no}-爱藏评级证书</h1>
      <img src="/_next/image?url=%2F_next%2Fstatic%2Fmedia%2Fsubtitle2.png&amp;w=640">
      <img src="/dc/title0708_1.png">
      <div>藏品 1947年壹佰圆 地方流通券</div>
      <div>冠号 FR84623</div><div>发行单位 热河省银行</div>
      <div>评分 30 EPQ</div><div>证书编号 {cert_no}</div>
      <img src="https://example.com/pingji_images/{cert_no}-1.jpg">
      <img src="https://example.com/pingji_images/{cert_no}-2.jpg">
      <img src="/dc/seal.png"><img src="/dc/bottom.png">
    </body></html>"""
    ing.qr.decode_qr = lambda _: url
    ing.ocr.read_text = lambda _: ""
    ing.webfetch.fetch_page = lambda _: {"url_final": url, "html": html}
    ing.webfetch.extract_image_urls = REAL_EXTRACT_IMAGES
    ing.webfetch.fetch_image = lambda u: (
        images[0] if u.endswith("-1.jpg") else images[1] if u.endswith("-2.jpg") else None)


def post_label(c, data, position="front", attach_to=None):
    fields = {"position": position}
    if attach_to:
        fields["attach_to"] = str(attach_to)
    return c.post("/api/ingest/label", files={"photo": ("label.png", data, "image/png")},
                  data=fields).json()


with TestClient(app) as c:
    ck("版本 0.25.0", APP_VERSION == "0.25.0", APP_VERSION)
    ck("管理员登录", c.post("/api/login", data={"username": "admin",
        "password": "changeme"}).json().get("ok") is True)

    # 1) 无官方图：正面采集照提升为 front，背面归并后提升为 back。
    rich_ocr("中央银行 金圆券 壹佰圆 民国三十六年 65 EPQ")
    before = db_count()
    front = post_label(c, image((200, 30, 30)))
    ck("正面建立草稿", front.get("ok") and front.get("item_id"), front)
    ck("正面采集照已保存", front.get("capture_saved") is True
       and front.get("photo_state", {}).get("active_front") is True, front.get("photo_state"))
    iid1 = front["item_id"]
    p1 = db_photos(iid1)
    ck("无官方图时正面为主图", [p["shot_type"] for p in p1] == ["front"], p1)
    ck("正面来源不是官方", p1[0]["origin"] == "archive" and not p1[0]["source_url"], p1[0])

    no_external()
    back = post_label(c, image((30, 30, 200)), "back", iid1)
    ck("背面归并同一件", back.get("ok") and back.get("attached") is True
       and back.get("item_id") == iid1, back)
    ck("背面信息少也保存", back.get("capture_saved") is True
       and back.get("photo_state", {}).get("active_back") is True, back.get("photo_state"))
    ck("背面未新建藏品", db_count() == before + 1, db_count())
    p1 = db_photos(iid1)
    ck("正反面均使用采集照", [p["shot_type"] for p in p1] == ["front", "back"], p1)

    # 2) 官方正反面齐全：采集照保留为 label_*，展示层只返回官方图。
    official("7000000001", [image((20, 120, 20)), image((20, 20, 120))])
    both = post_label(c, image((120, 20, 20)))
    iid2 = both["item_id"]
    p2 = db_photos(iid2)
    ck("官方图计数为 2", both.get("ref_photos") == 2, both.get("ref_photos"))
    ck("官方正反面生效", both.get("photo_state", {}).get("official_front") is True
       and both.get("photo_state", {}).get("official_back") is True, both.get("photo_state"))
    ck("临时采集照被降级", sorted(p["shot_type"] for p in p2) ==
       ["back", "front", "label_front"], [p["shot_type"] for p in p2])
    pub2 = c.get(f"/api/pub/item/id-{iid2}").json()
    ck("游客页不暴露临时照", len(pub2["photos"]) == 2
       and all("label_" not in u for u in pub2["photos"]), pub2["photos"])

    # 3) 只有一张官方图：另一面自动回退到现场采集照。
    official("7000000002", [image((20, 120, 20))])
    one = post_label(c, image((120, 20, 20)))
    iid3 = one["item_id"]
    no_external()
    back3 = post_label(c, image((20, 20, 120)), "back", iid3)
    p3 = db_photos(iid3)
    ck("单面官方图计数为 1", one.get("ref_photos") == 1, one.get("ref_photos"))
    ck("正面官方、背面采集", back3.get("photo_state", {}).get("official_front") is True
       and back3.get("photo_state", {}).get("official_back") is False
       and back3.get("photo_state", {}).get("active_back") is True, back3.get("photo_state"))
    ck("背面采集照已提升", any(p["shot_type"] == "back" and not p["source_url"] for p in p3), p3)
    pub3 = c.get(f"/api/pub/item/id-{iid3}").json()
    ck("游客页包含官方正面与采集背面", len(pub3["photos"]) == 2, pub3["photos"])

    # 4) 先采集、后遇到官方图：官方图到达后同面采集照立即隐藏。
    rich_ocr("中央银行 金圆券 壹佰圆 民国三十六年 65 EPQ")
    late = post_label(c, image((90, 20, 20)))
    iid4 = late["item_id"]
    no_external()
    post_label(c, image((20, 90, 20)), "back", iid4)
    official("7000000003", [image((20, 120, 20)), image((20, 20, 120))])
    late_official = post_label(c, image((20, 20, 90)), "back", iid4)
    p4 = db_photos(iid4)
    ck("后到官方图成为主图", late_official.get("photo_state", {}).get("official_front") is True
       and late_official.get("photo_state", {}).get("official_back") is True,
       late_official.get("photo_state"))
    ck("原采集照转为隐藏备查", sorted(p["shot_type"] for p in p4) ==
       ["back", "front", "label_back", "label_back", "label_front"],
       [p["shot_type"] for p in p4])

    # 删除官方正面后，同面最早一张采集照自动补位。
    official_front = next(p for p in p4 if p["shot_type"] == "front" and p["source_url"])
    deleted = c.delete(f"/api/photos/{official_front['id']}")
    p4_after = db_photos(iid4)
    active_front = [p for p in p4_after if p["shot_type"] == "front"]
    ck("删除官方主图成功", deleted.status_code == 200, deleted.text)
    ck("采集照自动补位正面", len(active_front) == 1 and not active_front[0]["source_url"],
       active_front)

    # 5) 背面二维码编号与正面草稿冲突时拒绝归并，且不新增照片。
    official("7000000004", [image((20, 120, 20))])
    conflict_front = post_label(c, image((100, 20, 20)))
    iid5 = conflict_front["item_id"]
    photo_before = len(db_photos(iid5))
    official("7000000005", [image((20, 120, 20))])
    conflict = post_label(c, image((20, 20, 100)), "back", iid5)
    ck("冲突编号拒绝归并", conflict.get("ok") is False and "不一致" in conflict.get("error", ""),
       conflict)
    ck("拒绝归并不写照片", len(db_photos(iid5)) == photo_before, db_photos(iid5))

    # 6) 正面信息过少不建空草稿。
    no_external()
    before_empty = db_count()
    empty = post_label(c, image((255, 255, 255)))
    ck("低质量正面不建空草稿", empty.get("low_quality") is True
       and db_count() == before_empty, empty)

    # 7) 爱藏证书页：Logo/装饰图过滤 + 两张官方图 + OCR/二维码文字核对。
    airmb_html = """<html><body>
      <img src="/_next/image?url=%2F_next%2Fstatic%2Fmedia%2Fsubtitle2.png&amp;w=640">
      <img src="/dc/title0708_1.png">
      <img src="https://example.com/pingji_images/19987817-1.jpg">
      <img src="https://example.com/pingji_images/19987817-2.jpg">
      <img src="/dc/seal.png"><img src="/dc/bottom.png">
    </body></html>"""
    extracted = REAL_EXTRACT_IMAGES(
        airmb_html, "http://pj.airmb.com/dc/19987817", limit=4)
    ck("爱藏证书页排除 Logo 与装饰图", extracted == [
        "https://example.com/pingji_images/19987817-1.jpg",
        "https://example.com/pingji_images/19987817-2.jpg"], extracted)

    rich_ocr("证书编号 19987817 热河省银行 1947年壹佰圆 地方流通券 "
             "冠号 WRONG123 评分 35 EPQ 爱藏评级")
    ocr_front = post_label(c, image((150, 20, 20)))
    iid6 = ocr_front["item_id"]
    before_qr = db_count()
    airmb_qr_page("19987817", [image((20, 120, 20)), image((20, 20, 120))])
    qr_back = post_label(c, image((20, 20, 150)), "back", iid6)
    ck("二维码背面仍归并同一件", qr_back.get("ok") is True
       and qr_back.get("item_id") == iid6 and db_count() == before_qr, qr_back)
    ck("爱藏两张官方正反面图入库", qr_back.get("ref_photos") == 2
       and qr_back.get("photo_state", {}).get("official_front") is True
       and qr_back.get("photo_state", {}).get("official_back") is True,
       qr_back.get("photo_state"))
    p6 = db_photos(iid6)
    official6 = [p for p in p6 if p["source_url"]]
    ck("官方图 URL 来自正反面而非 Logo", len(official6) == 2
       and {p["shot_type"] for p in official6} == {"front", "back"}
       and all("pingji_images" in p["source_url"] for p in official6),
       [(p["shot_type"], p["source_url"]) for p in official6])
    check6 = qr_back.get("field_check", {})
    conflict_keys = {x.get("field") for x in check6.get("conflicts", [])}
    ck("正面 OCR 与二维码文字已比对", check6.get("compared") is True
       and {"serial_no", "grade_raw"} <= conflict_keys,
       check6.get("conflicts"))
    item6 = c.get(f"/api/items/{iid6}").json()
    ck("冲突字段按二维码证书页校正", item6.get("serial_no") == "FR84623"
       and item6.get("grade_raw") == "30 EPQ"
       and item6.get("note_type") == "地方流通券",
       {k: item6.get(k) for k in ("serial_no", "grade_raw", "note_type")})
    ck("证书页校正写入操作日志", any(
       e.get("kind") == "证书页校正" for e in item6.get("events", [])),
       [e.get("kind") for e in item6.get("events", [])])
    pub6 = c.get(f"/api/pub/item/id-{iid6}").json()
    ck("游客页只展示两张官方图", len(pub6.get("photos", [])) == 2,
       pub6.get("photos"))
    with get_conn() as conn:
        raws = [r[0] or "" for r in conn.execute(
            "SELECT raw_json FROM recognition WHERE item_id=?", (iid6,)).fetchall()]
    ck("OCR 与证书页原文均留档", any("WRONG123" in r and "FR84623" in r
       and "field_check" in r and "page_text" in r for r in raws), len(raws))

    # 8) 页面与缓存结构。
    page = c.get("/capture").text
    ck("采集页默认只显示开始入口", 'id="startCaptureBtn"' in page
       and 'id="captureGuide" aria-live="polite" hidden' in page
       and 'id="captureActiveActions" hidden' in page)
    ck("采集页两步引导", "先拍标签正面" in page and "再拍标签背面" in page
       and "guideFront" in page and "guideBack" in page)
    ck("采集页两个独立相机输入", 'id="labelFrontInput"' in page
       and 'id="labelBackInput"' in page and "attach_to" in page)
    ck("本次采集绑定与结束逻辑", "activeCaptureItemId" in page
       and "function startCapture" in page and "function finishCapture" in page
       and 'id="cancelCaptureBtn"' in page)
    ck("确认卡显示二维码核对结果", "data-compare" in page
       and "updateCardComparison" in page and "二维码核对" in page)
    css = c.get("/static/app.css").text
    ck("字段核对提示样式", ".compare-hint" in css
       and ".compare-hint.bad" in css and ".compare-hint.ok" in css)
    detail = c.get(f"/items/{iid2}").text
    ck("档案页过滤临时照", "startsWith('label')" in detail)
    tag = c.get(f"/items/{iid2}/tag").text
    ck("展签页过滤临时照", "startsWith('label')" in tag)
    ck("CSS 缓存键 0.25.0", "app.css?v=0.25.0" in page)
    sw = c.get("/sw.js").text
    ck("SW 缓存键同步", "qianbi-v0.25.0" in sw and "app.css?v=0.25.0" in sw)

print(f"\n== v0.25.0 专项回归：{passed} 通过 / {failed} 失败 ==")
sys.exit(1 if failed else 0)
