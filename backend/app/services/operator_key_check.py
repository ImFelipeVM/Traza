"""Start-up check: do the configured keys really open what the database holds?

Read only. Empty databases pass. Messages name key identifiers (never key values) and
never a code. Comparing identifiers is not enough, since another key could carry the same
identifier, so stored codes are really decrypted and their digests recomputed.

Several rows are examined per key identifier (``SAMPLE_SIZE``). The reasoning: one damaged
row is a data problem, not a key problem. If at least one examined row opens, the key is the
right one: the damaged rows are reported (counts only) and the service starts, because those
rows already show up as ``code_available: false``. Only when none opens is the key blamed and
the start refused. ``full_scan`` (used by ``rotate_code_keys --status``) examines every row.
"""

from __future__ import annotations

import hmac
import logging
from dataclasses import dataclass, field

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.operator_codes import CodeKeyError, candidate_code_indexes, code_keys, decrypt_code
from app.models.operator_auth import OperatorCode
from app.models.production import Operator

SAMPLE_SIZE = 20
logger = logging.getLogger("traza.startup")

_SCHEMA_MESSAGE = (
    "The database schema does not have the Operator code columns yet (migration "
    "0009_operators_terminals is not applied); it cannot be checked against the keys"
)


@dataclass
class KeyCheckReport:
    """What was examined and what was found wrong, as counts and identifiers only."""

    examined_encryption: dict[str, int] = field(default_factory=dict)
    unreadable_codes: dict[str, int] = field(default_factory=dict)
    examined_index: dict[str, int] = field(default_factory=dict)
    mismatched_digests: dict[str, int] = field(default_factory=dict)

    @property
    def has_problems(self) -> bool:
        return bool(self.unreadable_codes or self.mismatched_digests)


def _schema_is_ready(session: Session) -> bool:
    found = session.execute(text(
        "SELECT "
        "(SELECT count(*) FROM information_schema.columns WHERE table_schema = current_schema() "
        " AND table_name = 'operators' AND column_name IN ('code_ciphertext', 'code_enc_key_id')), "
        "(SELECT count(*) FROM information_schema.tables WHERE table_schema = current_schema() "
        " AND table_name = 'operator_codes')"
    )).one()
    return found[0] == 2 and found[1] == 1


def _open(operator: Operator) -> str | None:
    try:
        return decrypt_code(
            operator.factory_id, operator.id, operator.code_enc_key_id, operator.code_ciphertext
        )
    except (CodeKeyError, ValueError):
        return None


def verify_keys_against_stored_codes(
    session: Session, *, full_scan: bool = False
) -> KeyCheckReport:
    """Raise CodeKeyError when the keys do not cover or do not match the stored codes.

    Returns what was examined, so callers can report damaged rows that did not stop them.
    """
    if not _schema_is_ready(session):
        raise CodeKeyError(_SCHEMA_MESSAGE)
    keys = code_keys()
    limit = None if full_scan else SAMPLE_SIZE
    report = KeyCheckReport()

    in_use = sorted(set(session.scalars(select(Operator.code_enc_key_id).distinct())))
    missing = [key_id for key_id in in_use if key_id not in keys.encryption.keys]
    if missing:
        raise CodeKeyError(f"Stored Operator codes use encryption keys that are not configured: {missing}")
    for key_id in in_use:
        rows = session.scalars(
            select(Operator).where(Operator.code_enc_key_id == key_id).order_by(Operator.id).limit(limit)
        ).all()
        opened = sum(1 for operator in rows if _open(operator) is not None)
        report.examined_encryption[key_id] = len(rows)
        if opened == 0:
            raise CodeKeyError(
                f"The configured encryption key '{key_id}' opens none of the {len(rows)} stored codes "
                "examined under that identifier: the key is wrong or the data is damaged"
            )
        if opened < len(rows):
            report.unreadable_codes[key_id] = len(rows) - opened

    index_in_use = sorted(set(session.scalars(
        select(OperatorCode.index_key_id).where(OperatorCode.retired_at.is_(None)).distinct()
    )))
    missing = [key_id for key_id in index_in_use if key_id not in keys.index.keys]
    if missing:
        raise CodeKeyError(f"Current Operator codes use index keys that are not configured: {missing}")
    for key_id in index_in_use:
        pairs = session.execute(
            select(OperatorCode, Operator)
            .join(Operator, Operator.id == OperatorCode.operator_id)
            .where(OperatorCode.retired_at.is_(None), OperatorCode.index_key_id == key_id)
            .order_by(OperatorCode.operator_id).limit(limit)
        ).all()
        verified = matched = 0
        for ledger, operator in pairs:
            code = _open(operator)
            if code is None:
                continue  # already counted as unreadable above, or outside that sample
            verified += 1
            digest = dict(candidate_code_indexes(operator.factory_id, code))[key_id]
            if hmac.compare_digest(digest, bytes(ledger.code_index)):
                matched += 1
        report.examined_index[key_id] = verified
        if verified and matched == 0:
            raise CodeKeyError(
                f"The configured index key '{key_id}' matches none of the {verified} stored digests "
                "examined under that identifier"
            )
        if matched < verified:
            report.mismatched_digests[key_id] = verified - matched
    return report


def log_report(report: KeyCheckReport) -> None:
    """Warn about damaged rows that did not stop the start. Counts and identifiers only."""
    for key_id, count in report.unreadable_codes.items():
        logger.warning(
            "%d examined Operator code(s) stored under encryption key '%s' cannot be decrypted; "
            "they are shown as unavailable until their Operators are reset", count, key_id,
        )
    for key_id, count in report.mismatched_digests.items():
        logger.warning(
            "%d examined Operator code digest(s) under index key '%s' do not match their code; "
            "those Operators cannot sign in until reset; run rotate_code_keys --status", count, key_id,
        )
