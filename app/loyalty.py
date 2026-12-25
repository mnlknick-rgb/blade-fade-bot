from __future__ import annotations

import os
from dataclasses import dataclass
import aiosqlite


@dataclass(frozen=True)
class LoyaltyConfig:
    cashback_percent: int = 5
    every_nth_visit: int = 5
    nth_visit_discount_pct: int = 15


DEFAULT_LOYALTY = LoyaltyConfig(
    cashback_percent=int(os.getenv("LOYALTY_CASHBACK_PCT", "5")),
    every_nth_visit=int(os.getenv("LOYALTY_NTH_VISIT", "5")),
    nth_visit_discount_pct=int(os.getenv("LOYALTY_NTH_DISCOUNT_PCT", "15")),
)


async def init_loyalty_tables(db_path: str) -> None:
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS loyalty_profiles (
                user_id INTEGER PRIMARY KEY,
                points INTEGER NOT NULL DEFAULT 0,
                completed_visits INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS loyalty_ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                booking_id INTEGER NOT NULL UNIQUE,
                user_id INTEGER NOT NULL,
                delta_points INTEGER NOT NULL,
                reason TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        await db.commit()


async def accrue_for_booking(
    db_path: str,
    booking_id: int,
    price: int,
    config: LoyaltyConfig = DEFAULT_LOYALTY,
) -> dict[str, int | bool]:
    async with aiosqlite.connect(db_path) as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            cur = await db.execute(
                "SELECT user_id, status FROM bookings WHERE id = ?",
                (booking_id,),
            )
            row = await cur.fetchone()
            if not row:
                await db.rollback()
                return {
                    "accrued": False,
                    "points_added": 0,
                    "completed_visits": 0,
                    "next_is_discount": False,
                }

            user_id = int(row[0])
            points_added = max(0, (price * config.cashback_percent) // 100)

            cur = await db.execute(
                """
                INSERT OR IGNORE INTO loyalty_ledger (booking_id, user_id, delta_points, reason)
                VALUES (?, ?, ?, 'arrived_cashback')
                """,
                (booking_id, user_id, points_added),
            )
            if cur.rowcount == 0:
                await db.rollback()
                profile = await get_loyalty_profile(db_path, user_id, config)
                return {
                    "accrued": False,
                    "points_added": 0,
                    "completed_visits": profile["completed_visits"],
                    "next_is_discount": profile["next_is_discount"],
                }

            await db.execute(
                """
                INSERT INTO loyalty_profiles (user_id, points, completed_visits)
                VALUES (?, ?, 1)
                ON CONFLICT(user_id) DO UPDATE SET
                    points = points + excluded.points,
                    completed_visits = completed_visits + 1
                """,
                (user_id, points_added),
            )
            await db.commit()
        except Exception:
            await db.rollback()
            raise

    profile = await get_loyalty_profile(db_path, user_id, config)
    return {
        "accrued": True,
        "points_added": points_added,
        "completed_visits": profile["completed_visits"],
        "next_is_discount": profile["next_is_discount"],
    }

async def get_loyalty_profile(
    db_path: str,
    user_id: int,
    config: LoyaltyConfig = DEFAULT_LOYALTY,
) -> dict[str, int | bool]:
    async with aiosqlite.connect(db_path) as db:
        cur = await db.execute(
            "SELECT points, completed_visits FROM loyalty_profiles WHERE user_id = ?",
            (user_id,),
        )
        row = await cur.fetchone()

    points = int(row[0]) if row else 0
    visits = int(row[1]) if row else 0

    if config.every_nth_visit > 0:
        remainder = visits % config.every_nth_visit
        visits_to_discount = (
            config.every_nth_visit - remainder if remainder != 0 else config.every_nth_visit
        )
        next_is_discount = visits > 0 and remainder == 0
    else:
        visits_to_discount = 0
        next_is_discount = False

    return {
        "points": points,
        "completed_visits": visits,
        "visits_to_discount": visits_to_discount,
        "next_is_discount": next_is_discount,
    }


def format_loyalty_block(profile: dict[str, int | bool], config: LoyaltyConfig = DEFAULT_LOYALTY) -> str:
    lines = [
        f"Баланс баллов: {profile['points']}",
        f"Завершённых визитов: {profile['completed_visits']}",
    ]
    if config.every_nth_visit > 0:
        if profile["next_is_discount"]:
            lines.append(f"Доступна скидка {config.nth_visit_discount_pct}% на следующий визит")
        else:
            lines.append(
                f"До скидки {config.nth_visit_discount_pct}% (каждый {config.every_nth_visit}-й визит): "
                f"осталось {profile['visits_to_discount']}"
            )
    return "\n".join(lines)


async def get_loyalty_history(db_path: str, user_id: int, limit: int = 8) -> list[tuple]:
    import aiosqlite
    async with aiosqlite.connect(db_path) as db:
        cur = await db.execute(
            """
            SELECT booking_id, delta_points, reason, created_at
            FROM loyalty_ledger
            WHERE user_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (user_id, limit),
        )
        return list(await cur.fetchall())


async def redeem_for_booking(
    db_path: str,
    user_id: int,
    booking_id: int,
    service_price: int,
    requested_points: int,
    max_pct: int = 30,
) -> dict:
    import sqlite3
    import aiosqlite
    from datetime import datetime, timezone

    cap = max(0, (int(service_price) * int(max_pct)) // 100)
    points = max(0, min(int(requested_points), cap))
    if points <= 0:
        return {"redeemed": False, "points": 0, "reason": "zero"}

    idem_key = f"redeem:booking:{int(booking_id)}"
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    async with aiosqlite.connect(db_path, timeout=30.0, isolation_level=None) as db:
        await db.execute("PRAGMA busy_timeout=10000;")
        await db.execute("BEGIN IMMEDIATE")
        try:
            cur = await db.execute(
                "SELECT id, delta_points FROM loyalty_ledger WHERE idempotency_key = ?",
                (idem_key,),
            )
            existing = await cur.fetchone()
            if existing:
                cur_bal = await db.execute(
                    "SELECT points FROM loyalty_profiles WHERE user_id = ?",
                    (user_id,),
                )
                bal_row = await cur_bal.fetchone()
                balance = int(bal_row[0]) if bal_row else 0
                await db.execute("COMMIT")
                return {
                    "redeemed": False,
                    "points": abs(int(existing[1])),
                    "reason": "already_redeemed",
                    "balance_after": balance,
                }

            cur = await db.execute(
                "SELECT points FROM loyalty_profiles WHERE user_id = ?",
                (user_id,),
            )
            row = await cur.fetchone()
            balance = int(row[0]) if row else 0
            points = min(points, balance)
            if points <= 0:
                await db.execute("ROLLBACK")
                return {
                    "redeemed": False,
                    "points": 0,
                    "reason": "insufficient_balance",
                    "balance": balance,
                }

            upd = await db.execute(
                """
                UPDATE loyalty_profiles
                SET points = points - ?
                WHERE user_id = ? AND points >= ?
                """,
                (points, user_id, points),
            )
            if upd.rowcount != 1:
                await db.execute("ROLLBACK")
                return {
                    "redeemed": False,
                    "points": 0,
                    "reason": "insufficient_balance",
                    "balance": balance,
                }

            await db.execute(
                """
                INSERT INTO loyalty_ledger
                    (booking_id, user_id, delta_points, reason, idempotency_key, created_at)
                VALUES (?, ?, ?, 'redeem_booking', ?, ?)
                """,
                (booking_id, user_id, -points, idem_key, now_iso),
            )
            await db.execute("COMMIT")
            return {
                "redeemed": True,
                "points": points,
                "balance_after": balance - points,
            }
        except sqlite3.IntegrityError:
            await db.execute("ROLLBACK")
            return {"redeemed": False, "points": 0, "reason": "already_redeemed"}
        except Exception:
            await db.execute("ROLLBACK")
            raise

