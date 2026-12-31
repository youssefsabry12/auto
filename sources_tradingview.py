# -*- coding: utf-8 -*-
"""
مصدر الأسعار من TradingView.

⚠️ تنبيه مهم: الـ endpoint ده **مش API رسمي** من TradingView. هو اللي موقعهم
بيستخدمه في صفحاتهم، وبيشتغل من غير مفتاح، بس ممكن في أي وقت يتغير شكله،
أو يبطّأ، أو يبلوك. عشان كده كل حاجة بتتعامل معاه معزولة هنا في الملف ده لوحده:
لو وقف، بتتغير الدالة `quotes` بس، وباقي المحرك مبيتأثرش.

البيانات متأخرة 15 دقيقة على الأقل (delayed_streaming_900)، وده كفاية لملخص
آخر اليوم وتنبيهات على فترات، ومش كفاية للتداول اللحظي.

لو حبيت تبدله: أي مصدر بيرجّع dict بالشكل اللي تحت يشتغل من غير تغيير في المحرك.
    {"ok": True, "data": {"EGX:COMI": {"name": "COMI", "close": 128.6,
                                       "change": 1.09, "volume": 1775883,
                                       "delay_minutes": 15}},
     "error": "", "fetched_at": "2027-01-04T13:45:00+00:00"}
"""

import json
import urllib.request
import urllib.error
from datetime import datetime, timezone

SCAN_URL = "https://scanner.tradingview.com/{market}/scan"
COLUMNS = ["name", "close", "change", "volume", "update_mode"]

# خريطة أوضاع التحديث اللي بيرجّعها المصدر لعدد الدقايق
DELAY_MAP = {
    "streaming": 0,
    "delayed_streaming_60": 1,
    "delayed_streaming_300": 5,
    "delayed_streaming_600": 10,
    "delayed_streaming_900": 15,
    "delayed_streaming_1800": 30,
}


def normalize(symbol, market="egypt"):
    """COMI → EGX:COMI ، و EGX:COMI تفضل زي ما هي."""
    s = (symbol or "").strip().upper()
    if not s:
        return ""
    if ":" in s:
        return s
    prefix = {"egypt": "EGX", "egx": "EGX", "us": "NASDAQ", "saudi": "TADAWUL"}.get(market, "EGX")
    return f"{prefix}:{s}"


def quotes(symbols, market="egypt", timeout=25):
    """بيرجّع أسعار مجموعة رموز في نداء واحد."""
    fetched_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    tickers = [normalize(s, market) for s in symbols if s]
    if not tickers:
        return {"ok": False, "data": {}, "error": "مفيش رموز", "fetched_at": fetched_at}

    payload = {"symbols": {"tickers": tickers}, "columns": COLUMNS}
    req = urllib.request.Request(
        SCAN_URL.format(market=market),
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0 (compatible; personal-auto/1.0)",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read().decode("utf-8", "replace")
        raw = json.loads(body)
    except urllib.error.HTTPError as e:
        return {"ok": False, "data": {}, "error": f"HTTP {e.code}", "fetched_at": fetched_at}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "data": {}, "error": f"{type(e).__name__}: {e}", "fetched_at": fetched_at}

    data = {}
    for row in raw.get("data") or []:
        sym = row.get("s")
        d = row.get("d") or []
        rec = dict(zip(COLUMNS, d))
        mode = rec.get("update_mode") or ""
        data[sym] = {
            "name": rec.get("name") or sym,
            "close": rec.get("close"),
            "change": rec.get("change"),
            "volume": rec.get("volume"),
            "delay_minutes": DELAY_MAP.get(mode, None),
            "update_mode": mode,
        }

    if not data:
        return {"ok": False, "data": {}, "error": "رد فاضي من المصدر", "fetched_at": fetched_at}
    return {"ok": True, "data": data, "error": "", "fetched_at": fetched_at}
