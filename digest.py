"""Twice-daily listing digest. Settings come from the DIGEST_CFG secret (JSON)."""
import hashlib
import json
import os
import re
import smtplib
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from email.mime.text import MIMEText
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Paris")
HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, "d.json")
LEAD = timedelta(minutes=20)
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0 Safari/537.36", "Accept": "application/json"}
EXCLUDE = ("coloc", "résidence étudiant", "residence etudiant", "réservé aux étudiants",
           "réservée aux étudiants", "logement social", "logements sociaux", "conventionné", "hlm",
           "sous conditions de ressources", "demande de logement social", "numéro unique",
           "commission d'attribution")


def cfg():
    c = json.loads(os.environ.get("DIGEST_CFG") or "{}")
    c.setdefault("hours", [8, 20])
    c.setdefault("dpe_ok", "ABC")
    c.setdefault("title", "Digest")
    return c


def get_json(url):
    for i in range(3):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=40) as r:
                return json.load(r)
        except Exception:
            if i == 2:
                raise
            time.sleep(10)


def fetch(c):
    f = {"size": 500, "from": 0, "filterType": "rent", "propertyType": ["flat", "house"],
         "maxPrice": c["max_price"], "minRooms": min(c["rooms"]), "maxRooms": max(c["rooms"]),
         "page": 1, "sortBy": "publicationDate", "sortOrder": "desc", "onTheMarket": [True],
         "zoneIdsByTypes": {"zoneIds": [str(c["zone"])]}}
    url = "https://www.bienici.com/realEstateAds.json?" + urllib.parse.urlencode(
        {"filters": json.dumps(f, separators=(",", ":"))})
    return get_json(url).get("realEstateAds", [])


def area(a, c):
    d = a.get("district") or {}
    hit = c["areas"].get(str(d.get("id")))
    if hit:
        return hit
    if d.get("id") is None or d.get("id") in c.get("no_district", []):
        txt = ((a.get("title") or "") + " " + (a.get("description") or "")).lower()
        if any(s in txt for s in c.get("streets", [])):
            return [c.get("streets_name", "?"), 0]
    return None


def keep(a, c):
    try:
        price = float(a.get("price") or 0)
        rooms = int(a.get("roomsQuantity") or 0)
    except (TypeError, ValueError):
        return None
    if not price or price > c["max_price"] or rooms not in c["rooms"]:
        return None
    ar = area(a, c)
    if not ar:
        return None
    dpe = (a.get("energyClassification") or "").upper()
    if dpe in set("DEFG"):
        return None
    txt = " ".join(str(a.get(k) or "") for k in ("title", "description", "accountDisplayName")).lower()
    if any(m in txt for m in EXCLUDE + tuple(c.get("exclude", []))):
        return None
    pub = (a.get("publicationDate") or "")[:10]
    return {"id": a["id"], "price": price, "rooms": rooms, "surface": a.get("surfaceArea"),
            "dpe": dpe if dpe in c["dpe_ok"] else "à demander", "area": ar[0], "rank": ar[1],
            "furnished": a.get("isFurnished"), "heating": a.get("heating") or "",
            "pub": "" if pub.startswith("1970") else pub, "mezz": rooms == 3 and "mezzanine" in txt,
            "agency": (a.get("accountDisplayName") or "").strip(), "tel": "",
            "link": "https://www.bienici.com/annonce/" + urllib.parse.quote(a["id"])}


def add_contact(x):
    try:
        d = get_json("https://www.bienici.com/realEstateAd.json?id=" + urllib.parse.quote(x["id"]))
        d = d.get("contactRelativeData") or {}
        x["agency"] = (d.get("agencyNameToDisplay") or d.get("contactNameToDisplay") or x["agency"]).strip()
        tel = re.sub(r"\D", "", d.get("phoneToDisplay") or "")
        x["tel"] = " ".join(tel[i:i + 2] for i in range(0, 10, 2)) if len(tel) == 10 else tel
    except Exception:
        pass
    x["agency"] = x["agency"] or "particulier ou agence non indiquée"


def line(x, new, link=True):
    m2 = f"{x['surface']:g} m²" if isinstance(x["surface"], (int, float)) else "? m²"
    extra = []
    if "collectif" in x["heating"].lower():
        extra.append("chauffage collectif")
    if x["furnished"]:
        extra.append("meublé")
    if x["mezz"]:
        extra.append("2e chambre en mezzanine ?")
    if x["pub"]:
        extra.append("en ligne le " + datetime.strptime(x["pub"], "%Y-%m-%d").strftime("%d/%m"))
    who = x["agency"] + (f" ({x['tel']})" if x["tel"] else "")
    s = (f"{'🆕 ' if new else ''}T{x['rooms']} · {x['price']:.0f} € CC · {m2} · DPE {x['dpe']} · "
         f"{x['area']} · {who}")
    if extra:
        s += " · " + ", ".join(extra)
    return s + (f"\n   {x['link']}" if link else "")


