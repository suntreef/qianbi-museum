"""拍卖成交行情导入（v0.25.0）——外部数据源，数据不进镜像。

数据仓库：suntreef/auction-prices（公开），按拍卖会分 JSON 文件，
index.json 列出场次。博物馆可配置数据源地址，一键检查更新导入新场次，
已导入场次按 (auction, lot_name, price) 去重；也支持手动上传 JSON/CSV。
价格为来源原文落槌价或含佣成交价（price_type 标注），绝不推算。
匹配：品名归一化包含匹配，唯一命中才自动关联，否则待确认。
成交价只作行情锚点，不写 est_value。
"""
import csv
import io
import json
import re
import urllib.request

DEFAULT_SOURCE = ("https://raw.githubusercontent.com/suntreef/"
                  "auction-prices/main/index.json")

_DYNASTY = ("春秋战国", "战国", "西汉", "新莽", "北宋", "南宋", "宋代", "西辽", "辽代",
            "金代", "西夏", "元代", "元末", "唐代", "五代", "十国至南宋", "明代",
            "清代", "清末", "商周", "西周", "当代")


def normalize(name: str) -> str:
    s = re.sub(r"[\s·・\-—_（）()【】\[\]]", "", name or "")
    for d in _DYNASTY:
        if s.startswith(d):
            s = s[len(d):]
            break
    return s


def match_item(conn, lot_name: str):
    key = normalize(lot_name)
    if len(key) < 3:
        return None
    hits = set()
    for row in conn.execute("SELECT id, name, era FROM item"):
        for field in (row["name"], row["era"]):
            f = normalize(field or "")
            if len(f) >= 3 and (f in key or key in f):
                hits.add(row["id"])
                break
    return hits.pop() if len(hits) == 1 else None


def import_records(conn, payload: dict) -> dict:
    """payload: {auction, sale_date, source_url, records:[{lot_name,price,price_type}]}"""
    auction = payload.get("auction") or "未知拍卖会"
    sale_date = payload.get("sale_date") or ""
    source_url = payload.get("source_url") or ""
    added = matched = skipped = 0
    for rec in payload.get("records", []):
        name = (rec.get("lot_name") or "").strip()
        price = rec.get("price")
        if not name or price in (None, ""):
            skipped += 1
            continue
        price = float(price)
        if conn.execute("SELECT 1 FROM auction_record WHERE auction=? "
                        "AND lot_name=? AND price=?",
                        (auction, name, price)).fetchone():
            skipped += 1
            continue
        item_id = match_item(conn, name)
        conn.execute(
            "INSERT INTO auction_record(auction, lot_name, price, price_type,"
            " sale_date, source_url, item_id, status) VALUES (?,?,?,?,?,?,?,?)",
            (auction, name, price, rec.get("price_type") or "成交",
             rec.get("sale_date") or sale_date,
             rec.get("source_url") or source_url,
             item_id, "matched" if item_id else "pending"))
        added += 1
        matched += 1 if item_id else 0
    conn.commit()
    return {"auction": auction, "added": added, "matched": matched,
            "pending": added - matched, "skipped": skipped}


def parse_upload(filename: str, raw: bytes) -> dict:
    text = raw.decode("utf-8-sig")
    if filename.lower().endswith(".csv"):
        rows = list(csv.DictReader(io.StringIO(text)))
        return {"auction": rows[0].get("auction", "手动导入") if rows else "手动导入",
                "sale_date": rows[0].get("sale_date", "") if rows else "",
                "source_url": rows[0].get("source_url", "") if rows else "",
                "records": rows}
    return json.loads(text)


def fetch_json(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "qianbi-museum"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def sync_from_source(conn, index_url: str) -> dict:
    """拉 index.json，逐场次拉取导入（去重在 import_records）。"""
    index = fetch_json(index_url)
    base = index_url.rsplit("/", 1)[0] + "/"
    results = []
    for entry in index.get("auctions", []):
        url = entry["file"]
        if not url.startswith("http"):
            url = base + url
        results.append(import_records(conn, fetch_json(url)))
    return {"auctions": results,
            "added": sum(r["added"] for r in results),
            "matched": sum(r["matched"] for r in results),
            "pending": sum(r["pending"] for r in results)}


def start_auto_sync():
    """后台每周自动同步拍卖行情（启动后检查，距上次 >6 天才拉）。"""
    import threading
    import time
    from datetime import datetime

    def _loop():
        time.sleep(120)
        while True:
            try:
                from .models import get_conn, get_setting, set_setting
                last = get_setting("auction_auto_sync_at", "")
                due = True
                if last:
                    try:
                        due = (datetime.now() - datetime.strptime(
                            last, "%Y-%m-%d %H:%M:%S")).days >= 6
                    except Exception:
                        due = True
                if due:
                    src = get_setting("auction_source_url", "") or DEFAULT_SOURCE
                    with get_conn() as conn:
                        r = sync_from_source(conn, src)
                    set_setting("auction_auto_sync_at",
                                datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
                    set_setting("auction_auto_sync_added", str(r["added"]))
            except Exception:
                pass
            time.sleep(12 * 3600)

    threading.Thread(target=_loop, daemon=True, name="auction-sync").start()
