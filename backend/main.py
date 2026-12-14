import asyncio
import json
import logging
import os
import secrets
from contextlib import asynccontextmanager

import razorpay
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from psycopg_pool import ConnectionPool
from pydantic import BaseModel
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from slowapi.util import get_remote_address

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("reveal")

DB_URL = os.environ["DATABASE_URL"]
WEBHOOK_SECRET = os.environ["RAZORPAY_WEBHOOK_SECRET"]
rzp = razorpay.Client(auth=(os.environ["RAZORPAY_KEY_ID"], os.environ["RAZORPAY_KEY_SECRET"]))

QR_MINUTES = 5        # how long the QR / unpaid order is valid
REVEAL_MINUTES = 5    # how long the total stays visible after payment
EXPIRE_AFTER_MIN = 6  # background job marks unpaid orders expired after this

pool = ConnectionPool(DB_URL, min_size=1, max_size=10, kwargs={"autocommit": True}, open=False)

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
  id           TEXT PRIMARY KEY,
  amount_paise BIGINT NOT NULL CHECK (amount_paise BETWEEN 100 AND 10000000),
  status       TEXT NOT NULL DEFAULT 'created',   -- created | paid | expired
  qr_id        TEXT,
  qr_image     TEXT,
  payment_id   TEXT UNIQUE,
  reveal_token TEXT UNIQUE,
  reveal_until TIMESTAMPTZ,
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS orders_status_idx ON orders (status, created_at);

