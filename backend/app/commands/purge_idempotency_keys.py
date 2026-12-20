"""Delete expired POST /factories idempotency records, in small batches.

Run from ``backend/``:  python -m app.commands.purge_idempotency_keys
Each batch is its own transaction. Valid keys and Factories are never touched.
"""

from app.db.session import SessionLocal
from app.services.factories import PURGE_BATCH_SIZE, purge_expired_creation_requests


def main(session_factory=SessionLocal, batch_size: int = PURGE_BATCH_SIZE) -> int:
    total = 0
    while True:
        with session_factory() as session:
            deleted = purge_expired_creation_requests(session, batch_size=batch_size)
            session.commit()
        total += deleted
        if deleted < batch_size:
            return total


if __name__ == "__main__":
    print(f"Expired idempotency records deleted: {main()}")
