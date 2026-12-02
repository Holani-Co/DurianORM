"""Coupon codes for the Facebook campaign-form WhatsApp (crm_automation).

A new "FB Campaign Form" deal gets the coupon template with its own code from
one running series — FACEBOOK100, FACEBOOK101, … — handed out here, once per
deal (a retried or repeated send reuses the deal's code). The register keeps
who got which code, when it was sent, until when it is valid and whether
WhatsApp delivered it.

Redemption: the store types the code the customer shows into the deal's
"Coupon Code" field in Zoho. `sync()` (hourly) searches Zoho for deals whose
Coupon Code starts with the prefix and marks those codes used — on which deal,
by which owner, and whether that was the deal the code was sent for, before
the code expired. Nothing is written into Coupon Code by ORM: a note on the
deal records the code that was sent.
"""
from __future__ import annotations

import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import chatwoot
import config
import zoho_crm

_lock = threading.Lock()


def _db_path() -> str:
    import crm_automation        # same sqlite file as the run log
    return crm_automation._DB_PATH


@contextmanager
def _conn():
    c = sqlite3.connect(_db_path())
    c.row_factory = sqlite3.Row
    try:
        with c:
            yield c
    finally:
        c.close()


def init() -> None:
    with _lock, _conn() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS coupons (
            seq INTEGER PRIMARY KEY, code TEXT NOT NULL UNIQUE,
            deal_id TEXT NOT NULL UNIQUE, deal_no TEXT NOT NULL DEFAULT '',
            customer TEXT NOT NULL DEFAULT '', phone TEXT NOT NULL DEFAULT '',
            owner TEXT NOT NULL DEFAULT '', source TEXT NOT NULL DEFAULT '',
            rule_id TEXT NOT NULL DEFAULT '', inbox_id INTEGER,
            assigned_at TEXT NOT NULL, valid_till TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'assigned', detail TEXT NOT NULL DEFAULT '',
            conv_id INTEGER, message_id INTEGER, whatsapp_status TEXT NOT NULL DEFAULT '',
            redeemed_deal_id TEXT NOT NULL DEFAULT '', redeemed_deal_no TEXT NOT NULL DEFAULT '',
            redeemed_by TEXT NOT NULL DEFAULT '', redeemed_seen_at TEXT NOT NULL DEFAULT '',
            redeemed_note TEXT NOT NULL DEFAULT '')""")


def settings(doc: dict) -> dict:
    """The series settings from the rules document (with defaults)."""
    s = (doc or {}).get("coupons") or {}
    prefix = re.sub(r"[^A-Z0-9]", "", str(s.get("prefix") or "FACEBOOK").upper()) or "FACEBOOK"
    try:
        start = max(0, int(s.get("start", 100)))
        days = max(1, int(s.get("valid_days", 30)))
    except (TypeError, ValueError):
        start, days = 100, 30
    return {"prefix": prefix, "start": start, "valid_days": days}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def assign(doc: dict, deal: dict, *, rule_id: str, inbox_id: int, phone: str,
           customer: str, deal_no: str) -> dict:
    """The deal's coupon — the existing one, or the next code in the series."""
    s = settings(doc)
    deal_id = str(deal.get("id") or "")
    with _lock, _conn() as c:
        row = c.execute("SELECT * FROM coupons WHERE deal_id = ?", (deal_id,)).fetchone()
        if row:
            return dict(row)
        # the next number: after the highest code of this prefix, never below start
        top = c.execute("SELECT MAX(seq) AS m FROM coupons WHERE code LIKE ?",
                        (s["prefix"] + "%",)).fetchone()["m"]
        seq = max(s["start"], (top or 0) + 1)
        while c.execute("SELECT 1 FROM coupons WHERE seq = ? OR code = ?",
                        (seq, f"{s['prefix']}{seq}")).fetchone():
            seq += 1
        now = _now()
        owner = deal.get("Owner") or {}
        rec = {"seq": seq, "code": f"{s['prefix']}{seq}", "deal_id": deal_id, "deal_no": deal_no,
               "customer": customer, "phone": phone,
               "owner": owner.get("name", "") if isinstance(owner, dict) else str(owner),
               "source": str(deal.get("Integration_Source") or deal.get("Lead_Source") or ""),
               "rule_id": rule_id, "inbox_id": inbox_id, "assigned_at": now.isoformat(),
               "valid_till": (now + timedelta(days=s["valid_days"])).isoformat()}
        c.execute(f"INSERT INTO coupons ({', '.join(rec)}) VALUES ({', '.join('?' * len(rec))})",
                  tuple(rec.values()))
        return dict(c.execute("SELECT * FROM coupons WHERE deal_id = ?", (deal_id,)).fetchone())


def mark(deal_id: str, **fields) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k} = ?" for k in fields)
    with _lock, _conn() as c:
        c.execute(f"UPDATE coupons SET {cols} WHERE deal_id = ?", (*fields.values(), str(deal_id)))