def slot(now, hours):
    day = now.replace(minute=0, second=0, microsecond=0)
    for h, name in reversed(list(zip(hours, ("matin", "soir")))):
        t = day.replace(hour=h)
        if now >= t - LEAD:
            return f"{t:%Y-%m-%d}-{name}", t
    y = day - timedelta(days=1)
    return f"{y:%Y-%m-%d}-soir", y.replace(hour=hours[-1])


def h(s):
    return hashlib.sha256(s.encode()).hexdigest()[:16]


def send_mail(subject, body):
    user, pw = os.environ.get("SMTP_USER"), os.environ.get("SMTP_PASS")
    if not (user and pw):
        return False
    m = MIMEText(body, "plain", "utf-8")
    m["Subject"], m["From"], m["To"] = subject, user, os.environ.get("MAIL_TO") or user
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=40) as s:
        s.login(user, pw)
        s.send_message(m)
    return True


def send_push(title, body, prio, click, at=None):
    topic = os.environ.get("NTFY_TOPIC_B")
    if not topic:
        return False
    d = {"topic": topic, "title": title, "message": body[:3900], "priority": prio, "tags": ["house"]}
    if click:
        d["click"] = click
    if at and at.timestamp() - time.time() > 15:
        d["delay"] = str(int(at.timestamp()))
    urllib.request.urlopen(urllib.request.Request(
        "https://ntfy.sh", data=json.dumps(d).encode(),
        headers={"Content-Type": "application/json"}), timeout=30).read()
    return True


def main():
    c = cfg()
    if "zone" not in c:
        print("skip: no config")
        return
    now = datetime.now(TZ)
    st = {"slot": "", "seen": {}}
    if os.path.exists(STATE):
        with open(STATE, encoding="utf-8") as f:
            st.update(json.load(f))
    force = os.environ.get("FORCE_DIGEST") == "1"
    key, at = slot(now, c["hours"])
    if not force and st["slot"] == key:
        print("skip: done")
        return

    raw = fetch(c)
    items = [x for x in (keep(a, c) for a in raw) if x]
    for x in items:
        add_contact(x)
        time.sleep(2)
    items.sort(key=lambda x: (c["rooms"].index(x["rooms"]), x["rank"],
                              -int((x["pub"] or "1970-01-01").replace("-", ""))))
    first = not st["seen"]
    new = set() if first else {x["id"] for x in items if h(x["id"]) not in st["seen"]}
    print(f"ok: {len(raw)} read, {len(items)} kept, {len(new)} new")

    t = c["title"]
    if items:
        subject = (f"{t} : {len(new)} nouvelle(s), {len(items)} en tout" if new
                   else f"{t} : {len(items)} annonce(s), rien de nouveau")
    else:
        subject = f"{t} : aucune annonce ne correspond"
    moment = "matin" if key.endswith("matin") else "soir"
    body = f"Veille du {now:%d/%m} ({moment}) : {c.get('summary', '')}\n{len(raw)} annonces lues sur Bien'ici.\n"
    if first and items:
        body += "Première liste : tout ce qui est en ligne en ce moment.\n"
    body += "\n"
    for r in c["rooms"]:
        lot = [x for x in items if x["rooms"] == r]
        body += f"— T{r} —\n" + ("\n".join(line(x, x["id"] in new) for x in lot) if lot else "aucune annonce") + "\n\n"
    if c.get("not_read"):
        body += f"Non lus automatiquement (anti-robot) : {c['not_read']}. Garde leurs alertes sur ton téléphone.\n"

    push = "\n".join(line(x, x["id"] in new, link=x["id"] in new) for x in items) or "Rien qui corresponde pour l'instant."
    push += "\nDétail et liens dans le mail."
    click = next((x["link"] for x in items if x["id"] in new), None)

    sent = 0
    for name, fn in (("mail", lambda: send_mail(subject, body)),
                     ("push", lambda: send_push(subject, push, 4 if new else 3, click, None if force else at))):
        try:
            sent += bool(fn())
        except Exception as e:
            print(f"error {name}: {type(e).__name__}")
    print(f"sent: {sent}")
    if not sent:
        sys.exit(1)

    today = now.strftime("%Y-%m-%d")
    for x in items:
        st["seen"].setdefault(h(x["id"]), today)
    cut = (now - timedelta(days=120)).strftime("%Y-%m-%d")
    st["seen"] = {k: v for k, v in st["seen"].items() if v >= cut}
    st["slot"] = key
    with open(STATE, "w", encoding="utf-8") as f:
        json.dump(st, f, indent=0, sort_keys=True)


if __name__ == "__main__":
    main()
