#!/usr/bin/env python3
import datetime as dt
import html
import json
import os
import re
import smtplib
import sys
import urllib.parse
import urllib.request
from collections import Counter
from email.message import EmailMessage
from pathlib import Path
from zoneinfo import ZoneInfo

URL = os.environ.get("TARGET_URL", "")
STATE_FILE = Path(__file__).with_name("state.json")
TZ = ZoneInfo("Europe/Paris")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
DAYS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]


class Changed(Exception):
    pass


def http(url, data=None, timeout=30):
    body = urllib.parse.urlencode(data).encode() if data else None
    req = urllib.request.Request(url, data=body, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def load_config(page):
    m = re.search(r'name="form_structure_\d+"[^>]*value="([^"]*)"', page)
    if not m:
        raise Changed("config not found")
    fields = json.loads(html.unescape(m.group(1)))[0]
    cal = next((f for f in fields if f.get("ftype") == "fapp"), None)
    formid = re.search(r'name="cp_appbooking_id" value="(\d+)"', page)
    if not cal or not formid:
        raise Changed("calendar not found")
    service = cal["services"][0]
    oh = cal["allOH"][int(service.get("ohindex", 0))]["openhours"] if cal.get("allOH") else cal["openhours"]
    invalid = set()
    for s in filter(None, (cal.get("invalidDates") or "").split(",")):
        mm, dd, yy = s.strip().split("/")
        invalid.add(dt.date(int(yy), int(mm), int(dd)))
    return {
        "formid": formid.group(1),
        "field": cal["name"],
        "capacity": int(service.get("capacity", 1)),
        "duration": int(service.get("duration", 15)),
        "openhours": oh,
        "working": cal["working_dates"],  # 0 = Sunday
        "invalid": invalid,
        "maxDate": cal.get("maxDate", "+15D"),
    }


def offset_date(today, expr):
    total = 0
    for n, unit in re.findall(r"([+-]?\d+)\s*([dDwWmMyY]?)", str(expr)):
        total += int(n) * {"D": 1, "W": 7, "M": 30, "Y": 365}[unit.upper() or "D"]
    return today + dt.timedelta(days=total)


def free_slots(cfg, booked, now):
    used = Counter()
    for b in booked:
        used[(b["d"], int(b["h1"]), int(b["m1"]))] += int(b.get("quantity", 1))
    last = offset_date(now.date(), cfg["maxDate"])
    step = cfg["duration"]
    out = []
    day = now.date()
    while day <= last:
        if cfg["working"][(day.weekday() + 1) % 7] and day not in cfg["invalid"]:
            for oh in cfg["openhours"]:
                if oh.get("type", "all") != "all" and oh.get("d") not in ("", day.isoformat()):
                    continue
                t = int(oh["h1"]) * 60 + int(oh["m1"])
                end = int(oh["h2"]) * 60 + int(oh["m2"])
                while t + step <= end:
                    h, m = divmod(t, 60)
                    left = cfg["capacity"] - used[(day.isoformat(), h, m)]
                    if left > 0 and dt.datetime.combine(day, dt.time(h, m), TZ) > now:
                        out.append({"date": day.isoformat(), "time": f"{h:02d}:{m:02d}", "left": left})
                    t += step
        day += dt.timedelta(days=1)
    return out


def fmt(s):
    d = dt.date.fromisoformat(s["date"])
    h, m = s["time"].split(":")
    places = "1 place" if s["left"] == 1 else f"{s['left']} places"
    return f"{DAYS[d.weekday()].capitalize()} {d:%d/%m/%Y} à {int(h)}h{m} ({places})"


def send_sms(text):
    user, key = os.environ.get("FREE_USER"), os.environ.get("FREE_PASS")
    if not (user and key):
        return False
    q = urllib.parse.urlencode({"user": user, "pass": key, "msg": text})
    urllib.request.urlopen(f"https://smsapi.free-mobile.fr/sendmsg?{q}", timeout=20)
    return True


def send_mail(subject, text):
    user, pwd = os.environ.get("SMTP_USER"), os.environ.get("SMTP_PASS")
    to = os.environ.get("MAIL_TO") or user
    if not (user and pwd):
        return False
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, user, to
    msg.set_content(text)
    host = os.environ.get("SMTP_HOST") or "smtp.gmail.com"
    with smtplib.SMTP_SSL(host, int(os.environ.get("SMTP_PORT") or 465), timeout=30) as s:
        s.login(user, pwd)
        s.send_message(msg)
    return True


def send_push(subject, text, click=URL):
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        return False
    req = urllib.request.Request(f"https://ntfy.sh/{topic}", data=text.encode(),
                                 headers={"Title": subject, "Priority": "urgent", "Click": click})
    urllib.request.urlopen(req, timeout=20)
    return True


def notify(slots):
    slots = sorted(slots, key=lambda s: (s["date"], s["time"]))
    lines = [fmt(s) for s in slots]
    subject = "Créneau dispo : " + lines[0].rsplit(" (", 1)[0]
    if len(lines) > 1:
        subject += f" (+{len(lines) - 1} autre{'s' if len(lines) > 2 else ''})"
    short = "Creneau dispo : " + ", ".join(lines[:6]) + (f" (+{len(lines) - 6})" if len(lines) > 6 else "") + f"\n{URL}"
    direct = f"{URL}#rdv={slots[0]['date']}T{slots[0]['time']}"
    long = "Créneau(x) libre(s) :\n\n- " + "\n- ".join(lines) + f"\n\nRéserver : {direct}\n"
    ok = 0
    for fn in (lambda: send_sms(short), lambda: send_mail(subject, long), lambda: send_push(subject, long, direct)):
        try:
            ok += bool(fn())
        except Exception as e:
            print(f"notify error: {type(e).__name__}", file=sys.stderr)
    print(f"notified: {ok} channel(s)")


def main():
    if not URL:
        sys.exit("TARGET_URL missing")
    now = dt.datetime.now(TZ)
    try:
        page = http(URL)
        cfg = load_config(page)
        booked = json.loads(http(URL, {"cp_app_action": "get_slots", "formid": cfg["formid"],
                                       "initialID": "0", "formfield": cfg["field"]}))
    except Changed:
        raise
    except Exception as e:
        print(f"fetch failed ({type(e).__name__}), retry next run")
        return

    slots = free_slots(cfg, booked, now)
    keys = sorted(f"{s['date']} {s['time']}" for s in slots)
    print(f"ok: {len(slots)} free")
    if os.environ.get("VERBOSE") == "1":
        for s in slots:
            print("  ", fmt(s))

    prev = set()
    if STATE_FILE.exists():
        prev = set(json.loads(STATE_FILE.read_text(encoding="utf-8")).get("k", []))
    new = [s for s in slots if f"{s['date']} {s['time']}" not in prev]

    if os.environ.get("FORCE_NOTIFY") == "1":
        # test : renvoie les vrais créneaux libres actuels, n'envoie rien s'il n'y en a pas
        if slots:
            notify(slots)
        else:
            print("test: no free slot, nothing sent")
    elif new:
        notify(new)

    STATE_FILE.write_text(json.dumps({"k": keys}) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
