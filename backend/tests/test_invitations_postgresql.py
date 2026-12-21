"""Block 7C (invitations and the invitee's inbox) against real PostgreSQL, over HTTP.

Only ``traza_test``, one temporary schema per test. Unlike the other integration
modules, the membership-origin guard stays installed here: the only way to get a
membership is a Factory creation or an accepted invitation.
"""

from __future__ import annotations

import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from uuid import UUID, uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.exc import DBAPIError

from tests import test_factories_postgresql as factories_harness
from tests import test_postgresql_integrity as harness

from app.db.audit_context import set_membership_origin
from app.models import AuditLog, FactoryInvitation, Membership, Notification, Role
from app.services import invitations as invitations_service

REVISIONS = ("0001_initial_schema.py", "0002_postgresql_triggers.py", "0003_rbac.py",
             "0004_lifecycle.py", "0005_accounts.py", "0006_factory_creation.py",
             "0007_hardening.py", "0008_invitations.py")
INBOX_KEYS = {"id", "factory_name", "role_name", "invited_by", "status", "created_at", "expires_at"}


class InvitationPostgreSQLTests(unittest.TestCase):
    # Borrowed one by one so unittest does not run the other modules' tests again.
    _Integrity = harness.PostgreSQLIntegrityTests
    _Factories = factories_harness.FactoryPostgreSQLTests
    setUpClass = classmethod(_Integrity.setUpClass.__func__)
    tearDownClass = classmethod(_Integrity.tearDownClass.__func__)
    setUp = _Integrity.setUp
    tearDown = _Integrity.tearDown
    http_client = _Integrity.http_client
    load_revision = _Integrity.load_revision
    _drop_schema = _Integrity._drop_schema
    enforce_membership_origin = True
    PASSWORD = _Factories.PASSWORD
    BODY = _Factories.BODY
    sign_in = _Factories.sign_in
    create = _Factories.create
    count = _Factories.count
    user_id = _Factories.user_id
    sql = _Factories.sql
    del _Integrity, _Factories

    # Helpers

    def world(self, client) -> dict:
        """Ana owns a Factory with three roles; Ben and Cid have accounts and no membership."""
        self.sql(
            "INSERT INTO permissions (id, code, description, category) VALUES "
            "(gen_random_uuid(), 'memberships.manage', 'x', 'ADMIN'), "
            "(gen_random_uuid(), 'factory.settings.manage', 'x', 'GENERAL')"
        )
        ana = self.sign_in(client, "ana@example.com")
        ben = self.sign_in(client, "ben@example.com")
        cid = self.sign_in(client, "cid@example.com")
        factory = self.create(client, ana).json()
        factory_id = factory["id"]
        roles = {"owner": factory["role"]["id"]}
        for key, name, codes in (
            ("manager", "Gestor", ["memberships.manage"]),
            ("operator", "Operador", []),
            ("supervisor", "Supervisor", ["memberships.manage", "factory.settings.manage"]),
        ):
            created = client.post(
                f"/factories/{factory_id}/roles", headers=ana,
                json={"name": name, "permission_codes": codes, "reason": "setup"},
            )
            self.assertEqual(created.status_code, 201, created.text)
            roles[key] = created.json()["id"]
        return {"ana": ana, "ben": ben, "cid": cid, "factory": factory_id, "roles": roles}

    def invite(self, client, w, who="ana", email="ben@example.com", role="operator", factory=None):
        return client.post(
            f"/factories/{factory or w['factory']}/invitations", headers=w[who],
            json={"email": email, "role_id": w["roles"].get(role, role)},
        )

    def inbox(self, client, auth):
        response = client.get("/me/invitations", headers=auth)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def answer(self, client, auth, invitation_id, verb="accept"):
        return client.post(f"/me/invitations/{invitation_id}/{verb}", headers=auth)

    def invitation_rows(self):
        with self.Session() as session:
            return list(session.scalars(select(FactoryInvitation).order_by(FactoryInvitation.created_at)))

    def memberships_of(self, email):
        with self.Session() as session:
            return list(session.scalars(select(Membership).where(Membership.user_id == self.user_id(email))))

    def audit_actions(self):
        with self.Session() as session:
            return [row.action for row in session.scalars(select(AuditLog).order_by(AuditLog.created_at))]

    # The flow

    def test_invite_see_accept_creates_the_membership_with_audit_and_notification(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            created = self.invite(client, w, role="manager")
            self.assertEqual(created.status_code, 201, created.text)
            body = created.json()
            self.assertEqual((body["status"], body["invited_email"], body["role_name"]),
                             ("PENDING", "ben@example.com", "Gestor"))
            self.assertEqual(self.inbox(client, w["cid"]), [])
            self.assertEqual(self.inbox(client, w["ana"]), [])
            items = self.inbox(client, w["ben"])
            self.assertEqual(len(items), 1)
            self.assertEqual(set(items[0]), INBOX_KEYS)
            self.assertEqual((items[0]["factory_name"], items[0]["role_name"], items[0]["invited_by"]),
                             ("Jeans del Sur", "Gestor", "Ana"))
            accepted = self.answer(client, w["ben"], body["id"])
            self.assertEqual(accepted.status_code, 200, accepted.text)
            self.assertEqual(self.inbox(client, w["ben"]), [])
            ben = self.memberships_of("ben@example.com")
            self.assertEqual([(m.status, str(m.role_id), str(m.factory_id)) for m in ben],
                             [("ACTIVE", w["roles"]["manager"], w["factory"])])
            self.assertEqual(
                [row["status"] for row in client.get(f"/factories/{w['factory']}/invitations", headers=w["ana"]).json()],
                ["ACCEPTED"],
            )
            for retry in ("accept", "reject"):
                self.assertEqual(self.answer(client, w["ben"], body["id"], retry).status_code, 409)
            notes = client.get(f"/factories/{w['factory']}/notifications", headers=w["ana"]).json()
            self.assertIn("INVITATION_ACCEPTED", [n["type"] for n in notes])
        actions = self.audit_actions()
        for action in ("invitation.created", "invitation.accepted", "membership.created"):
            self.assertIn(action, actions)
        self.assertEqual(len(self.memberships_of("ben@example.com")), 1)

    def test_rejecting_closes_it_and_allows_a_new_invitation(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            first = self.invite(client, w).json()
            self.assertEqual(self.answer(client, w["ben"], first["id"], "reject").status_code, 200)
            self.assertEqual(self.memberships_of("ben@example.com"), [])
            self.assertEqual(self.answer(client, w["ben"], first["id"]).status_code, 409)
            again = self.invite(client, w)
            self.assertEqual(again.status_code, 201, again.text)
            self.assertEqual([i["status"] for i in self.inbox(client, w["ben"])], ["PENDING"])
            notes = client.get(f"/factories/{w['factory']}/notifications", headers=w["ana"]).json()
            self.assertIn("INVITATION_REJECTED", [n["type"] for n in notes])
        with self.Session() as session:
            rejected = session.scalar(select(AuditLog).where(AuditLog.action == "invitation.rejected"))
        self.assertIsNone(rejected.actor_user_id)
        self.assertEqual(rejected.new_values["resolved_by_user_id"], str(self.user_id("ben@example.com")))

    def test_an_address_that_is_not_registered_yet_can_be_invited(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            created = self.invite(client, w, email="  Dora@Example.COM ")
            self.assertEqual(created.status_code, 201, created.text)
            dora = self.sign_in(client, "dora@example.com")
            self.assertEqual(len(self.inbox(client, dora)), 1)
            self.assertEqual(self.answer(client, dora, created.json()["id"]).status_code, 200)

    def test_duplicates_and_existing_members_get_the_same_neutral_conflict(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            self.assertEqual(self.invite(client, w).status_code, 201)
            pending = self.invite(client, w, email=" BEN@example.com ")
            member = self.invite(client, w, email="ana@example.com")
            self.assertEqual((pending.status_code, member.status_code), (409, 409))
            self.assertEqual(pending.json(), member.json())
            for bad in ("nope", "a@b", "", "x" * 400 + "@example.com"):
                self.assertIn(self.invite(client, w, email=bad).status_code, (409, 422), bad)
            self.assertEqual(len(self.invitation_rows()), 1)

    # Authorization

    def test_roles_are_limited_to_what_the_inviter_already_holds(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            gestor = self.invite(client, w, email="ben@example.com", role="manager").json()
            self.answer(client, w["ben"], gestor["id"])
            cases = {
                "owner": 403,       # only an Owner invites an Owner
                "supervisor": 403,  # holds a permission the inviter lacks
                "manager": 201,     # exactly what the inviter holds
                "operator": 201,    # fewer permissions
            }
            for index, (role, expected) in enumerate(cases.items()):
                response = self.invite(client, w, who="ben", email=f"new{index}@example.com", role=role)
                self.assertEqual(response.status_code, expected, (role, response.text))
            owner_invite = self.invite(client, w, who="ana", email="owner@example.com", role="owner")
            self.assertEqual(owner_invite.status_code, 201, owner_invite.text)
            denied = client.post(
                f"/factories/{w['factory']}/invitations/{owner_invite.json()['id']}/revoke",
                headers=w["ben"], json={"reason": "no"},
            )
            self.assertEqual(denied.status_code, 403)
            allowed = client.post(
                f"/factories/{w['factory']}/invitations/{owner_invite.json()['id']}/revoke",
                headers=w["ana"], json={"reason": "changed my mind"},
            )
            self.assertEqual(allowed.status_code, 200, allowed.text)

    def test_members_without_the_permission_and_strangers_cannot_manage_invitations(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            ordinary = self.invite(client, w, email="ben@example.com", role="operator").json()
            self.answer(client, w["ben"], ordinary["id"])
            self.assertEqual(self.invite(client, w, who="ben", email="x@example.com").status_code, 403)
            self.assertEqual(client.get(f"/factories/{w['factory']}/invitations", headers=w["ben"]).status_code, 403)
            for path in ("", "/anything/revoke"):
                self.assertIn(client.get(f"/factories/{w['factory']}/invitations{path}", headers=w["cid"]).status_code,
                              (404, 405))
            self.assertEqual(self.invite(client, w, who="cid", email="x@example.com").status_code, 404)
            self.assertEqual(client.get(f"/factories/{w['factory']}/invitations", headers=w["cid"]).status_code, 404)
            self.assertEqual(client.get(f"/factories/{w['factory']}/invitations").status_code, 401)

    def test_nothing_crosses_factories(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            other = self.create(client, w["cid"], key="cids", name="Otra").json()
            mine = self.invite(client, w).json()
            # Ben's invitation is invisible and untouchable to everyone else.
            self.assertEqual(self.answer(client, w["cid"], mine["id"]).status_code, 404)
            self.assertEqual(self.answer(client, w["cid"], mine["id"], "reject").status_code, 404)
            revoke = client.post(f"/factories/{other['id']}/invitations/{mine['id']}/revoke",
                                 headers=w["cid"], json={"reason": "x"})
            self.assertEqual(revoke.status_code, 404)
            # A role of another Factory cannot be offered.
            foreign = self.invite(client, w, email="dora@example.com", role=other["role"]["id"])
            self.assertEqual(foreign.status_code, 404)
            self.assertEqual(client.get(f"/factories/{other['id']}/invitations", headers=w["ana"]).status_code, 404)
            self.assertEqual([r.status for r in self.invitation_rows()], ["PENDING"])

    # Lifecycle

    def test_revoking_stops_the_invitation(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            created = self.invite(client, w).json()
            url = f"/factories/{w['factory']}/invitations/{created['id']}/revoke"
            self.assertEqual(client.post(url, headers=w["ana"], json={}).status_code, 422)
            self.assertEqual(client.post(url, headers=w["ana"], json={"reason": "oops"}).status_code, 200)
            self.assertEqual(client.post(url, headers=w["ana"], json={"reason": "again"}).status_code, 409)
            self.assertEqual(self.inbox(client, w["ben"]), [])
            self.assertEqual(self.answer(client, w["ben"], created["id"]).status_code, 409)
            self.assertEqual(self.memberships_of("ben@example.com"), [])
            self.assertEqual(self.invite(client, w).status_code, 201)
        with self.Session() as session:
            revoked = session.scalar(select(AuditLog).where(AuditLog.action == "invitation.revoked"))
        self.assertEqual((revoked.reason, revoked.actor_user_id), ("oops", self.user_id()))

    def test_an_expired_invitation_cannot_be_used_and_can_be_replaced(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            created = self.invite(client, w).json()
            self.sql("UPDATE factory_invitations SET created_at = now() - interval '9 days', "
                     "expires_at = now() - interval '2 days'")
            self.assertEqual(self.inbox(client, w["ben"]), [])
            self.assertEqual(self.answer(client, w["ben"], created["id"]).status_code, 409)
            listing = client.get(f"/factories/{w['factory']}/invitations", headers=w["ana"]).json()
            self.assertEqual([row["status"] for row in listing], ["EXPIRED"])
            revoke = client.post(f"/factories/{w['factory']}/invitations/{created['id']}/revoke",
                                 headers=w["ana"], json={"reason": "late"})
            self.assertEqual(revoke.status_code, 409)
            fresh = self.invite(client, w)
            self.assertEqual(fresh.status_code, 201, fresh.text)
            self.assertEqual(sorted(r.status for r in self.invitation_rows()), ["EXPIRED", "PENDING"])
            self.assertIn("invitation.expired", self.audit_actions())
            self.assertEqual(self.answer(client, w["ben"], fresh.json()["id"]).status_code, 200)
        with self.Session() as session:
            lifetime = session.execute(text(
                "SELECT expires_at - created_at FROM factory_invitations WHERE status = 'ACCEPTED'"
            )).scalar_one()
        self.assertEqual(lifetime.days, 7)

    def test_deleting_a_role_revokes_its_open_invitations(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            created = self.invite(client, w, role="operator").json()
            deleted = client.delete(
                f"/factories/{w['factory']}/roles/{w['roles']['operator']}",
                headers=w["ana"], params={"reason": "obsolete"},
            )
            self.assertEqual(deleted.status_code, 204, deleted.text)
            self.assertEqual([r.status for r in self.invitation_rows()], ["REVOKED"])
            self.assertEqual(self.answer(client, w["ben"], created["id"]).status_code, 409)
            self.assertIn("invitation.revoked", self.audit_actions())

    def test_an_inactive_factory_or_account_cannot_accept(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            created = self.invite(client, w).json()
            off = client.post(f"/factories/{w['factory']}/deactivate", headers=w["ana"], json={"reason": "pause"})
            self.assertEqual(off.status_code, 200, off.text)
            self.assertEqual(self.inbox(client, w["ben"]), [])
            self.assertEqual(self.answer(client, w["ben"], created["id"]).status_code, 409)
            self.assertEqual(self.memberships_of("ben@example.com"), [])
            on = client.post(f"/factories/{w['factory']}/reactivate", headers=w["ana"], json={"reason": "back"})
            self.assertEqual(on.status_code, 200, on.text)
            self.sql("UPDATE users SET status = 'INACTIVE' WHERE email = 'ben@example.com'")
            blocked = self.answer(client, w["ben"], created["id"])
            self.assertIn(blocked.status_code, (401, 403))
            self.assertEqual(self.memberships_of("ben@example.com"), [])

    # Concurrency

    def test_eight_simultaneous_accepts_create_one_membership(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            created = self.invite(client, w).json()
            with ThreadPoolExecutor(max_workers=8) as pool:
                codes = sorted(f.result(timeout=60) for f in [
                    pool.submit(lambda: self.answer(client, w["ben"], created["id"]).status_code)
                    for _ in range(8)
                ])
        self.assertEqual(codes, [200] + [409] * 7)
        self.assertEqual(len(self.memberships_of("ben@example.com")), 1)
        self.assertEqual(self.count(AuditLog, AuditLog.action == "membership.created"), 2)  # Ana's and Ben's
        self.assertEqual(self.count(Notification, Notification.type == "INVITATION_ACCEPTED"), 1)

    def test_accept_against_revoke_has_one_winner_and_consistent_data(self) -> None:
        with self.http_client() as client:
            for round_ in range(6):
                w = self.world(client) if round_ == 0 else w
                created = self.invite(client, w, email=f"r{round_}@example.com").json()
                runner = self.sign_in(client, f"r{round_}@example.com")
                revoke_url = f"/factories/{w['factory']}/invitations/{created['id']}/revoke"
                with ThreadPoolExecutor(max_workers=2) as pool:
                    accept = pool.submit(lambda: self.answer(client, runner, created["id"]).status_code)
                    revoke = pool.submit(lambda: client.post(revoke_url, headers=w["ana"],
                                                             json={"reason": "race"}).status_code)
                    results = (accept.result(timeout=60), revoke.result(timeout=60))
                self.assertIn(results, ((200, 409), (409, 200)), results)
                state = [r.status for r in self.invitation_rows() if r.invited_email == f"r{round_}@example.com"]
                members = self.memberships_of(f"r{round_}@example.com")
                self.assertEqual((state, len(members)),
                                 (["ACCEPTED"], 1) if results[0] == 200 else (["REVOKED"], 0))

    def test_simultaneous_duplicate_invitations_leave_one_open(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            with ThreadPoolExecutor(max_workers=8) as pool:
                codes = sorted(f.result(timeout=60) for f in [
                    pool.submit(lambda: self.invite(client, w).status_code) for _ in range(8)
                ])
        self.assertEqual(codes, [201] + [409] * 7)
        self.assertEqual(self.count(FactoryInvitation), 1)

    def test_inviting_while_the_role_is_deleted_never_leaves_a_dangling_invitation(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            with ThreadPoolExecutor(max_workers=2) as pool:
                invited = pool.submit(lambda: self.invite(client, w, role="operator").status_code)
                deleted = pool.submit(lambda: client.delete(
                    f"/factories/{w['factory']}/roles/{w['roles']['operator']}",
                    headers=w["ana"], params={"reason": "race"}).status_code)
                results = (invited.result(timeout=60), deleted.result(timeout=60))
        self.assertIn(results, ((201, 204), (404, 204)), results)
        self.assertEqual(self.count(Role, Role.id == UUID(w["roles"]["operator"])), 0)
        self.assertTrue(all(r.status == "REVOKED" for r in self.invitation_rows()))

    # Audit findings

    def test_creating_many_invitations_on_one_connection_keeps_working(self) -> None:
        # psycopg prepares a statement after a few runs; the partial-index predicate must be constant.
        with self.http_client() as client:
            w = self.world(client)
            codes = [self.invite(client, w, email=f"m{n}@example.com").status_code for n in range(20)]
        self.assertEqual(codes, [201] * 20)

    def test_accept_during_a_role_deletion_waits_instead_of_deadlocking(self) -> None:
        real = invitations_service.revoke_pending_for_role
        deleting, release = threading.Event(), threading.Event()

        def paused(*args, **kwargs):
            deleting.set()  # the role row is locked, the invitations are not yet
            release.wait(30)
            return real(*args, **kwargs)

        with self.http_client() as client:
            w = self.world(client)
            created = self.invite(client, w, role="operator").json()
            with patch.object(invitations_service, "revoke_pending_for_role", paused), \
                    ThreadPoolExecutor(max_workers=2) as pool:
                deleted = pool.submit(lambda: client.delete(
                    f"/factories/{w['factory']}/roles/{w['roles']['operator']}",
                    headers=w["ana"], params={"reason": "race"}).status_code)
                self.assertTrue(deleting.wait(30))
                accepted = pool.submit(lambda: self.answer(client, w["ben"], created["id"]).status_code)
                time.sleep(1.5)
                release.set()
                results = (accepted.result(timeout=60), deleted.result(timeout=60))
        self.assertEqual(results, (409, 204))
        self.assertEqual(self.memberships_of("ben@example.com"), [])

    def test_revoking_or_reinviting_while_it_is_being_accepted_never_deadlocks(self) -> None:
        real = invitations_service._notify_inviter_and_owners
        with self.http_client() as client:
            w = self.world(client)
            for name, rival in (("revoke", "revoke"), ("duplicate", "invite")):
                with self.subTest(rival=name):
                    email = f"{name}@example.com"
                    invitee = self.sign_in(client, email)
                    created = self.invite(client, w, email=email).json()
                    updated, release = threading.Event(), threading.Event()

                    def paused(*args, **kwargs):
                        updated.set()  # invitation row updated; the notification is still to come
                        release.wait(30)
                        return real(*args, **kwargs)

                    url = f"/factories/{w['factory']}/invitations/{created['id']}/revoke"
                    calls = {
                        "revoke": lambda: client.post(url, headers=w["ana"], json={"reason": "race"}).status_code,
                        "invite": lambda: self.invite(client, w, email=email).status_code,
                    }
                    with patch.object(invitations_service, "_notify_inviter_and_owners", paused), \
                            ThreadPoolExecutor(max_workers=2) as pool:
                        accepted = pool.submit(lambda: self.answer(client, invitee, created["id"]).status_code)
                        self.assertTrue(updated.wait(30))
                        other = pool.submit(calls[rival])
                        time.sleep(1.5)
                        release.set()
                        results = (accepted.result(timeout=60), other.result(timeout=60))
                    self.assertEqual(results, (200, 409))

    def test_the_stored_address_is_clean_so_control_characters_cannot_duplicate_it(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            first = self.invite(client, w, email="\teve@example.com\n")
            self.assertEqual(first.status_code, 201, first.text)
            self.assertEqual(first.json()["invited_email"], "eve@example.com")
            for variant in ("eve@example.com", "eve@example.com\r\n", " EVE@example.com\t"):
                self.assertEqual(self.invite(client, w, email=variant).status_code, 409, repr(variant))

    def test_a_null_byte_in_the_revocation_reason_is_invalid_input(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            created = self.invite(client, w).json()
            response = client.post(f"/factories/{w['factory']}/invitations/{created['id']}/revoke",
                                   headers=w["ana"], json={"reason": "bad\x00byte"})
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual([r.status for r in self.invitation_rows()], ["PENDING"])

    ORIGIN = "SELECT set_config('traza.membership_origin', :origin, true)"
    INSERT_MEMBER = ("INSERT INTO memberships (id, user_id, factory_id, role_id, status) "
                     "VALUES (gen_random_uuid(), :user, :factory, :role, 'ACTIVE')")

    def test_one_accounts_invitation_does_not_admit_another(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            self.invite(client, w, role="manager")
            self.assert_refused(
                [self.ORIGIN, self.INSERT_MEMBER], origin="invitation", user=self.user_id("cid@example.com"),
                factory=UUID(w["factory"]), role=UUID(w["roles"]["manager"]))
        self.assertEqual(self.memberships_of("cid@example.com"), [])

    def test_a_closed_invitation_admits_nobody(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            values = dict(origin="invitation", user=self.user_id("ben@example.com"),
                          factory=UUID(w["factory"]), role=UUID(w["roles"]["manager"]))
            rejected = self.invite(client, w, role="manager").json()
            self.answer(client, w["ben"], rejected["id"], "reject")
            self.assert_refused([self.ORIGIN, self.INSERT_MEMBER], **values)
            revoked = self.invite(client, w, role="manager").json()
            client.post(f"/factories/{w['factory']}/invitations/{revoked['id']}/revoke",
                        headers=w["ana"], json={"reason": "no"})
            self.assert_refused([self.ORIGIN, self.INSERT_MEMBER], **values)
        self.assertEqual(self.memberships_of("ben@example.com"), [])

    def test_factory_creation_admits_only_the_first_owner(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
        ben = self.user_id("ben@example.com")
        # A second Owner in an existing Factory.
        self.assert_refused(
            [self.ORIGIN, self.INSERT_MEMBER], origin="factory_creation", user=ben,
            factory=UUID(w["factory"]), role=UUID(w["roles"]["owner"]))
        # The first member of a Factory, but not as Owner.
        factory, owner, plain = uuid4(), uuid4(), uuid4()
        self.sql("INSERT INTO factories (id, name, status, timezone_name, production_cut_cadence, "
                 "payment_cadence, operator_session_idle_seconds) "
                 "VALUES (:f, 'Nueva', 'ACTIVE', 'UTC', '{}', '{}', 300)", f=factory)
        self.sql("INSERT INTO roles (id, factory_id, name, system_key) VALUES (:r, :f, 'Propietario', 'OWNER')",
                 r=owner, f=factory)
        self.sql("INSERT INTO roles (id, factory_id, name) VALUES (:r, :f, 'Otro')", r=plain, f=factory)
        values = dict(origin="factory_creation", user=ben, factory=factory)
        self.assert_refused([self.ORIGIN, self.INSERT_MEMBER], role=plain, **values)
        self.raw([self.ORIGIN, self.INSERT_MEMBER], role=owner, **values)
        self.assertEqual(len(self.memberships_of("ben@example.com")), 1)

    # Database guards, bypassing the application

    def assert_refused(self, statements, constraint="ck_memberships_origin", **values):
        """The database, not the application, must refuse: check the named constraint."""
        with self.assertRaises(DBAPIError) as caught:
            self.raw(statements, **values)
        self.assertEqual(caught.exception.orig.diag.constraint_name, constraint)

    def raw(self, statements, **values):
        with self.engine.begin() as connection:
            for statement in statements:
                connection.execute(text(statement), values)

    def test_memberships_cannot_be_inserted_without_a_valid_origin(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            ben = self.user_id("ben@example.com")
            values = dict(user=ben, factory=UUID(w["factory"]), role=UUID(w["roles"]["operator"]))
            insert = ("INSERT INTO memberships (id, user_id, factory_id, role_id, status) "
                      "VALUES (gen_random_uuid(), :user, :factory, :role, 'ACTIVE')")
            origin = "SELECT set_config('traza.membership_origin', :origin, true)"
            attempts = {
                "no origin": [],
                "test_fixture": [origin],
                "empty": [origin],
                "invitation without one": [origin],
                "factory_creation on an existing Factory": [origin],
            }
            origins = {"test_fixture": "test_fixture", "empty": "", "invitation without one": "invitation",
                       "factory_creation on an existing Factory": "factory_creation"}
            for name, prefix in attempts.items():
                with self.subTest(attempt=name):
                    self.assert_refused(prefix + [insert], origin=origins.get(name, ""), **values)
            self.assertEqual(self.memberships_of("ben@example.com"), [])
            # An invitation for another role, or an expired one, does not authorize it either.
            created = self.invite(client, w, role="manager").json()
            self.assert_refused([origin, insert], origin="invitation", **values)
            self.sql("UPDATE factory_invitations SET created_at = now() - interval '9 days', "
                     "expires_at = now() - interval '2 days'")
            values["role"] = UUID(w["roles"]["manager"])
            self.assert_refused([origin, insert], origin="invitation", **values)
            self.assertEqual(self.memberships_of("ben@example.com"), [])
            self.assertEqual(created["status"], "PENDING")

    def test_a_matching_open_invitation_is_all_the_trigger_needs(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            self.invite(client, w, role="manager")
            self.raw(
                ["SELECT set_config('traza.membership_origin', 'invitation', true)",
                 "INSERT INTO memberships (id, user_id, factory_id, role_id, status) "
                 "VALUES (gen_random_uuid(), :user, :factory, :role, 'ACTIVE')"],
                user=self.user_id("ben@example.com"), factory=UUID(w["factory"]),
                role=UUID(w["roles"]["manager"]),
            )
        self.assertEqual(len(self.memberships_of("ben@example.com")), 1)

    def test_the_helper_only_knows_the_two_internal_origins(self) -> None:
        with self.Session() as session:
            for bad in ("test_fixture", "", "INVITATION", "invitation; DROP"):
                with self.assertRaises(ValueError):
                    set_membership_origin(session, bad)
            set_membership_origin(session, "invitation")
            set_membership_origin(session, "factory_creation")
            session.rollback()

    def test_the_invitation_table_rejects_inconsistent_rows(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            self.invite(client, w)
            row = dict(factory=UUID(w["factory"]), role=UUID(w["roles"]["operator"]), ana=self.user_id())
            insert = ("INSERT INTO factory_invitations (factory_id, invited_email, role_id, role_name, invited_by_user_id, "
                      "status, expires_at) VALUES (:factory, :email, :role, 'Operador', :ana, :status, now() + interval '1 day')")
            for email, status, constraint in (
                ("ben@example.com", "PENDING", "uq_factory_invitations_pending"),
                ("Mixed@Example.com", "PENDING", "ck_factory_invitations_email_normalized"),
                ("  ", "PENDING", "ck_factory_invitations_email_normalized"),
                ("x@example.com", "UNKNOWN", "ck_factory_invitations_"),
                ("y@example.com", "ACCEPTED", "ck_factory_invitations_"),
                ("z@example.com", "REVOKED", "ck_factory_invitations_"),
            ):
                with self.subTest(email=email, status=status), self.assertRaisesRegex(DBAPIError, constraint):
                    self.raw([insert], email=email, status=status, **row)
            with self.assertRaisesRegex(DBAPIError, "fk_factory_invitations_inviter"):
                self.raw([insert], email="q@example.com", status="PENDING", **{**row, "ana": self.user_id("cid@example.com")})
            with self.assertRaisesRegex(DBAPIError, "fk_factory_invitations_role"):
                self.raw([insert], email="q@example.com", status="PENDING", **{**row, "role": uuid4()})

    def test_migration_0008_builds_the_same_schema_as_the_models(self) -> None:
        schema = f"traza_it_{uuid4().hex}"
        with self.admin_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        engine = create_engine(self.url, connect_args={"options": f"-csearch_path={schema}"})
        self.addCleanup(self._drop_schema, schema)
        self.addCleanup(engine.dispose)
        with engine.begin() as connection:
            self.assertEqual(
                connection.execute(text("SELECT current_database(), current_schema()")).one(),
                ("traza_test", schema),
            )
            with Operations.context(MigrationContext.configure(connection)):
                for name in REVISIONS:
                    self.load_revision(name).upgrade()

        def describe(source, name):
            with source.connect() as c:
                query = lambda sql: c.execute(text(sql), {"s": name}).all()  # noqa: E731
                constraints = query(
                    "SELECT conname, pg_get_constraintdef(k.oid) FROM pg_constraint k JOIN pg_class t ON t.oid = k.conrelid "
                    "JOIN pg_namespace n ON n.oid = t.relnamespace WHERE n.nspname = :s AND t.relname = 'factory_invitations' "
                    "AND k.contype <> 'n' ORDER BY 1")
                indexes = query("SELECT indexname, split_part(indexdef, ' USING ', 2) FROM pg_indexes "
                                "WHERE schemaname = :s AND tablename = 'factory_invitations' ORDER BY 1")
                columns = query("SELECT column_name, data_type, is_nullable, character_maximum_length FROM information_schema.columns "
                                "WHERE table_schema = :s AND table_name = 'factory_invitations' ORDER BY 1")
                triggers = query("SELECT c.relname, t.tgname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
                                 "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = :s AND NOT t.tgisinternal "
                                 "AND (c.relname = 'factory_invitations' OR t.tgname = 'traza_membership_origin') ORDER BY 1, 2")
                body = query("SELECT regexp_replace(prosrc, '\\s+', ' ', 'g') FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
                             "WHERE n.nspname = :s AND proname = 'traza_guard_membership_origin'")
            return constraints, indexes, columns, triggers, body

        migrated = describe(engine, schema)
        self.assertEqual(len(migrated[0]), 13)  # 1 PK + 7 CHECK + 5 FK
        self.assertEqual(len(migrated[4]), 1)
        # The harness drops the membership guard for fixtures; compare against a schema that keeps it.
        self.assertEqual(
            (migrated[0], migrated[1], migrated[2], migrated[4]),
            (describe(self.engine, self.schema)[0], describe(self.engine, self.schema)[1],
             describe(self.engine, self.schema)[2], describe(self.engine, self.schema)[4]),
        )
        self.assertIn(("memberships", "traza_membership_origin"), migrated[3])
        self.assertIn(("factory_invitations", "traza_000_factory_active"), migrated[3])


if __name__ == "__main__":
    unittest.main()
