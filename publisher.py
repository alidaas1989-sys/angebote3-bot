#!/usr/bin/env python3
"""Post the next queued deal to @Angebote3 when a Berlin-time slot is due.

Runs once per call (GitHub Actions cron). State lives in state/posted.json,
which the workflow commits back so nothing is posted twice.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta
from functools import lru_cache
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from urllib3.exceptions import NewConnectionError

from card import NoProductImage, card_from_url

TZ = ZoneInfo("Europe/Berlin")
CHANNEL_URL = "https://t.me/Angebote3"
SHOP_URL = "https://angebote3.pages.dev"
# CHANNEL=de posts the same deals to the German-only channel @angebote4, with titles from titles_de.json
CHANNEL = os.environ.get("CHANNEL", "ar").strip() or "ar"
DE_CHANNEL_URL = "https://t.me/angebote4"
DE_TITLES = Path(__file__).parent / "titles_de.json"
ASIN_RE = re.compile(r"/(?:dp|gp/product|gp/aw/d)/([A-Z0-9]{10})(?:[/?]|$)", re.I)
DAY_START, LAST, STEP = 9 * 60, 23 * 60 + 45, 10  # one deal every 10 minutes all day (owner, from 28 Nov)
FAST_FROM, FAST_STEP = 19 * 60, 10  # from 19:00 one deal every 10 minutes, every day (owner, 18 Dec: was 8)


LATE_LIMIT = 3  # minutes after a slot during which it may still be posted
START_AT = {"2026-12-03": 14 * 60}  # per-day first slot (Berlin minutes); 3 Dec posting starts at 14:00
DAY_STEP = {"2026-12-30": 15, "2026-12-28": 15, "2026-12-25": 15, "2026-12-26": 15, "2026-11-19": 5, "2026-11-22": 7, "2026-11-25": 10, "2026-11-27": 4, "2026-11-28": 8, "2026-11-29": 5, "2026-11-30": 7, "2026-12-01": 10, "2026-12-02": 8, "2026-12-05": 10, "2026-12-06": 10}  # per-day override: one deal every N minutes all day
STOP_AT = {"2026-12-19": 23 * 60 + 20, "2026-12-23": 23 * 60 + 15}  # owner (19 Dec): stop posting today after 23:20 Berlin
DAY_SPLIT = {"2026-12-28": 19 * 60, "2026-12-25": 19 * 60, "2026-12-26": 19 * 60, "2026-11-22": 19 * 60, "2026-11-25": 20 * 60, "2026-11-28": 19 * 60, "2026-11-30": 19 * 60, "2026-12-01": 19 * 60, "2026-12-05": 20 * 60, "2026-12-06": 19 * 60 }  # from this minute on that day, use the split step
SPLIT_STEP = {"2026-12-28": 10, "2026-12-25": 10, "2026-12-26": 10, "2026-11-22": 5, "2026-11-25": 7, "2026-11-28": 5, "2026-11-30": 5, "2026-12-01": 8, "2026-12-05": 7, "2026-12-06": 8 }  # step after the split (default FAST_STEP)


def slots_for(day) -> list[datetime]:
    if day.isoformat() in DAY_SPLIT:
        split = DAY_SPLIT[day.isoformat()]
        minutes = list(range(DAY_START, split, DAY_STEP[day.isoformat()])) + list(range(split, LAST + 1, SPLIT_STEP.get(day.isoformat(), FAST_STEP)))
    elif day.isoformat() in DAY_STEP:
        minutes = list(range(DAY_START, LAST + 1, DAY_STEP[day.isoformat()]))
    else:
        start = START_AT.get(day.isoformat(), DAY_START)
        minutes = list(range(start, FAST_FROM, STEP)) + list(range(FAST_FROM, LAST + 1, FAST_STEP))
    minutes = [m for m in minutes if m <= STOP_AT.get(day.isoformat(), LAST)]
    return [datetime(day.year, day.month, day.day, m // 60, m % 60, tzinfo=TZ) for m in minutes]


def due_slot(now: datetime) -> datetime | None:
    """Latest slot not later than now, as long as its window is still open."""
    local = now.astimezone(TZ)
    past = [s for s in slots_for(local.date()) if s <= local]
    if not past:
        return None
    slot = past[-1]
    window = timedelta(minutes=FAST_STEP if slot.hour * 60 + slot.minute >= FAST_FROM else STEP)
    if local.date().isoformat() in DAY_STEP:
        window = timedelta(minutes=DAY_STEP[local.date().isoformat()])
        if local.date().isoformat() in DAY_SPLIT and slot.hour * 60 + slot.minute >= DAY_SPLIT[local.date().isoformat()]:
            window = timedelta(minutes=SPLIT_STEP.get(local.date().isoformat(), FAST_STEP))
    if local.date().isoformat() == "2026-11-29":
        window = timedelta(minutes=60)  # owner: post the due slot right away today, even if the run starts late
    if local.hour * 60 + local.minute > LAST and slot.hour * 60 + slot.minute == LAST:
        window = timedelta(minutes=1)  # nothing after 23:30
    return slot if local < slot + window else None


def fast_slot(now: datetime) -> datetime | None:
    """Grid for deals marked "fast": every 10 minutes until 20:00, then every 8 minutes until 23:30."""
    local = now.astimezone(TZ)
    minutes = local.hour * 60 + local.minute
    if not DAY_START <= minutes <= LAST:
        return None
    if minutes < 20 * 60:  # fast deals: every 10 minutes until 20:00
        floored = minutes - minutes % 10
    else:  # then every 8 minutes, counted from 20:00, up to 23:30
        floored = 20 * 60 + (minutes - 20 * 60) // 8 * 8
        if floored > 23 * 60 + 30:
            return None
    return datetime(local.year, local.month, local.day, floored // 60, floored % 60, tzinfo=TZ)


def in_posting_hours(now: datetime) -> bool:
    local = now.astimezone(TZ)
    return DAY_START <= local.hour * 60 + local.minute <= LAST


def fmt_price(value: object) -> str:
    try:
        amount = Decimal(str(value).replace("€", "").replace(",", ".").strip())
    except InvalidOperation as error:
        raise ValueError(f"سعر غير صالح: {value}") from error
    if not amount.is_finite() or amount <= 0:
        raise ValueError(f"سعر غير صالح: {value}")
    return f"{amount:.2f}"


def deal_key(deal: dict) -> str:
    match = ASIN_RE.search(deal["link"])
    return (deal.get("asin") or (match.group(1) if match else deal["link"])).upper()


def image_for(deal: dict) -> str | None:
    # Only a real image_url: the generic Amazon fallback returned blank/missing pictures.
    return deal.get("image_url") or None


@lru_cache(maxsize=None)
def de_titles() -> dict:
    return json.loads(DE_TITLES.read_text(encoding="utf-8")) if DE_TITLES.is_file() else {}


def caption_de(deal: dict) -> str:
    link = str(deal.get("link", "")).strip()
    title = str(de_titles().get(deal_key(deal).split("-")[0], "")).strip()  # keys may carry a repost suffix
    if not title or "\n" in title or not link.startswith("https://"):
        raise ValueError("لا يوجد عنوان ألماني لهذا العرض")
    now = fmt_price(deal["price_now"]) if deal.get("price_now") else None
    before = fmt_price(deal["price_before"]) if deal.get("price_before") else None
    if before and now and Decimal(now) >= Decimal(before):
        raise ValueError("السعر الحالي ليس أقل من السعر السابق")

    def eur(value: str) -> str:
        return value.replace(".", ",") + "€"

    if now is None:
        price_line = None
    else:
        price_line = f"▪ Jetzt {eur(now)} statt {eur(before)}" if before else f"▪ Jetzt {eur(now)}"
    text = (
        "🔺Tägliche Angebote\n\n"
        f"▪ {title}\n\n"
        + (f"{price_line}\n\n" if price_line else "")
        + f"{link}\n\n"
        "▪ Zu unserem Shop ❤️❤️\n\n"
        f"{SHOP_URL}"
    )
    if len(text) > 1024:
        raise ValueError("النص أطول من 1024 حرفاً")
    return text


def caption(deal: dict) -> str:
    if CHANNEL == "de":
        return caption_de(deal)
    title = str(deal.get("title", "")).strip()
    link = str(deal.get("link", "")).strip()
    if not title or "\n" in title or not link.startswith("https://"):
        raise ValueError("العنوان أو الرابط ناقص")
    now = fmt_price(deal["price_now"]) if deal.get("price_now") else None
    before = fmt_price(deal["price_before"]) if deal.get("price_before") else None
    if before and now and Decimal(now) >= Decimal(before):
        raise ValueError("السعر الحالي ليس أقل من السعر السابق")
    # deals flagged without a price (discount under 25%, sent as title + link only) carry no price line
    if now is None:
        price_line = None
    else:
        price_line = f"▪ بسعر {now}€ بدل {before}€" if before else f"▪ بسعر {now}€"
    header = "#black_Friday_Angebote ❤️❤️" if deal.get("bf") else "🔺عروض يومية || Tägliche Angebote"
    text = (
        f"{header}\n\n"
        f"▪ {title}\n\n"
        + (f"{price_line}\n\n" if price_line else "")
        + f"{link}\n\n"
        "▪ رابط متجرنا ❤️❤️\n\n"
        f"{SHOP_URL}"
    )
    if len(text) > 1024:
        raise ValueError("النص أطول من 1024 حرفاً")
    return text


def read_deals(path: Path) -> list[dict]:
    deals = []
    if not path.is_file():
        return deals
    for n, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        if line.strip() and not line.lstrip().startswith("#"):
            try:
                deals.append(json.loads(line))
            except json.JSONDecodeError as error:
                print(f"تجاهل السطر {n}: {error}")
    return deals


def load_state(path: Path) -> dict:
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    return {"slots": {}, "posted": {}}


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")


def next_deal(deals: list[dict], state: dict) -> tuple[str, dict, str] | None:
    for deal in deals:
        try:
            key = deal_key(deal)
            if key in state["posted"]:
                continue  # already posted: skip before building the caption, so logs stay quiet
            text = caption(deal)
        except (KeyError, ValueError) as error:
            print(f"عرض مرفوض: {error}")
            continue
        if deal.get("hold"):  # held until its price is verified; stays in the queue
            continue
        if deal.get("not_before") and datetime.now(TZ) < datetime.fromisoformat(deal["not_before"]):
            continue  # scheduled start: this deal waits until its not_before time (Berlin)
        if not image_for(deal):
            print(f"عرض بلا صورة، تم تجاوزه: {key}")
            continue
        return key, deal, text
    return None


def never_connected(error: requests.ConnectionError) -> bool:
    if isinstance(error, requests.ConnectTimeout):
        return True
    reason = getattr(error.args[0], "reason", None) if error.args else None
    return isinstance(reason, NewConnectionError)


def send_photo(token: str, chat: str, photo: str | bytes, text: str) -> int:
    """photo is either a URL or the JPEG bytes of the designed card."""
    data = {"chat_id": chat, "caption": text}
    url = f"https://api.telegram.org/bot{token}/sendPhoto"
    for attempt in range(3):
        try:
            if isinstance(photo, bytes):
                response = requests.post(url, data=data, files={"photo": ("deal.jpg", photo, "image/jpeg")},
                                         timeout=(10, 60))
            else:
                response = requests.post(url, data={**data, "photo": photo}, timeout=(10, 60))
            break
        except requests.ConnectionError as error:
            # Retry only when the connection was never opened, so a retry cannot post twice.
            if attempt == 2 or not never_connected(error):
                raise
            time.sleep(5)
    try:
        payload = response.json()
    except ValueError:
        # Telegram's gateway answered with an error page: nothing was posted.
        raise PermissionError(f"HTTP {response.status_code}") from None
    if not payload.get("ok"):
        raise PermissionError(payload.get("description", f"HTTP {response.status_code}"))
    return int(payload["result"]["message_id"])


def send_text(token: str, chat: str, text: str) -> int:
    """Text-only post, used when no usable product picture exists."""
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    response = requests.post(url, data={"chat_id": chat, "text": text}, timeout=(10, 60))
    try:
        payload = response.json()
    except ValueError:
        raise PermissionError(f"HTTP {response.status_code}") from None
    if not payload.get("ok"):
        raise PermissionError(payload.get("description", f"HTTP {response.status_code}"))
    return int(payload["result"]["message_id"])


def process_deletes(state_path: Path, token: str, chat: str) -> None:
    """Delete channel posts listed in state["delete"] and put their deals back in the queue.

    Each entry is {"message_id": int, "key": deal key}. A deleted deal loses its "posted" entry,
    so it is posted again later in the normal schedule.
    """
    state = load_state(state_path)
    todo = state.get("delete") or []
    if not todo or not token:
        return
    left = []
    for item in todo:
        try:
            response = requests.post(f"https://api.telegram.org/bot{token}/deleteMessage",
                                     data={"chat_id": chat, "message_id": item["message_id"]}, timeout=(10, 30))
            payload = response.json()
        except (requests.RequestException, ValueError) as error:
            print(f"تعذر حذف المنشور {item.get('message_id')}: {error}")
            left.append(item)
            continue
        if payload.get("ok") or "not found" in str(payload.get("description", "")).lower():
            state["posted"].pop(item["key"], None)
            print(f"تم حذف المنشور {item['message_id']} وإعادة العرض {item['key']} إلى القائمة")
        else:
            print(f"رفض تيليغرام حذف المنشور {item['message_id']}: {payload.get('description')}")
    if left:
        state["delete"] = left
    else:
        state.pop("delete", None)
    save_state(state_path, state)


def process_edits(state_path: Path, token: str, chat: str) -> None:
    """Edit the text of already-posted messages in place (no delete, no repost).

    Each entry is {"message_id": int, "key": deal key, "text": new full caption}.
    Tries editMessageCaption first (photo posts), then editMessageText (text posts).
    """
    state = load_state(state_path)
    todo = state.get("edit") or []
    if not todo or not token:
        return
    left = []
    for item in todo:
        ok = False
        last = ""
        for method, field in (("editMessageCaption", "caption"), ("editMessageText", "text")):
            try:
                response = requests.post(f"https://api.telegram.org/bot{token}/{method}",
                                         data={"chat_id": chat, "message_id": item["message_id"],
                                               field: item["text"], "disable_web_page_preview": "true"},
                                         timeout=(10, 30))
                payload = response.json()
            except (requests.RequestException, ValueError) as error:
                last = str(error)
                continue
            if payload.get("ok") or "not modified" in str(payload.get("description", "")).lower():
                ok = True
                break
            last = str(payload.get("description", ""))
        if ok:
            print(f"تم تعديل المنشور {item['message_id']} للعرض {item['key']}")
        else:
            print(f"تعذر تعديل المنشور {item.get('message_id')}: {last}")
            left.append(item)
    if left:
        state["edit"] = left
    else:
        state.pop("edit", None)
    save_state(state_path, state)


def post_one(deals_path: Path, state_path: Path, slot_label: str, token: str, chat: str) -> str:
    state = load_state(state_path)
    if slot_label in state["slots"]:
        return "slot_used"
    picked = next_deal(read_deals(deals_path), state)
    if not picked:
        print("لا يوجد عرض جديد في القائمة")
        return "queue_empty"
    key, deal, text = picked
    photo: str | bytes = image_for(deal)
    blur = bool(deal.get("blur"))
    try:
        photo = card_from_url(photo, fmt_price(deal.get("price_now") or 1),
                              fmt_price(deal["price_before"]) if deal.get("price_before") else None, blur,
                              theme=len(state["posted"]), no_price=bool(deal.get("card_no_price")))
    except NoProductImage as error:
        if blur:  # a blurred deal is never posted without its card
            state["posted"][key] = {"slot": slot_label, "status": "skipped_no_image"}
            save_state(state_path, state)
            print(f"لا توجد صورة حقيقية للعرض المموه {key}، تم تجاوزه: {error}")
            return "skipped"
        # no usable picture: post the text only
        print(f"لا توجد صورة صالحة للعرض {key}، سيُنشر بدون صورة: {error}")
        photo = None
    except Exception as error:
        if blur:  # never fall back to the unblurred product photo
            state["posted"][key] = {"slot": slot_label, "status": "skipped_blur"}
            save_state(state_path, state)
            print(f"تعذر تصميم الصورة المموهة، تم تجاوز العرض {key}: {error}")
            return "skipped"
        print(f"تعذر تصميم الصورة، ستُرسل صورة المنتج كما هي: {error}")
    # Reserve before sending: a timeout may still mean Telegram published it.
    state["slots"][slot_label] = key
    state["posted"][key] = {"slot": slot_label, "status": "pending"}
    save_state(state_path, state)
    try:
        message_id = send_photo(token, chat, photo, text) if photo is not None else send_text(token, chat, text)
    except PermissionError as error:
        # Telegram answered with a clear refusal: nothing was posted.
        del state["slots"][slot_label]
        del state["posted"][key]
        save_state(state_path, state)
        print(f"رفض تلغرام العرض {key}: {error}")
        return "failed"
    except Exception as error:
        state["posted"][key]["status"] = "uncertain"
        save_state(state_path, state)
        print(f"نتيجة غير مؤكدة للعرض {key}: {str(error).replace(token, '[T]')[:200]}")
        return "uncertain"
    state["posted"][key] = {"slot": slot_label, "status": "sent", "message_id": message_id}
    save_state(state_path, state)
    print(f"نُشر {key} في {slot_label}")
    return "sent"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["tick", "now", "test", "preview", "schedule"])
    parser.add_argument("--deals", default="deals.jsonl")
    parser.add_argument("--state", default="state/posted.json")
    args = parser.parse_args()
    now = datetime.now(TZ)
    if args.command in ("tick", "now") and Path("PAUSED").exists():
        print("النشر موقوف (ملف PAUSED)")
        return 0
    until = Path("PAUSE_UNTIL")
    if args.command in ("tick", "now") and until.exists():
        try:
            if now < datetime.fromisoformat(until.read_text().strip()).replace(tzinfo=TZ):
                print("النشر موقوف حتى الموعد المحدد (PAUSE_UNTIL)")
                return 0
        except ValueError:
            pass
    if args.command == "schedule":
        slots = slots_for(now.date())
        print(f"{len(slots)} موعداً: " + ", ".join(s.strftime("%H:%M") for s in slots))
        return 0
    if args.command == "preview":
        picked = next_deal(read_deals(Path(args.deals)), load_state(Path(args.state)))
        print(picked[2] if picked else "لا يوجد عرض جديد في القائمة")
        return 0
    if args.command == "tick":
        process_deletes(Path(args.state), os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
                        os.environ.get("TELEGRAM_CHAT_ID", "").strip() or "@Angebote3")
        process_edits(Path(args.state), os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
                        os.environ.get("TELEGRAM_CHAT_ID", "").strip() or "@Angebote3")
        picked_now = next_deal(read_deals(Path(args.deals)), load_state(Path(args.state)))
        fast = bool(picked_now and picked_now[1].get("fast"))  # "fast": one deal every 10 minutes
        slot = fast_slot(now) if fast else due_slot(now)
        if not slot:
            print("ليس موعد نشر الآن")
            return 0
        if not fast and now.astimezone(TZ) - slot > timedelta(minutes=LATE_LIMIT):
            # a slot that is already minutes old (queue just refilled, or the schedule changed mid-day)
            # is skipped, so deals never go out back to back
            print("ليس موعد نشر الآن")
            return 0
        label = slot.strftime("%Y-%m-%dT%H:%M")
    elif args.command == "test":
        label = now.strftime("%Y-%m-%dT%H:%M") + "-test"
    else:
        if not in_posting_hours(now):
            print("خارج ساعات النشر (09:00 إلى 23:30 بتوقيت برلين)")
            return 0
        label = now.strftime("%Y-%m-%dT%H:%M") + "-manual"
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        print("TELEGRAM_BOT_TOKEN غير موجود")
        return 1
    if not re.fullmatch(r"\d{6,12}:[A-Za-z0-9_-]{30,}", token):
        print("TELEGRAM_BOT_TOKEN بصيغة غير صحيحة")
        return 1
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip() or "@Angebote3"
    result = post_one(Path(args.deals), Path(args.state), label, token, chat)
    return 1 if result == "failed" else 0


if __name__ == "__main__":
    sys.exit(main())
