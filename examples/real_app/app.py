"""A REAL (not simulated) application: a small bookstore API backed by an actual SQLite database.
It is instrumented with ONE line (tracemind.instrument.init). Failures here are genuine - e.g. POST /admin/lock really
holds an exclusive SQLite lock, so concurrent requests fail with the real error 'database is locked'.

  pip install -r requirements.txt
  TRACEMIND_ENDPOINT=http://localhost:8000 python examples/real_app/app.py        # http://localhost:8200
  python examples/real_app/traffic.py --rps 4                                    # real HTTP traffic against it
"""
import logging
import os
import sqlite3
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tracemind.instrument import init  # noqa: E402

init("bookstore", version=os.getenv("APP_VERSION", "1.0.0"))        # <- the only TraceMind-specific line (call before creating the app)

import uvicorn  # noqa: E402
from fastapi import FastAPI, HTTPException  # noqa: E402
from opentelemetry import trace  # noqa: E402
from pydantic import BaseModel  # noqa: E402

DB = os.getenv("BOOKSTORE_DB", str(Path(__file__).with_name("bookstore.db")))
log = logging.getLogger("bookstore")
app = FastAPI(title="bookstore")


def conn() -> sqlite3.Connection:
    c = sqlite3.connect(DB, timeout=0.3, check_same_thread=False)
    c.row_factory = sqlite3.Row
    return c


def setup():
    c = conn()
    c.execute("CREATE TABLE IF NOT EXISTS books(id INTEGER PRIMARY KEY, title TEXT, price REAL, stock INTEGER)")
    c.execute("CREATE TABLE IF NOT EXISTS orders(id INTEGER PRIMARY KEY AUTOINCREMENT, customer TEXT, book_id INT, qty INT, ts REAL)")
    if not c.execute("SELECT COUNT(*) FROM books").fetchone()[0]:
        c.executemany("INSERT INTO books(id,title,price,stock) VALUES(?,?,?,?)",
                      [(i, f"Book {i}", 5 + i % 20, 10_000) for i in range(1, 51)])
    c.commit(); c.close()


class Order(BaseModel):
    customer: str
    book_id: int
    qty: int = 1


@app.get("/books")
def books():
    c = conn()
    try:
        rows = c.execute("SELECT id,title,price,stock FROM books ORDER BY id LIMIT 20").fetchall()
        return [dict(r) for r in rows]
    except sqlite3.Error:
        log.exception("could not list books")
        raise HTTPException(500, "database error")
    finally:
        c.close()


@app.post("/orders")
def place_order(o: Order):
    trace.get_current_span().set_attribute("app.customer_id", o.customer)
    c = conn()
    try:
        log.info("placing order customer=%s book=%s qty=%s", o.customer, o.book_id, o.qty)
        cur = c.execute("UPDATE books SET stock = stock - ? WHERE id = ? AND stock >= ?", (o.qty, o.book_id, o.qty))
        if cur.rowcount == 0:
            c.rollback(); raise HTTPException(409, "out of stock or unknown book")      # business error (4xx), not a failure
        c.execute("INSERT INTO orders(customer,book_id,qty,ts) VALUES(?,?,?,?)", (o.customer, o.book_id, o.qty, time.time()))
        c.commit()
        return {"status": "ordered"}
    except sqlite3.Error as e:
        log.error("order failed for customer %s: %s: %s", o.customer, type(e).__name__, e)
        raise HTTPException(500, "database error")
    finally:
        c.close()


@app.post("/admin/lock")
def lock_db(seconds: float = 8.0):
    """REAL failure injection: another writer holds an exclusive lock on the database file."""
    def hold():
        c = sqlite3.connect(DB, timeout=1, check_same_thread=False)
        c.execute("BEGIN EXCLUSIVE")
        log.warning("maintenance job holds an exclusive database lock for %.0fs", seconds)
        time.sleep(seconds)
        c.rollback(); c.close()
        log.info("maintenance job released the database lock")
    threading.Thread(target=hold, daemon=True).start()
    return {"locked_for_s": seconds}


if __name__ == "__main__":
    setup()
    uvicorn.run(app, host="127.0.0.1", port=int(os.getenv("PORT", "8200")), log_level="warning")
