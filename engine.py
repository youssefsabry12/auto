#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
محرك الأتمتة: بيشتغل على GitHub Actions كل ربع ساعة.

بيقرا config.json، بيشوف إيه اللي مستحق دلوقتي بتوقيت القاهرة، بينفذه،
وبيكتب النتيجة في state/ و logs/ عشان الصفحة تعرضها.

من غير أي مكتبات خارجية: كل حاجة من المكتبة القياسية في بايثون.
"""

import csv
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from html import unescape
from pathlib import Path

import sources_tradingview as tv

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Africa/Cairo")
except Exception:  # لو مفيش tzdata
    TZ = timezone(timedelta(hours=2))

ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / "config.json"
STATE_DIR = ROOT / "state"
LOGS_DIR = ROOT / "logs"
STATUS = STATE_DIR / "status.json"
EVENTS = STATE_DIR / "events.json"
SEEN = STATE_DIR / "seen.json"

UA = "Mozilla/5.0 (compatible; personal-auto/1.0; +https://github.com)"
DAY_KEYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
DAY_AR = {"mon": "الاثنين", "tue": "الثلاثاء", "wed": "الأربعاء", "thu": "الخميس",
          "fri": "الجمعة", "sat": "السبت", "sun": "الأحد"}
MONTH_AR = ["يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو",
            "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر"]
NO_SOURCE = "مقدرتش أقرا المصدر"


# ---------------------------------------------------------------- helpers
def now_utc():
    return datetime.now(timezone.utc)


def cairo(dt=None):
    return (dt or now_utc()).astimezone(TZ)


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return default


def write_json(path, obj):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")


def day_label(dt):
    c = cairo(dt)
    return f"{DAY_AR[DAY_KEYS[c.weekday()]]} {c.day} {MONTH_AR[c.month - 1]} · {c.hour:02d}:{c.minute:02d}"


def http_get(url, timeout=25):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return True, r.read().decode("utf-8", "replace"), ""
    except urllib.error.HTTPError as e:
        return False, "", f"HTTP {e.code}"
    except Exception as e:  # noqa: BLE001
        return False, "", f"{type(e).__name__}: {e}"


def http_post_json(url, payload, timeout=25):
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": UA}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return True, r.read().decode("utf-8", "replace"), ""
    except urllib.error.HTTPError as e:
        return False, "", f"HTTP {e.code}"
    except Exception as e:  # noqa: BLE001
        return False, "", f"{type(e).__name__}: {e}"


def text_lines(html):
    t = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", html or "")
    t = re.sub(r"(?i)<br\s*/?>", "\n", t)
    t = re.sub(r"(?i)</(p|div|li|tr|h[1-6]|section|article)>", "\n", t)
    t = re.sub(r"(?s)<[^>]+>", " ", t)
    t = unescape(t).replace("\u00a0", " ")
    out = []
    for line in t.split("\n"):
        line = re.sub(r"\s+", " ", line).strip()
        if len(line) > 1:
            out.append(line[:200])
    return out


def telegram_ready():
    return bool(os.environ.get("TELEGRAM_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID"))


def send_telegram(text):
    """بيرجّع (اتبعث؟, رسالة الخطأ)."""
    if not telegram_ready():
        return False, "تيليجرام مش متظبط"
    token = os.environ["TELEGRAM_TOKEN"]
    ok, body, err = http_post_json(
        f"https://api.telegram.org/bot{token}/sendMessage",
        {"chat_id": os.environ["TELEGRAM_CHAT_ID"], "text": text[:4000],
         "disable_web_page_preview": True})
    if not ok:
        return False, f"تيليجرام: {err}"
    try:
        j = json.loads(body)
        if not j.get("ok"):
            return False, f"تيليجرام: {j.get('description', 'رفض')}"
    except Exception:
        pass
    return True, ""


# ---------------------------------------------------------------- triggers
def next_schedule_run(tr, after):
    at = tr.get("at", "09:00")
    h, m = [int(x) for x in at.split(":")]
    days = tr.get("days") or DAY_KEYS
    for i in range(0, 9):
        cand = (after + timedelta(days=i)).replace(hour=h, minute=m, second=0, microsecond=0)
        if DAY_KEYS[cand.weekday()] in days and cand > after:
            return cand
    return None


def next_interval_run(tr, last_check, now):
    step = timedelta(minutes=float(tr.get("every_minutes", 60)))
    nxt = max((last_check or now) + step, now + timedelta(minutes=1))
    days = tr.get("days")
    hrs = tr.get("hours")
    start_h = int(hrs[0]) if hrs else 9
    for _ in range(0, 10):
        if days and DAY_KEYS[nxt.weekday()] not in days:
            nxt = (nxt + timedelta(days=1)).replace(hour=start_h, minute=0, second=0, microsecond=0)
            continue
        if hrs and not (int(hrs[0]) <= nxt.hour < int(hrs[1])):
            if nxt.hour >= int(hrs[1]):
                nxt = (nxt + timedelta(days=1)).replace(hour=start_h, minute=0, second=0, microsecond=0)
            else:
                nxt = nxt.replace(hour=start_h, minute=0, second=0, microsecond=0)
            continue
        return nxt
    return nxt


def schedule_due(tr, last_fire, now):
    days = tr.get("days") or DAY_KEYS
    if DAY_KEYS[now.weekday()] not in days:
        return False
    h, m = [int(x) for x in tr.get("at", "09:00").split(":")]
    target = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if now < target:
        return False
    if last_fire and last_fire >= target:
        return False
    # متبعتش حاجة قديمة لو الجهاز كان واقف: بنسمح بتأخير لحد window_hours
    if now - target > timedelta(hours=float(tr.get("window_hours", 3))):
        return False
    return True


def every_due(tr, last_check, now):
    minutes = float(tr.get("every_minutes", 60))
    if not last_check:
        return True
    return (now - last_check) >= timedelta(minutes=minutes)


def in_hours(tr, now):
    hrs = tr.get("hours")
    if not hrs:
        return True
    return int(hrs[0]) <= now.hour < int(hrs[1])


def parse_iso(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None


def compare(value, op, target):
    try:
        v, t = float(value), float(target)
    except Exception:
        return str(value) == str(target)
    return {">": v > t, "<": v < t, ">=": v >= t, "<=": v <= t, "==": v == t}.get(op, False)


def fetch_number(tr):
    """بيرجّع (نجح؟, الرقم, نص للعرض, وقت البيانات, خطأ)."""
    src = tr.get("source", "tradingview")
    if src == "tradingview":
        q = tv.quotes([tr.get("symbol", "")], market=tr.get("market", "egypt"))
        if not q["ok"]:
            return False, None, "", q["fetched_at"], q["error"]
        sym = tv.normalize(tr.get("symbol", ""), tr.get("market", "egypt"))
        row = q["data"].get(sym)
        if not row:
            return False, None, "", q["fetched_at"], "الرمز مش موجود في المصدر"
        field = tr.get("field", "close")
        val = row.get(field)
        shown = f"{row.get('name', sym)}: {val}"
        if field in ("close", "change") and isinstance(val, (int, float)):
            shown = f"{row.get('name', sym)}: {val:,.2f}" + ("%" if field == "change" else "")
        return True, val, shown, q["fetched_at"], ""
    if src == "json":
        ok, body, err = http_get(tr.get("url", ""))
        if not ok:
            return False, None, "", now_utc().isoformat(timespec="seconds"), err
        try:
            node = json.loads(body)
            for part in (tr.get("path") or "").split("."):
                if not part:
                    continue
                node = node[int(part)] if isinstance(node, list) else node[part]
        except Exception as e:  # noqa: BLE001
            return False, None, "", now_utc().isoformat(timespec="seconds"), f"المسار مش موجود: {e}"
        return True, node, str(node), now_utc().isoformat(timespec="seconds"), ""
    return False, None, "", now_utc().isoformat(timespec="seconds"), "مصدر مش معروف"


# ---------------------------------------------------------------- actions
def build_digest(act, tr):
    """ملخص أسهم. بيرجّع (نص الرسالة, نجح؟, قيمة قصيرة)."""
    symbols = act.get("symbols") or []
    title = act.get("title") or "ملخص"
    q = tv.quotes(symbols, market=act.get("market", "egypt"))
    stamp = day_label(now_utc())
    if not q["ok"]:
        return (f"⚠️ {NO_SOURCE}\n{title}: {q['error']}\n"
                f"🕒 المحاولة: {stamp}\n(مبعتش أرقام قديمة)"), False, NO_SOURCE
    rows, missing, delays = [], [], set()
    for s in symbols:
        sym = tv.normalize(s, act.get("market", "egypt"))
        r = q["data"].get(sym)
        if not r:
            missing.append(sym.split(":")[-1])
            continue
        close, chg = r.get("close"), r.get("change")
        arrow = "▲" if (chg or 0) > 0 else ("▼" if (chg or 0) < 0 else "•")
        name = (r.get("name") or sym.split(":")[-1])[:14]
        rows.append(f"{name}  {close:,.2f}  {arrow} {abs(chg or 0):.2f}%")
        if r.get("delay_minutes") is not None:
            delays.add(r["delay_minutes"])
    if not rows:
        return (f"⚠️ {NO_SOURCE}\n{title}: مفيش رموز صالحة في الرد\n🕒 {stamp}"), False, NO_SOURCE
    delay_txt = ""
    if delays:
        d = max(delays)
        delay_txt = "بيانات لحظية" if d == 0 else f"بيانات متأخرة {d} دقيقة"
    body = "\n".join(rows)
    msg = f"📊 {title} · {stamp}\n\n{body}"
    if missing:
        msg += f"\n\n⚠️ مش لاقي: {'، '.join(missing)}"
    msg += (f"\n\n🕒 اتقرأ: {stamp}"
            f"\n📡 {delay_txt or 'تأخير المصدر مش معروف'} · TradingView (مصدر غير رسمي)"
            "\n(لو السوق مقفول، دي أرقام آخر جلسة)")
    return msg, True, f"{len(rows)} رمز"


def run_page_changed(tr, seen, aid):
    key = f"page:{aid}"
    ok, html, err = http_get(tr.get("url", ""))
    stamp = now_utc().isoformat(timespec="seconds")
    if not ok:
        return {"ok": False, "fired": False, "error": f"{NO_SOURCE}: {err}", "data_ts": stamp}
    lines = text_lines(html)
    h = hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()
    prev = seen.get(key) or {}
    first = not prev.get("hash")
    new_lines = [l for l in lines if l not in set(prev.get("lines") or [])][:3]
    seen[key] = {"hash": h, "lines": lines[:250], "at": stamp}
    if first:
        return {"ok": True, "fired": False, "note": "أول قراءة، حفظنا الصفحة", "data_ts": stamp}
    if h == prev.get("hash"):
        return {"ok": True, "fired": False, "data_ts": stamp}
    body = "\n".join(f"• {l}" for l in new_lines) if new_lines else "• الصفحة اتغيرت (التغيير مش في أول الأسطر)"
    return {"ok": True, "fired": True, "data_ts": stamp,
            "message": f"👀 الصفحة اتغيرت\n{tr.get('url','')}\n\n{body}\n\n🕒 {day_label(now_utc())}",
            "value": "اتغيرت"}


def run_new_item(tr, seen, aid):
    key = f"feed:{aid}"
    ok, body, err = http_get(tr.get("url", ""))
    stamp = now_utc().isoformat(timespec="seconds")
    if not ok:
        return {"ok": False, "fired": False, "error": f"{NO_SOURCE}: {err}", "data_ts": stamp}
    items = []
    try:
        root = ET.fromstring(body.encode("utf-8"))
        for it in root.iter():
            tag = it.tag.split("}")[-1].lower()
            if tag in ("item", "entry"):
                title = link = ""
                for ch in it:
                    ctag = ch.tag.split("}")[-1].lower()
                    if ctag == "title":
                        title = (ch.text or "").strip()
                    elif ctag == "link":
                        link = ch.get("href") or (ch.text or "").strip()
                ident = link or title
                if ident:
                    items.append({"id": hashlib.sha1(ident.encode()).hexdigest()[:16],
                                  "title": title[:120], "link": link})
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "fired": False, "error": f"الملف مش RSS صالح: {e}", "data_ts": stamp}
    prev = seen.get(key) or {"ids": []}
    known = set(prev.get("ids") or [])
    words = [w.lower() for w in (tr.get("keywords") or [])]
    fresh = [i for i in items if i["id"] not in known]
    if words:
        fresh = [i for i in fresh if any(w in i["title"].lower() for w in words)]
    seen[key] = {"ids": ([i["id"] for i in items] + list(known))[:200], "at": stamp}
    if not fresh:
        return {"ok": True, "fired": False, "data_ts": stamp}
    head = tr.get("title") or "جديد"
    lines = [f"• {i['title']}" for i in fresh[:5]]
    return {"ok": True, "fired": True, "data_ts": stamp, "value": f"{len(fresh)} جديد",
            "message": f"📥 {head}\n\n" + "\n".join(lines) + f"\n\n🕒 {day_label(now_utc())}"}


def run_threshold(tr, seen, aid):
    ok, val, shown, data_ts, err = fetch_number(tr)
    key = f"th:{aid}"
    st = seen.get(key) or {}
    if not ok:
        return {"ok": False, "fired": False, "error": f"{NO_SOURCE}: {err}", "data_ts": data_ts}
    hit = compare(val, tr.get("op", ">"), tr.get("value"))
    prev_hit = bool(st.get("hit"))
    cooldown = float(tr.get("cooldown_hours", 6))
    last_fire = parse_iso(st.get("last_fire"))
    seen[key] = {"hit": hit, "value": val, "at": data_ts,
                 "last_fire": st.get("last_fire")}
    if not hit:
        return {"ok": True, "fired": False, "value": shown, "data_ts": data_ts}
    if prev_hit and last_fire and (now_utc() - last_fire) < timedelta(hours=cooldown):
        return {"ok": True, "fired": False, "value": shown, "data_ts": data_ts,
                "note": "فوق الحد بس في فترة تهدئة"}
    seen[key]["last_fire"] = now_utc().isoformat(timespec="seconds")
    return {"ok": True, "fired": True, "value": shown, "data_ts": data_ts,
            "message": f"🔔 {tr.get('title') or 'تنبيه'}\n{shown}\nالشرط: {tr.get('op')} {tr.get('value')}\n\n🕒 {day_label(now_utc())}"}


# ---------------------------------------------------------------- bookkeeping
def append_event(events, aid, kind, value, message, ok):
    events.insert(0, {"ts": now_utc().isoformat(timespec="seconds"), "id": aid,
                      "kind": kind, "value": value, "message": message[:300], "ok": ok})
    del events[120:]


def append_log(aid, name, kind, value, message):
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    path = LOGS_DIR / f"{cairo().strftime('%Y-%m')}.csv"
    new = not path.exists()
    with path.open("a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["وقت_UTC", "المعرف", "الاسم", "النوع", "القيمة", "الرسالة"])
        w.writerow([now_utc().isoformat(timespec="seconds"), aid, name, kind, str(value)[:80], message[:200]])


def run_action(act, trig, msg, value):
    kind = act.get("type", "telegram")
    if kind == "webhook" and act.get("url"):
        ok, _, err = http_post_json(act["url"], {"id": act.get("id", ""), "value": value,
                                                 "message": msg, "ts": now_utc().isoformat()})
        return ok, ("اتبعث" if ok else f"ويب هوك: {err}")
    if kind == "log":
        return True, "اتسجل"
    sent, err = send_telegram(msg)
    return sent, ("اتبعت" if sent else err)


def process(cfg, status, seen, events):
    automations = cfg.get("automations") or []
    prev = status.get("automations") or {}
    out = {}
    for a in automations:
        aid = a.get("id") or hashlib.sha1(json.dumps(a, sort_keys=True).encode()).hexdigest()[:10]
        name = a.get("name") or aid
        tr = a.get("trigger") or {}
        act = a.get("action") or {}
        old = prev.get(aid) or {}
        st = {"id": aid, "name": name, "on": bool(a.get("on")), "kind": tr.get("type", ""),
              "last_check": old.get("last_check"), "last_ok": old.get("last_ok"),
              "last_fire": old.get("last_fire"), "state": old.get("state", "idle"),
              "message": old.get("message", ""), "value": old.get("value", ""),
              "delivery": old.get("delivery", ""),
              "next_run": old.get("next_run"), "next_run_label": old.get("next_run_label"),
              "error": ""}
        if not a.get("on"):
            st["state"] = "off"
            st["message"] = "متوقفة"
            st["next_run"] = None
            st["next_run_label"] = None
            out[aid] = st
            continue
        try:
            now = cairo()
            lc = parse_iso(st["last_check"])
            lf = parse_iso(st["last_fire"])
            kind = tr.get("type")
            due = True
            if kind == "schedule":
                due = schedule_due(tr, lf, now)
                nxt = next_schedule_run(tr, now)
            else:
                day_ok = (not tr.get("days")) or DAY_KEYS[now.weekday()] in tr["days"]
                due = every_due(tr, lc, now) and in_hours(tr, now) and day_ok
                nxt = next_interval_run(tr, lc, now)
            st["next_run"] = nxt.isoformat(timespec="seconds") if nxt else None
            st["next_run_label"] = day_label(nxt) if nxt else None
            st["last_check"] = now_utc().isoformat(timespec="seconds")
            if not due:
                if st["state"] in ("idle", "") or not st["message"]:
                    st["state"] = "idle"
                    st["message"] = "مستنية ميعادها"
                out[aid] = st
                continue

            res = {"ok": True, "fired": False, "value": "", "message": "", "error": "", "data_ts": ""}
            if kind == "schedule":
                if act.get("type") == "digest":
                    msg, good, short = build_digest(act, tr)
                    res.update({"ok": good, "fired": True, "message": msg, "value": short})
                else:
                    msg = act.get("template") or f"⏰ {name}\n{day_label(now_utc())}"
                    res.update({"fired": True, "message": msg, "value": "تذكير"})
            elif kind == "threshold":
                res = run_threshold(tr, seen, aid)
            elif kind == "page_changed":
                res = run_page_changed(tr, seen, aid)
            elif kind in ("new_item", "keyword"):
                res = run_new_item(tr, seen, aid)
            else:
                res.update({"ok": False, "error": f"نوع مشغّل مش معروف: {kind}"})

            if res.get("error"):
                st["state"] = "error"
                st["error"] = res["error"]
                st["message"] = res["error"]
                ekey = f"err:{aid}"
                last_alert = parse_iso((seen.get(ekey) or {}).get("at"))
                if not last_alert or (now_utc() - last_alert) > timedelta(hours=6):
                    seen[ekey] = {"at": now_utc().isoformat(timespec="seconds")}
                    send_telegram(f"⚠️ {name}\n{res['error']}\n{day_label(now_utc())}")
                append_event(events, aid, "error", res.get("value", ""), res["error"], False)
                append_log(aid, name, "error", res.get("value", ""), res["error"])
                if res.get("data_ts"):
                    st["data_ts"] = res["data_ts"]
                out[aid] = st
                continue

            st["state"] = "ok"
            st["last_ok"] = now_utc().isoformat(timespec="seconds")
            st["error"] = ""
            st["data_ts"] = res.get("data_ts") or st["last_check"]
            if res.get("value"):
                st["value"] = str(res["value"])[:80]
            if res.get("fired"):
                st["last_fire"] = now_utc().isoformat(timespec="seconds")
                sent, note = run_action(act, tr, res.get("message") or "", res.get("value", ""))
                st["message"] = (res.get("message", "") or note)[:600]
                st["delivery"] = note or ("اتبعثت" if sent else "")
                if not sent:
                    st["state"] = "warn"
                append_event(events, aid, "fire", res.get("value", ""), st["message"], True)
                append_log(aid, name, "fire", res.get("value", ""), res.get("message", ""))
            elif res.get("note"):
                st["message"] = res["note"]
            elif not st["message"] or st["state"] == "idle":
                st["message"] = "شغالة، مفيش جديد"
        except Exception as e:  # noqa: BLE001
            st["state"] = "error"
            st["error"] = f"{type(e).__name__}: {e}"
            st["message"] = st["error"]
            append_event(events, aid, "error", "", st["error"], False)
        out[aid] = st
    return out


def heartbeat(status, events):
    """لو أتمتة شغالة بقالها فترة مفيش لها نجاح، قول."""
    alerts = 0
    for aid, st in (status.get("automations") or {}).items():
        if not st.get("on") or st.get("state") in ("off",):
            continue
        max_gap = float(st.get("max_gap_hours") or 30)
        last = parse_iso(st.get("last_ok"))
        if not last:
            continue
        gap = (now_utc() - last).total_seconds() / 3600
        if gap <= max_gap:
            continue
        key = f"hb:{aid}"
        prev = parse_iso(st.get("hb_alerted_at"))
        if prev and (now_utc() - prev) < timedelta(hours=12):
            continue
        msg = (f"⚠️ نبض: {st.get('name')} مبقتش بتشتغل\n"
               f"آخر نجاح: {day_label(last)}\n"
               f"سبب آخر محاولة: {st.get('message') or 'مش معروف'}")
        sent, note = send_telegram(msg)
        st["hb_alerted_at"] = now_utc().isoformat(timespec="seconds")
        st["state"] = "warn" if st.get("state") == "ok" else st.get("state")
        st["message"] = f"مبقتش بتشتغل من {int(gap)} ساعة. آخر رسالة: {st.get('message') or ''}"[:160]
        append_event(events, aid, "heartbeat", "", st["message"], sent)
        alerts += 1
    return alerts


def main():
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    LOGS_DIR.mkdir(parents=True, exist_ok=True)

    cfg = load_json(CONFIG, None)
    status = load_json(STATUS, {})
    seen = load_json(SEEN, {})
    events = load_json(EVENTS, [])
    started = now_utc()

    if not isinstance(cfg, dict):
        write_json(STATUS, {"engine": {"last_run": started.isoformat(timespec="seconds"),
                                       "ok": False, "error": "config.json مش موجود أو مش صالح"},
                            "automations": {}})
        print("config.json مش موجود أو مش صالح")
        return 0

    status["engine"] = {
        "last_run": started.isoformat(timespec="seconds"),
        "last_run_label": day_label(started),
        "ok": True,
        "telegram": telegram_ready(),
        "version": cfg.get("version", 1),
        "duration_ms": 0,
    }

    automations = process(cfg, status, seen, events)

    # بيانات النبض بتيجي من config (max_gap_hours)
    gaps = {a.get("id"): a.get("max_gap_hours") for a in (cfg.get("automations") or [])}
    for aid, st in automations.items():
        if gaps.get(aid):
            st["max_gap_hours"] = gaps[aid]

    status["automations"] = automations
    status["engine"]["duration_ms"] = int((now_utc() - started).total_seconds() * 1000)
    status["engine"]["ok"] = not any(s.get("state") == "error" for s in automations.values())
    hb = heartbeat(status, events)

    write_json(STATUS, status)
    write_json(EVENTS, events)
    write_json(SEEN, seen)

    on = sum(1 for s in automations.values() if s.get("on"))
    bad = sum(1 for s in automations.values() if s.get("state") == "error")
    print(f"engine ok · {on} شغالة، {bad} فيها مشكلة، نبض: {hb}، تيليجرام: {telegram_ready()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