def listing(limit: int = 500) -> dict:
    with _lock, _conn() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM coupons ORDER BY seq DESC LIMIT ?", (int(limit),)).fetchall()]
        total = c.execute("SELECT COUNT(*) AS n, SUM(redeemed_deal_id != '') AS used "
                          "FROM coupons").fetchone()
    for r in rows:
        r["deal_url"] = zoho_crm.deal_url(r["deal_id"]) if r["deal_id"] else ""
        r["redeemed_deal_url"] = zoho_crm.deal_url(r["redeemed_deal_id"]) if r["redeemed_deal_id"] else ""
    return {"coupons": rows, "total": total["n"] or 0, "redeemed": total["used"] or 0}


async def note_on_deal(coupon: dict) -> None:
    """Best-effort: tell the deal (and the store) which code was sent."""
    till = datetime.fromisoformat(coupon["valid_till"]).astimezone(
        timezone(timedelta(hours=5, minutes=30))).strftime("%d %b %Y")
    try:
        await zoho_crm.create_note(
            "Deals", coupon["deal_id"], f"WhatsApp coupon {coupon['code']}",
            f"Coupon {coupon['code']} (extra 5% off) was sent to the customer on WhatsApp "
            f"by Durian ORM. Valid till {till}.\n\nWhen the customer uses it in the store, "
            f"type {coupon['code']} in this deal's Coupon Code field.")
    except Exception as e:  # noqa: BLE001
        print(f"[coupons] note on deal {coupon['deal_id']} failed: {e}")


# ── hourly sync: redemptions from Zoho, delivery from WhatsApp ───────────────

def _clean(code: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(code or "").upper())


async def _deals_with_codes(prefix: str) -> list[dict]:
    out = []
    for page in range(1, 11):
        r = await zoho_crm._crm_request("GET", "/Deals/search", params={
            "criteria": f"(Coupon_Code:starts_with:{prefix})", "page": page, "per_page": 200})
        rows = r.get("data") or []
        out += rows
        if not (r.get("info") or {}).get("more_records"):
            break
    return out


async def sync_redemptions(doc: dict) -> int:
    """Mark codes the stores typed into Zoho deals as used. Returns how many changed."""
    prefix = settings(doc)["prefix"]
    with _lock, _conn() as c:
        known = {r["code"]: dict(r) for r in c.execute("SELECT * FROM coupons").fetchall()}
    if not known:
        return 0
    changed = 0
    now = _now()
    for d in await _deals_with_codes(prefix):
        code = _clean(d.get("Coupon_Code"))
        cp = known.get(code)
        if not cp or cp["redeemed_deal_id"]:
            continue
        notes = []
        if str(d.get("id")) != cp["deal_id"]:
            notes.append(f"entered on another deal (sent for {cp['deal_no'] or cp['deal_id']})")
        if now > datetime.fromisoformat(cp["valid_till"]):
            notes.append("entered after the 30-day validity")
        owner = d.get("Owner") or {}
        mark(cp["deal_id"], redeemed_deal_id=str(d.get("id")),
             redeemed_deal_no=str(d.get(config.ZOHO_CRM_DEAL_NUMBER_FIELD or "Deal_No") or ""),
             redeemed_by=owner.get("name", "") if isinstance(owner, dict) else str(owner),
             redeemed_seen_at=now.isoformat(), redeemed_note="; ".join(notes))
        changed += 1
    return changed


async def sync_delivery(days: int = 3) -> int:
    """WhatsApp's delivery state (sent / delivered / read / failed + reason) for
    recent coupon messages, read from the ORM conversation."""
    since = (_now() - timedelta(days=days)).isoformat()
    with _lock, _conn() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM coupons WHERE message_id IS NOT NULL AND assigned_at >= ? "
            "AND whatsapp_status NOT IN ('read', 'failed')", (since,)).fetchall()]
    n = 0
    for cp in rows:
        for m in await chatwoot.get_conversation_messages_raw(cp["conv_id"], max_pages=3):
            if int(m.get("id") or 0) != int(cp["message_id"]):
                continue
            status = str(m.get("status") or "")
            err = (m.get("content_attributes") or {}).get("external_error") \
                if isinstance(m.get("content_attributes"), dict) else ""
            if status and status != cp["whatsapp_status"]:
                mark(cp["deal_id"], whatsapp_status=status, detail=str(err or cp["detail"])[:300])
                n += 1
    return n


async def sync(doc: dict) -> None:
    try:
        await sync_redemptions(doc)
    except Exception as e:  # noqa: BLE001
        print(f"[coupons] redemption sync failed: {e}")
    try:
        await sync_delivery()
    except Exception as e:  # noqa: BLE001
        print(f"[coupons] delivery sync failed: {e}")
