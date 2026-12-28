"""Offline checks for peer normalization, pairing limits and credential scope."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("orbit_auth", ROOT / "orbit_lib" / "orbit_auth.py")
auth = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(auth)


def bearer(token):
    return {"host": "localhost:4780", "authorization": "Bearer " + token}


def cookie(token):
    return {"cookie": "orbit_session=" + token}


class AuthTests(unittest.TestCase):
    def setUp(self):
        self.auth = auth.Auth(required=True, observer_token=True, tls=True)

    def assert_error(self, status, code, operation, *args, **kwargs):
        with self.assertRaises(auth.HTTPError) as ctx:
            operation(*args, **kwargs)
        self.assertEqual((ctx.exception.status, ctx.exception.code), (status, code))

    def test_normalize_peer_and_exact_loopback_addresses(self):
        for address, normalized in (
            ("::ffff:127.0.0.1", "127.0.0.1"),
            ("::FFFF:7f00:1", "127.0.0.1"),
            ("0:0:0:0:0:0:0:1", "::1"),
            ("::ffff:192.0.2.1", "192.0.2.1"),
            ("2001:0DB8::000a", "2001:db8::a"),
            ("127.0.0.2", "127.0.0.2"),
        ):
            with self.subTest(address=address):
                self.assertEqual(auth.normalize_peer(address), normalized)
                self.assertEqual(auth.is_loopback(address), normalized in ("127.0.0.1", "::1"))
        for invalid in ("localhost", "[::1]", "127.0.0.1:80", None, 1, b"\x7f\x00\x00\x01"):
            self.assertIs(auth.normalize_peer(invalid), invalid)
            self.assertFalse(auth.is_loopback(invalid))

    def fail_pair(self, peer):
        self.assert_error(401, "auth_required", self.auth.pair, peer, "invalid")

    @patch.object(auth.time, "monotonic", return_value=0)
    def test_per_peer_window_combines_mapped_addresses_and_slides(self, clock):
        peer = "192.0.2.1"
        self.fail_pair(peer)
        clock.return_value = 10
        self.auth.pair(peer, self.auth.controller_token)
        for _ in range(4):
            self.fail_pair("::ffff:" + peer)
        self.auth.pair("192.0.2.2", self.auth.controller_token)
        clock.return_value = 59.99
        with patch.object(self.auth, "_pairing_role") as validate:
            self.assert_error(429, "rate_limited", self.auth.pair, peer, self.auth.controller_token)
            validate.assert_not_called()
        clock.return_value = 60
        self.fail_pair(peer)
        self.assert_error(429, "rate_limited", self.auth.pair, peer, "invalid")
        clock.return_value = 70
        self.auth.pair(peer, self.auth.controller_token)

    @patch.object(auth.time, "monotonic", return_value=0)
    def test_global_window_limits_rotating_peers_before_validation(self, clock):
        self.fail_pair("192.0.2.1")
        clock.return_value = 10
        for i in range(19):
            self.fail_pair(f"2001:db8::{i:x}")
        clock.return_value = 59.99
        with patch.object(self.auth, "_pairing_role") as validate:
            for peer in ("::1", "192.0.2.2", "2001:db8:1::1"):
                self.assert_error(429, "rate_limited", self.auth.pair, peer, self.auth.observer_token)
            validate.assert_not_called()
        self.assertEqual(len(self.auth._failures), 20)
        clock.return_value = 60
        self.fail_pair("::1")
        self.assert_error(429, "rate_limited", self.auth.pair, "192.0.2.2", "invalid")
        clock.return_value = 70
        self.auth.pair("192.0.2.2", self.auth.controller_token)
        self.assertEqual(set(self.auth._failures), {"::1"})

    # Raise only the global limit to exercise the independent peer storage cap.
    @patch.object(auth, "_GLOBAL_LIMIT", 2048)
    @patch.object(auth.time, "monotonic", return_value=0)
    def test_peer_storage_prunes_expired_then_evicts_oldest(self, clock):
        self.fail_pair("192.0.2.1")
        clock.return_value = 1
        self.fail_pair("192.0.2.2")
        clock.return_value = 2
        for i in range(1022):
            self.fail_pair(f"2001:db8::{i:x}")
        clock.return_value = 60
        self.fail_pair("192.0.2.3")
        self.assertEqual(len(self.auth._failures), 1024)
        self.assertNotIn("192.0.2.1", self.auth._failures)
        self.assertIn("192.0.2.2", self.auth._failures)
        self.fail_pair("192.0.2.4")
        self.assertEqual(len(self.auth._failures), 1024)
        self.assertNotIn("192.0.2.2", self.auth._failures)
        self.assertIn("192.0.2.4", self.auth._failures)
        clock.return_value = 120
        self.auth.pair("::1", self.auth.observer_token)
        self.assertFalse(self.auth._failures)
        self.assertFalse(self.auth._global_failures)

    @patch.object(auth.time, "time", return_value=100.75)
    def test_remote_session_checks_peer_and_expiry_for_cookie_and_bearer(self, clock):
        session = self.auth.pair("::ffff:192.0.2.1", self.auth.observer_token)
        self.assertEqual((session.role, session.peer, session.expires_at),
                         ("observer", "192.0.2.1", 86500))
        self.assertEqual((session.session_id, session.group_id, session.project_id), (None,) * 3)
        for headers in (cookie(session.token), bearer(session.token)):
            headers["x-forwarded-for"] = session.peer
            for peer in ("192.0.2.2", "127.0.0.1", "::1", "::ffff:127.0.0.1"):
                self.assert_error(401, "auth_required", self.auth.authenticate, peer, headers)
            for peer in ("192.0.2.1", "::ffff:c000:201"):
                self.assertIs(self.auth.authenticate(peer, headers), session)
        clock.return_value = session.expires_at
        for headers in (cookie(session.token), bearer(session.token)):
            self.assert_error(401, "auth_required", self.auth.authenticate, session.peer, headers)

    def test_ipv6_session_uses_canonical_peer(self):
        session = self.auth.pair("2001:0DB8::0001", self.auth.controller_token)
        self.assertEqual(session.peer, "2001:db8::1")
        headers = cookie(session.token)
        self.assertIs(self.auth.authenticate("2001:db8::1", headers), session)
        self.assert_error(401, "auth_required", self.auth.authenticate, "2001:db8::2", headers)

    def test_loopback_sessions_are_unbound_across_address_families(self):
        peers = ("127.0.0.1", "::1", "::ffff:127.0.0.1")
        for peer in peers:
            session = self.auth.pair(peer, self.auth.controller_token)
            self.assertIsNone(session.peer)
            for other in peers:
                for headers in (cookie(session.token), bearer(session.token)):
                    self.assertIs(self.auth.authenticate(other, headers), session)

    def test_revoke_all_sessions_preserves_worker_local_and_pairing_tokens(self):
        local = self.auth.local_token
        worker = self.auth.issue_worker_token(7, 2, 3)
        sessions = {self.auth.pair("::1", self.auth.controller_token),
                    self.auth.pair("192.0.2.1", self.auth.observer_token)}
        self.assertEqual(self.auth.revoke_all_sessions(), sessions)
        self.assertEqual(self.auth.revoke_all_sessions(), set())
        for session in sessions:
            for headers in (cookie(session.token), bearer(session.token)):
                self.assert_error(401, "auth_required", self.auth.authenticate,
                                  session.peer or "::1", headers)
        self.assertEqual(self.auth.authenticate("::1", bearer(worker)).role, "worker")
        self.assertEqual(self.auth.authenticate("::ffff:127.0.0.1", bearer(local)).role, "controller")
        self.assert_error(401, "auth_required", self.auth.authenticate, "192.0.2.1", bearer(local))
        self.auth.pair("::1", self.auth.controller_token)

    def test_worker_bearer_precedes_implicit_controller_and_is_loopback_only(self):
        for required in (False, True):
            with self.subTest(required=required):
                server = auth.Auth(required=required, observer_token=False, tls=False)
                token = server.issue_worker_token(7, 2, 3)
                headers = bearer(token)
                if required:
                    headers.update(cookie(server.pair("::1", server.controller_token).token))
                for peer in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
                    worker = server.authenticate(peer, headers)
                    self.assertEqual(worker.role, "worker")
                    self.assertTrue(worker.token == token)
                    self.assertIsNone(worker.expires_at)
                    self.assertIsNone(worker.peer)
                    self.assertEqual((worker.session_id, worker.group_id, worker.project_id), (7, 2, 3))
                headers["x-forwarded-for"] = "127.0.0.1"
                for peer in ("192.0.2.1", "::ffff:192.0.2.1", "2001:db8::1"):
                    self.assert_error(401, "auth_required", server.authenticate, peer, headers)
                self.assertTrue(server.revoke_worker_token(7))
                self.assert_error(401, "auth_required", server.authenticate, "::1", headers)

    def test_implicit_controller_still_requires_loopback_host_and_peer(self):
        server = auth.Auth(required=False, observer_token=False, tls=False)
        headers = {"host": "localhost:4780"}
        controller = server.authenticate("::ffff:127.0.0.1", headers)
        self.assertEqual(controller.role, "controller")
        self.assertIsNone(controller.expires_at)
        self.assert_error(401, "auth_required", server.authenticate, "192.0.2.1", headers)
        self.assert_error(403, "forbidden", server.authenticate, "::1", {"host": "example.invalid"})

    def test_worker_token_rotation_and_revocation_are_session_scoped(self):
        session = self.auth.pair("::1", self.auth.observer_token)
        old = self.auth.issue_worker_token(7, 2, 3)
        other = self.auth.issue_worker_token(8, 2, 3)
        new = self.auth.issue_worker_token(7, None, None)
        self.assertTrue(old != new)
        self.assert_error(401, "auth_required", self.auth.authenticate, "::1", bearer(old))
        worker = self.auth.authenticate("::1", bearer(new))
        self.assertEqual((worker.session_id, worker.group_id, worker.project_id), (7, None, None))
        self.assert_error(401, "auth_required", self.auth.authenticate, "::1", cookie(new))
        self.assert_error(401, "auth_required", self.auth.pair, "::1", new)
        self.assertTrue(self.auth.revoke_worker_token(7))
        self.assertFalse(self.auth.revoke_worker_token(7))
        self.assert_error(401, "auth_required", self.auth.authenticate, "::1", bearer(new))
        self.assertEqual(self.auth.authenticate("::1", bearer(other)).session_id, 8)
        last = self.auth.issue_worker_token(9, 2, 3)
        self.assertEqual(self.auth.revoke_all_worker_tokens(), 2)
        self.assertEqual(self.auth.revoke_all_worker_tokens(), 0)
        for token in (other, last):
            self.assert_error(401, "auth_required", self.auth.authenticate, "::1", bearer(token))
        self.assertIs(self.auth.authenticate("::1", cookie(session.token)), session)

    def test_loopback_session_rejected_from_non_loopback_peers(self):
        for origin_peer in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
            with self.subTest(origin_peer=origin_peer):
                session = self.auth.pair(origin_peer, self.auth.controller_token)
                self.assertIsNone(session.peer)
                for peer in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
                    self.assertIs(self.auth.authenticate(peer, cookie(session.token)), session)
                for peer in ("192.0.2.1", "::ffff:192.0.2.1", "2001:db8::1"):
                    self.assert_error(401, "auth_required", self.auth.authenticate, peer, cookie(session.token))
                    self.assert_error(401, "auth_required", self.auth.authenticate, peer, bearer(session.token))

    def test_authorization_requires_controller_for_mutations_and_host_operations(self):
        peer = "::ffff:127.0.0.1"
        controller = auth.Identity("controller")
        self.auth.authorize(controller, peer, mutation=True, host_only=True)
        self.assert_error(403, "loopback_only", self.auth.authorize, controller,
                          "::ffff:192.0.2.1", mutation=False, host_only=True)
        for role in ("observer", "worker"):
            identity = auth.Identity(role)
            self.auth.authorize(identity, peer, mutation=False, host_only=False)
            for mutation, host_only in ((True, False), (False, True), (True, True)):
                self.assert_error(403, "forbidden", self.auth.authorize, identity, peer,
                                  mutation=mutation, host_only=host_only)


if __name__ == "__main__":
    unittest.main()
