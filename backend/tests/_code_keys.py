"""Random Operator code keys for tests, generated on every run and never stored.

Importing this module replaces whatever keys the process has with fresh random
ones, so tests never read, need or write the keys of a real installation.
"""

import base64
import os
import secrets

from app.core.operator_codes import ENCRYPTION_KEYS_ENV, INDEX_KEYS_ENV, reset_code_keys_cache


def random_key_entry(key_id: str) -> str:
    return f"{key_id}:{base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()}"


def install_random_keys() -> None:
    os.environ[ENCRYPTION_KEYS_ENV] = random_key_entry("t1")
    os.environ[INDEX_KEYS_ENV] = random_key_entry("t1")
    reset_code_keys_cache()


install_random_keys()


def add_operator(session, *, operator_id, factory_id, code, **columns):
    """Insert an Operator and its code ledger row, the way the service does (for fixtures)."""
    from app.core.operator_codes import seal_new_code
    from app.models import Operator, OperatorCode

    sealed = seal_new_code(factory_id, operator_id, code)
    operator = Operator(
        id=operator_id, factory_id=factory_id,
        code_ciphertext=sealed["code_ciphertext"], code_enc_key_id=sealed["code_enc_key_id"],
        **columns,
    )
    session.add(operator)
    session.add(OperatorCode(
        operator=operator, code_index=sealed["code_index"], index_key_id=sealed["index_key_id"],
    ))
    return operator


def operator_rows(*, operator_code, **columns):
    """[Operator, OperatorCode] for ``session.add_all`` or ``*`` inside a list of rows."""
    from app.core.operator_codes import seal_new_code
    from app.models import Operator, OperatorCode

    sealed = seal_new_code(columns["factory_id"], columns["id"], operator_code)
    operator = Operator(
        code_ciphertext=sealed["code_ciphertext"], code_enc_key_id=sealed["code_enc_key_id"],
        **columns,
    )
    return [
        operator,
        OperatorCode(
            operator=operator, code_index=sealed["code_index"], index_key_id=sealed["index_key_id"],
        ),
    ]
