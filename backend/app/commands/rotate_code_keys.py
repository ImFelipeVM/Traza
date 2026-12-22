"""Rotate the Operator code keys: re-encrypt codes and recompute their lookup digests.

Steps, run from ``backend/`` with the NEW key first in each variable and the old key(s)
after it:

    TRAZA_CODE_ENC_KEYS="k2:<new>,k1:<old>"  TRAZA_CODE_INDEX_KEYS="x2:<new>,x1:<old>"
    python -m app.commands.rotate_code_keys            # rotate, in small batches
    python -m app.commands.rotate_code_keys --status   # rows per key, plus a full sweep: every
                                                       # code is decrypted and every digest checked
                                                       # (exit code 2 if anything is damaged)

Only after ``--status`` shows nothing left on the old keys may they be removed from the
environment; ``--status`` and the rotation itself refuse to run when stored data uses a key
that is not configured. Retired codes keep the digest of the key they were issued under:
they are never matched again, only compared when a new code is created (every configured
key is tried). Never prints a code or a key.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.operator_codes import CodeKeyError, code_index, code_keys, decrypt_code, encrypt_code
from app.db.audit_context import set_operator_origin
from app.db.session import SessionLocal
from app.models.operator_auth import OperatorCode
from app.models.production import Operator
from app.services.operator_key_check import KeyCheckReport, verify_keys_against_stored_codes
from app.services.operators import _lock_code_ledger

BATCH_SIZE = 100


def keys_in_use(session: Session) -> dict[str, set[str]]:
    """Key identifiers stored in rows that are still live (current codes)."""
    encryption = set(session.scalars(select(Operator.code_enc_key_id).distinct()))
    index = set(session.scalars(
        select(OperatorCode.index_key_id).where(OperatorCode.retired_at.is_(None)).distinct()
    ))
    return {"encryption": encryption, "index": index}


def require_keys_cover_data(session: Session) -> None:
    keys = code_keys()
    in_use = keys_in_use(session)
    missing_enc = in_use["encryption"] - set(keys.encryption.keys)
    missing_index = in_use["index"] - set(keys.index.keys)
    if missing_enc or missing_index:
        raise CodeKeyError(
            "Stored Operator codes still use keys that are not configured: "
            f"encryption {sorted(missing_enc)}, index {sorted(missing_index)}"
        )


def status(session: Session) -> dict[str, dict[str, int]]:
    counts: dict[str, dict[str, int]] = {"encryption": {}, "index": {}}
    for key_id in session.scalars(select(Operator.code_enc_key_id)):
        counts["encryption"][key_id] = counts["encryption"].get(key_id, 0) + 1
    for key_id in session.scalars(
        select(OperatorCode.index_key_id).where(OperatorCode.retired_at.is_(None))
    ):
        counts["index"][key_id] = counts["index"].get(key_id, 0) + 1
    return counts


def rotate_batch(session: Session, factory_id: UUID, batch_size: int = BATCH_SIZE) -> int:
    """Rotate up to ``batch_size`` Operators of one Factory; returns how many changed."""
    keys = code_keys()
    _lock_code_ledger(session, factory_id)  # creators wait: uniqueness holds during rotation
    set_operator_origin(session, "key_rotation")
    pending = session.scalars(
        select(Operator)
        .outerjoin(
            OperatorCode,
            (OperatorCode.operator_id == Operator.id) & OperatorCode.retired_at.is_(None),
        )
        .where(
            Operator.factory_id == factory_id,
            (Operator.code_enc_key_id != keys.encryption.active_id)
            | (OperatorCode.index_key_id != keys.index.active_id),
        )
        .order_by(Operator.id).limit(batch_size).with_for_update(of=Operator)
    ).all()
    for operator in pending:
        code = decrypt_code(
            operator.factory_id, operator.id, operator.code_enc_key_id, operator.code_ciphertext
        )
        if operator.code_enc_key_id != keys.encryption.active_id:
            operator.code_enc_key_id, operator.code_ciphertext = encrypt_code(
                operator.factory_id, operator.id, code
            )
        current = session.scalar(
            select(OperatorCode).where(
                OperatorCode.operator_id == operator.id, OperatorCode.retired_at.is_(None)
            ).with_for_update()
        )
        if current is not None and current.index_key_id != keys.index.active_id:
            current.index_key_id, current.code_index = code_index(operator.factory_id, code)
    session.flush()
    return len(pending)


def rotate(
    session_factory: Callable[[], Session] = SessionLocal, batch_size: int = BATCH_SIZE
) -> int:
    """Rotate every Factory, each batch in its own transaction. Returns the total changed."""
    with session_factory() as session:
        require_keys_cover_data(session)
        factories = list(session.scalars(select(Operator.factory_id).distinct()))
    total = 0
    for factory_id in factories:
        while True:
            with session_factory() as session:
                changed = rotate_batch(session, factory_id, batch_size)
                session.commit()
            total += changed
            if changed < batch_size:
                break
    return total


def full_check(session: Session) -> KeyCheckReport:
    """Every stored code decrypted and every current digest recomputed (no sampling)."""
    return verify_keys_against_stored_codes(session, full_scan=True)


def describe(report: KeyCheckReport) -> list[str]:
    """Report lines with counts and key identifiers only: never a code, a digest or a key."""
    lines = [
        f"Codes examined by encryption key id: {report.examined_encryption}",
        f"Digests verified by index key id: {report.examined_index}",
    ]
    for key_id, count in report.unreadable_codes.items():
        lines.append(f"PROBLEM: {count} code(s) under encryption key '{key_id}' cannot be decrypted")
    for key_id, count in report.mismatched_digests.items():
        lines.append(f"PROBLEM: {count} digest(s) under index key '{key_id}' do not match their code")
    if not report.has_problems:
        lines.append("Every stored code decrypts and every current digest matches.")
    return lines


def main(argv: list[str]) -> int:
    try:
        with SessionLocal() as session:
            require_keys_cover_data(session)
            if "--status" in argv:
                report = status(session)
                print("Operators by encryption key id:", report["encryption"])
                print("Current codes by index key id:", report["index"])
                checked = full_check(session)  # the complete sweep the start-up sample cannot do
                for line in describe(checked):
                    print(line)
                return 2 if checked.has_problems else 0
    except CodeKeyError as error:
        print(f"Keys do not match the stored data: {error}")
        return 1
    print(f"Operator codes rotated: {rotate()}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