-- money received that did NOT unlock anything: refund these from the dashboard
CREATE TABLE IF NOT EXISTS unmatched_payments (
  payment_id   TEXT PRIMARY KEY,
  order_id     TEXT,
  amount_paise BIGINT,
  reason       TEXT,
  refunded     BOOLEAN NOT NULL DEFAULT FALSE,
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


def expire_old_orders() -> int:
    with pool.connection() as c:
        cur = c.execute(
            "UPDATE orders SET status='expired' "
            "WHERE status='created' AND created_at < now() - make_interval(mins => %s)",
            (EXPIRE_AFTER_MIN,),
        )
        return cur.rowcount


async def expiry_loop():
    while True:
        try:
            n = await asyncio.to_thread(expire_old_orders)
            if n:
                log.info("expired %s unpaid orders", n)
        except Exception:
            log.exception("expiry job failed")
        await asyncio.sleep(60)


@asynccontextmanager
async def lifespan(app: FastAPI):
    pool.open(wait=True)
    with pool.connection() as c:
        c.execute(SCHEMA)
    task = asyncio.create_task(expiry_loop())
    yield
    task.cancel()
    pool.close()


limiter = Limiter(key_func=get_remote_address, default_limits=["120/minute"])
app = FastAPI(lifespan=lifespan)
app.state.limiter = limiter
app.add_middleware(SlowAPIMiddleware)


@app.exception_handler(RateLimitExceeded)
async def too_many(request: Request, exc: RateLimitExceeded):
    return JSONResponse({"detail": "Too many requests. Please wait a moment."}, status_code=429)


class NewOrder(BaseModel):
    amount: int  # rupees


@app.get("/api/health")
@limiter.exempt
def health():
    return {"ok": True}


@app.post("/api/orders")
@limiter.limit("5/minute;30/hour")
def create_order(request: Request, body: NewOrder):
    if not (1 <= body.amount <= 100000):
        raise HTTPException(400, "Amount must be between ₹1 and ₹1,00,000")
    oid = secrets.token_urlsafe(12)
    import time

    qr = rzp.qrcode.create({
        "type": "upi_qr",
        "name": "Reveal Total",
        "usage": "single_use",
        "fixed_amount": True,
        "payment_amount": body.amount * 100,
        "description": "Pay to reveal total",
        "close_by": int(time.time()) + QR_MINUTES * 60,
        "notes": {"order_id": oid},
    })
    with pool.connection() as c:
        c.execute(
            "INSERT INTO orders (id, amount_paise, qr_id, qr_image) VALUES (%s,%s,%s,%s)",
            (oid, body.amount * 100, qr["id"], qr["image_url"]),
        )
    return {"order_id": oid}


@app.post("/api/webhook/razorpay")
@limiter.exempt
async def webhook(request: Request, x_razorpay_signature: str = Header(None)):
    raw = await request.body()
    try:
        rzp.utility.verify_webhook_signature(raw.decode(), x_razorpay_signature or "", WEBHOOK_SECRET)
    except Exception:
        raise HTTPException(400, "Bad signature")

    event = json.loads(raw)
    if event.get("event") != "qr_code.credited":
        return {"ok": True}

    pay = event["payload"]["payment"]["entity"]
    qr = event["payload"]["qr_code"]["entity"]
    oid = (qr.get("notes") or {}).get("order_id")
    token = secrets.token_urlsafe(24)

    with pool.connection() as c:
        # Only the first matching, exact-amount webhook for a live order flips it to paid.
        won = c.execute(
            """UPDATE orders
                  SET status='paid', payment_id=%s, reveal_token=%s,
                      reveal_until = now() + make_interval(mins => %s)
                WHERE id=%s AND status='created' AND amount_paise=%s
            RETURNING id""",
            (pay["id"], token, REVEAL_MINUTES, oid, pay["amount"]),
        ).fetchone()
        if won:
            return {"ok": True}

        existing = c.execute(
            "SELECT status, payment_id, amount_paise FROM orders WHERE id=%s", (oid,)
        ).fetchone()

        if existing and existing[1] == pay["id"]:
            return {"ok": True}  # duplicate delivery of a payment we already processed

        if not existing:
            reason = "unknown_order"
        elif existing[2] != pay["amount"]:
            reason = "amount_mismatch"
        else:
            reason = f"order_{existing[0]}"  # e.g. order_expired, order_paid (second payment)

        c.execute(
            """INSERT INTO unmatched_payments (payment_id, order_id, amount_paise, reason)
               VALUES (%s,%s,%s,%s) ON CONFLICT (payment_id) DO NOTHING""",
            (pay["id"], oid, pay["amount"], reason),
        )
        log.warning("UNMATCHED PAYMENT %s order=%s amount=%s reason=%s -> refund it",
                    pay["id"], oid, pay["amount"], reason)
    return {"ok": True}


@app.get("/api/orders/{oid}/status")
def order_status(oid: str):
    with pool.connection() as c:
        row = c.execute(
            """SELECT status, amount_paise, qr_image, reveal_token,
                      EXTRACT(EPOCH FROM (created_at + make_interval(mins => %s) - now())),
                      EXTRACT(EPOCH FROM (reveal_until - now()))
                 FROM orders WHERE id=%s""",
            (QR_MINUTES, oid),
        ).fetchone()
    if not row:
        raise HTTPException(404, "Order not found")

    st, amount, qr_image, token, qr_left, reveal_left = row
    if st == "paid" and reveal_left is not None and reveal_left > 0:
        return {"status": "paid", "token": token, "seconds_left": int(reveal_left)}
    if st == "created" and qr_left > 0:
        return {"status": "created", "amount": amount // 100, "qr_image": qr_image,
                "seconds_left": int(qr_left)}
    return {"status": "expired"}  # pending is never revealed, expired shows nothing


@app.get("/api/total")
def total(token: str):
    with pool.connection() as c:
        row = c.execute(
            """SELECT EXTRACT(EPOCH FROM (reveal_until - now())) FROM orders
                WHERE reveal_token=%s AND status='paid' AND reveal_until > now()""",
            (token,),
        ).fetchone()
        if not row:
            raise HTTPException(403, "Reveal window expired. Pay again to view.")
        (s,) = c.execute(
            "SELECT COALESCE(SUM(amount_paise),0) FROM orders WHERE status='paid'"
        ).fetchone()
    return {"total_rupees": int(s) // 100, "seconds_left": int(row[0])}
