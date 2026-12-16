"""Offline unit tests for multi-user auth, sessions, CSRF, and secret vault."""

from __future__ import annotations

import base64
import contextlib
import copy
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import auth
import config
import storage

_PRODUCTION_PBKDF2_ITERATIONS = auth.PBKDF2_ITERATIONS
_PRODUCTION_VAULT_ITERATIONS = auth._VAULT_ITERATIONS
_TEST_ITERATIONS = 10_000

_AUTH_ENV_KEYS = (
    "NEWS_DIR",
    "MARROW_SECRET_KEY",
    "BOOTSTRAP_ADMIN_USER",
    "BOOTSTRAP_ADMIN_PASSWORD",
    "ABS_ALLOW_SHARED_DEFAULT_TOKEN",
    "ABS_TOKEN",
)


class _AuthTestCase(unittest.TestCase):
    def setUp(self):
        self._saved_env = dict(os.environ)
        self._tmp = tempfile.TemporaryDirectory(prefix="dailymarrow-auth-test-")
        self.news_dir = Path(self._tmp.name)

        # Remove auth/ABS-related variables so the host environment cannot leak
        # into tests, then point config at a fresh throwaway NEWS_DIR.
        for key in list(os.environ):
            if key in _AUTH_ENV_KEYS or key.startswith("ABS_TOKEN_"):
                os.environ.pop(key, None)
        os.environ["NEWS_DIR"] = str(self.news_dir)
        config.reload()
        self._saved_pbkdf2 = auth.PBKDF2_ITERATIONS
        self._saved_vault = auth._VAULT_ITERATIONS
        auth.PBKDF2_ITERATIONS = _TEST_ITERATIONS
        auth._VAULT_ITERATIONS = _TEST_ITERATIONS

    def tearDown(self):
        auth.PBKDF2_ITERATIONS = self._saved_pbkdf2
        auth._VAULT_ITERATIONS = self._saved_vault
        os.environ.clear()
        os.environ.update(self._saved_env)
        config.reload()
        self._tmp.cleanup()

    def enable_vault(self, key: str = "unit-test-vault-key") -> None:
        os.environ["MARROW_SECRET_KEY"] = key
        config.reload()

    def set_env(self, name: str, value: str) -> None:
        os.environ[name] = value

    def _users_file_text(self) -> str:
        return storage.users_db_path().read_text(encoding="utf-8")

    def _raw_users(self) -> dict:
        data = storage.read_json(storage.users_db_path(), {"users": {}})
        assert isinstance(data, dict)
        return data


class ProductionConstantsTest(unittest.TestCase):
    def test_production_iteration_counts(self):
        self.assertEqual(_PRODUCTION_PBKDF2_ITERATIONS, 600_000)
        self.assertEqual(_PRODUCTION_VAULT_ITERATIONS, 200_000)


class UsersTest(_AuthTestCase):
    def test_create_user_creates_salted_pbkdf2_hash(self):
        uid = auth.create_user("alice", "correct horse battery staple")
        self.assertEqual(uid, "alice")
        self.assertTrue(storage.user_dir("alice").is_dir())

        raw = self._raw_users()
        record = raw["users"]["alice"]
        self.assertEqual(record["username"], "alice")
        self.assertEqual(record["role"], "user")
        self.assertIn("created_at", record)

        encoded = record["password_hash"]
        algo, iterations, salt_b64, hash_b64 = encoded.split("$")
        self.assertEqual(algo, "pbkdf2_sha256")
        self.assertEqual(iterations, str(auth.PBKDF2_ITERATIONS))
        self.assertEqual(len(base64.b64decode(salt_b64)), 16)
        self.assertEqual(len(base64.b64decode(hash_b64)), 32)
        self.assertNotIn("correct horse battery staple", self._users_file_text())

        # Same password for another account must use a distinct random salt.
        auth.create_user("bob", "correct horse battery staple")
        raw2 = self._raw_users()
        alice_hash = raw2["users"]["alice"]["password_hash"]
        bob_hash = raw2["users"]["bob"]["password_hash"]
        self.assertNotEqual(alice_hash, bob_hash)
        self.assertNotEqual(alice_hash.split("$")[2], bob_hash.split("$")[2])

    def test_verify_user_accepts_correct_and_rejects_wrong(self):
        auth.create_user("alice", "s3cret-pass", role="admin")

        verified = auth.verify_user("alice", "s3cret-pass")
        self.assertIsNotNone(verified)
        assert verified is not None
        self.assertEqual(verified["user_id"], "alice")
        self.assertEqual(verified["username"], "alice")
        self.assertEqual(verified["role"], "admin")
        self.assertNotIn("password_hash", verified)

        # Username lookup is case-insensitive.
        verified_upper = auth.verify_user("ALICE", "s3cret-pass")
        self.assertIsNotNone(verified_upper)
        assert verified_upper is not None
        self.assertEqual(verified_upper["user_id"], "alice")
        self.assertIsNone(auth.verify_user("alice", "wrong"))
        self.assertIsNone(auth.verify_user("nobody", "s3cret-pass"))
        self.assertIsNone(auth.verify_user("alice", ""))

    def test_create_user_rejects_duplicates_and_invalid_input(self):
        auth.create_user("alice", "password1")
        for duplicate in ("alice", "ALICE", " alice "):
            with self.assertRaises(ValueError):
                auth.create_user(duplicate, "password2")

        for username in ("", "bad name", "a" * 65, "../escape"):
            with self.assertRaises(ValueError, msg=username):
                auth.create_user(username, "password1")

        with self.assertRaises(ValueError):
            auth.create_user("bob", "")
        with self.assertRaises(ValueError):
            auth.create_user("bob", "password", role="root")

    def test_unknown_user_verification_performs_dummy_hash_check(self):
        from unittest import mock

        with mock.patch.object(auth, "verify_password", wraps=auth.verify_password) as vp:
            self.assertIsNone(auth.verify_user("nobody", "some-password"))
        self.assertEqual(vp.call_count, 1)
        encoded = vp.call_args[0][1]
        self.assertTrue(str(encoded).startswith("pbkdf2_sha256$"))
        self.assertEqual(vp.call_args[0][0], "some-password")

    def test_password_minimum_enforced_in_service_layer(self):
        with self.assertRaises(ValueError):
            auth.create_user("shorty", "short")
        self.assertIsNone(auth.verify_user("shorty", "short"))

        auth.create_user("alice", "alice-password")
        with self.assertRaises(ValueError):
            auth.set_password("alice", "short")
        self.assertIsNotNone(auth.verify_user("alice", "alice-password"))

    def test_create_user_rejects_dot_usernames_without_mutating_store(self):
        for username in (".", ".."):
            with self.subTest(username=username), self.assertRaises(ValueError):
                auth.create_user(username, "password1")
        self.assertEqual(auth.list_users(), [])
        self.assertFalse(storage.users_db_path().exists())

    def test_roles_list_users_and_no_password_hash_leakage(self):
        auth.create_user("admin1", "admin-password", role="admin")
        auth.create_user("reader", "reader-password", role="user")

        users = auth.list_users()
        self.assertEqual([u["username"] for u in users], ["admin1", "reader"])
        roles = {u["username"]: u["role"] for u in users}
        self.assertEqual(roles, {"admin1": "admin", "reader": "user"})
        for user in users:
            self.assertEqual(
                set(user),
                {"user_id", "username", "role", "created_at"},
            )
            self.assertNotIn("password_hash", user)
            self.assertNotIn("password", user)
        self.assertNotIn("pbkdf2_sha256", json.dumps(users))
        admin1 = auth.get_user("admin1")
        self.assertIsNotNone(admin1)
        assert admin1 is not None
        self.assertEqual(admin1["role"], "admin")
        self.assertNotIn("password_hash", admin1)
        self.assertIsNone(auth.get_user("missing"))

        self.assertTrue(auth.set_role("reader", "admin"))
        promoted = auth.get_user("reader")
        self.assertIsNotNone(promoted)
        assert promoted is not None
        self.assertEqual(promoted["role"], "admin")
        self.assertFalse(auth.set_role("missing", "admin"))
        with self.assertRaises(ValueError):
            auth.set_role("reader", "superuser")

    def test_set_password_changes_credentials(self):
        auth.create_user("alice", "old-password")
        old_hash = self._raw_users()["users"]["alice"]["password_hash"]

        self.assertTrue(auth.set_password("alice", "new-password"))
        new_hash = self._raw_users()["users"]["alice"]["password_hash"]
        self.assertNotEqual(old_hash, new_hash)
        self.assertIsNone(auth.verify_user("alice", "old-password"))
        self.assertIsNotNone(auth.verify_user("alice", "new-password"))
        self.assertFalse(auth.set_password("missing", "new-password"))
        with self.assertRaises(ValueError):
            auth.set_password("alice", "")

    def test_delete_user_and_last_admin_protection(self):
        auth.create_user("admin1", "admin-pass", role="admin")
        with self.assertRaises(ValueError):
            auth.delete_user("admin1")
        self.assertIsNotNone(auth.get_user("admin1"))

        auth.create_user("reader", "reader-pass", role="user")
        self.assertTrue(storage.user_dir("reader").is_dir())
        self.assertTrue(auth.delete_user("reader"))
        self.assertIsNone(auth.get_user("reader"))
        self.assertFalse(storage.user_dir("reader").exists())
        self.assertIsNone(auth.verify_user("reader", "reader-pass"))
        self.assertFalse(auth.delete_user("reader"))

        # With a second admin present the first admin can be deleted, but the
        # remaining admin is still protected.
        auth.create_user("admin2", "admin-pass", role="admin")
        self.assertTrue(auth.delete_user("admin1"))
        self.assertIsNone(auth.get_user("admin1"))
        with self.assertRaises(ValueError):
            auth.delete_user("admin2")
        self.assertIsNotNone(auth.get_user("admin2"))


class SessionCsrfTest(_AuthTestCase):
    def test_session_roundtrip_and_csrf(self):
        auth.create_user("alice", "alice-password", role="admin")
        token = auth.create_session("alice", "admin", ttl=3600)
        self.assertIn(".", token)

        session = auth.verify_session(token)
        self.assertIsNotNone(session)
        assert session is not None
        expected_keys = {"uid", "user_id", "role", "iat", "exp", "csrf"}
        self.assertTrue(expected_keys.issubset(session))
        self.assertEqual(session["uid"], "alice")
        self.assertEqual(session["user_id"], "alice")
        self.assertEqual(session["role"], "admin")
        self.assertIsInstance(session["iat"], int)
        self.assertIsInstance(session["exp"], int)
        self.assertEqual(session["exp"] - session["iat"], 3600)
        self.assertTrue(session["csrf"])

        self.assertTrue(auth.verify_csrf(session, session["csrf"]))
        self.assertFalse(auth.verify_csrf(session, "wrong-token"))
        self.assertFalse(auth.verify_csrf(session, ""))
        self.assertFalse(auth.verify_csrf(None, session["csrf"]))
        self.assertFalse(auth.verify_csrf({}, session["csrf"]))
        self.assertFalse(auth.verify_csrf({"csrf": ""}, ""))

    def test_session_tampering_is_rejected(self):
        auth.create_user("alice", "alice-password")
        token = auth.create_session("alice", "user", ttl=3600)
        body, sig = token.split(".", 1)

        # Payload tamper without touching the signature.
        replacement = "A" if body[-1] != "A" else "B"
        tampered_body = body[:-1] + replacement
        self.assertIsNone(auth.verify_session(f"{tampered_body}.{sig}"))

        # Signature tamper (change a middle character so unused base64 padding
        # bits at the end cannot hide the mutation).
        idx = len(sig) // 2
        replacement_sig = "A" if sig[idx] != "A" else "B"
        tampered_sig = sig[:idx] + replacement_sig + sig[idx + 1:]
        self.assertIsNone(auth.verify_session(f"{body}.{tampered_sig}"))

        # Forged payload with a different role/admin claim and original sig.
        payload = json.loads(auth._b64d(body).decode("utf-8"))
        payload["role"] = "admin"
        payload["uid"] = "alice"
        forged_body = auth._b64e(
            json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        )
        self.assertIsNone(auth.verify_session(f"{forged_body}.{sig}"))

        for bad in ("", "no-dot", ".", "abc.", ".abc", "a.b.c", "!!!.???"):
            self.assertIsNone(auth.verify_session(bad), bad)

    def test_expired_and_deleted_user_sessions_rejected(self):
        auth.create_user("alice", "alice-password")
        expired = auth.create_session("alice", "user", ttl=-10)
        self.assertIsNone(auth.verify_session(expired))
        zero_ttl = auth.create_session("alice", "user", ttl=0)
        self.assertIsNone(auth.verify_session(zero_ttl))

        auth.create_user("bob", "bob-password")
        bob_token = auth.create_session("bob", "user", ttl=3600)
        self.assertIsNotNone(auth.verify_session(bob_token))
        auth.delete_user("bob")
        self.assertIsNone(auth.verify_session(bob_token))

    def test_session_secret_disk_rotation_invalidates_cache(self):
        first = auth.get_session_secret()
        key_path = auth._session_key_path()
        self.assertTrue(key_path.is_file())
        rotated = "rotated-session-secret-0123456789abcdef\n"
        storage.atomic_write_text(key_path, rotated)
        second = auth.get_session_secret()
        self.assertNotEqual(first, second)
        self.assertEqual(second, rotated.strip().encode("utf-8"))

    def test_session_secret_rotation_invalidates_old_cookie(self):
        auth.create_user("alice", "alice-password")
        old_token = auth.create_session("alice", "user", ttl=3600)
        self.assertIsNotNone(auth.verify_session(old_token))
        self.enable_vault("rotated-secret-key")
        self.assertIsNone(auth.verify_session(old_token))


class SessionInvalidationTests(_AuthTestCase):
    def test_password_and_role_change_invalidate_sessions(self):
        auth.create_user("alice", "password-one")
        token = auth.create_session("alice", "user", ttl=3600)
        self.assertIsNotNone(auth.verify_session(token))
        auth.set_password("alice", "password-two")
        self.assertIsNone(auth.verify_session(token))
        fresh = auth.create_session("alice", "user", ttl=3600)
        self.assertIsNotNone(auth.verify_session(fresh))
        raw = storage.read_json(storage.users_db_path(), {})
        self.assertIn("tokens_valid_after", raw["users"]["alice"])

        auth.set_role("alice", "admin")
        self.assertIsNone(auth.verify_session(fresh))
        newest = auth.create_session("alice", "admin", ttl=3600)
        session = auth.verify_session(newest)
        self.assertIsNotNone(session)
        assert session is not None
        self.assertEqual(session["role"], "admin")

    def test_delete_user_strips_or_removes_pending_tasks(self):
        auth.create_user("admin", "admin-password", role="admin")
        auth.create_user("reader", "reader-password", role="user")
        shared_id = storage.enqueue_task(
            {
                "type": "article_extract",
                "payload": {
                    "url": "https://example.com/shared",
                    "user_ids": ["reader", "admin"],
                },
                "user_ids": ["reader", "admin"],
            }
        )
        solo_id = storage.enqueue_task(
            {
                "type": "article_extract",
                "payload": {
                    "url": "https://example.com/solo",
                    "user_ids": ["reader"],
                },
                "user_ids": ["reader"],
            }
        )
        self.assertTrue(auth.delete_user("reader"))
        shared = storage.get_task(shared_id) or {}
        self.assertEqual(shared.get("user_ids"), ["admin"])
        self.assertEqual(shared.get("payload", {}).get("user_ids"), ["admin"])
        self.assertIsNone(storage.get_task(solo_id))


class CliTest(_AuthTestCase):
    def run_cli(self, argv):
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = auth._main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_cli_create_list_reset_role_delete(self):
        rc, out, _ = self.run_cli(
            ["create-user", "alice", "--password", "first-password"]
        )
        self.assertEqual(rc, 0)
        self.assertIn("created alice (user)", out)
        self.assertEqual((auth.get_user("alice") or {}).get("role"), "user")
        self.assertIsNotNone(auth.verify_user("alice", "first-password"))

        rc, out, _ = self.run_cli(
            ["create-user", "boss", "--password", "boss-password", "--admin"]
        )
        self.assertEqual(rc, 0)
        self.assertIn("created boss (admin)", out)
        self.assertEqual((auth.get_user("boss") or {}).get("role"), "admin")

        rc, out, _ = self.run_cli(["list-users"])
        self.assertEqual(rc, 0)
        rows = [line.split("\t") for line in out.strip().splitlines()]
        self.assertEqual(
            [(row[0], row[1]) for row in rows],
            [("alice", "user"), ("boss", "admin")],
        )

        rc, out, _ = self.run_cli(
            ["reset-password", "alice", "--password", "second-password"]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out.strip(), "updated")
        self.assertIsNone(auth.verify_user("alice", "first-password"))
        self.assertIsNotNone(auth.verify_user("alice", "second-password"))

        rc, out, _ = self.run_cli(["set-role", "alice", "admin"])
        self.assertEqual(rc, 0)
        self.assertEqual(out.strip(), "updated")
        self.assertEqual((auth.get_user("alice") or {}).get("role"), "admin")

        rc, out, _ = self.run_cli(["delete-user", "alice"])
        self.assertEqual(rc, 0)
        self.assertEqual(out.strip(), "deleted")
        self.assertIsNone(auth.get_user("alice"))

        rc, out, _ = self.run_cli(["delete-user", "nobody"])
        self.assertEqual(rc, 0)
        self.assertEqual(out.strip(), "not found")
        rc, out, _ = self.run_cli(
            ["reset-password", "nobody", "--password", "x-password"]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out.strip(), "not found")
        rc, out, _ = self.run_cli(["set-role", "nobody", "user"])
        self.assertEqual(rc, 0)
        self.assertEqual(out.strip(), "not found")


class SecretVaultTest(_AuthTestCase):
    def test_vault_disabled_without_secret_key(self):
        auth.create_user("alice", "alice-password")
        self.assertFalse(auth.secrets_vault_enabled())
        with self.assertRaises(RuntimeError):
            auth.save_user_secret("alice", "abs-token")
        with self.assertRaises(RuntimeError):
            auth.save_user_secrets("alice", {"abs_token": "abs-token"})
        self.assertIsNone(auth.load_user_secret("alice"))
        self.assertFalse(auth.has_user_secret("alice"))
        self.assertFalse(auth.delete_user_secret("alice"))

    def test_vault_rejects_bad_kdf_and_iteration_counts(self):
        blob = auth.encrypt_vault({"abs_token": "secret"}, "test-key")
        self.assertEqual(
            auth.decrypt_vault(blob, "test-key"), {"abs_token": "secret"}
        )
        for mutate in (
            lambda b: b.update(kdf="scrypt"),
            lambda b: b.update(iterations=9_999),
            lambda b: b.update(iterations=10_000_001),
            lambda b: b.pop("kdf"),
        ):
            bad = copy.deepcopy(blob)
            mutate(bad)
            with self.assertRaises(ValueError):
                auth.decrypt_vault(bad, "test-key")

    def test_vault_roundtrip_delete_and_file_permissions(self):
        auth.create_user("alice", "alice-password")
        self.enable_vault("vault-test-key")
        self.assertTrue(auth.secrets_vault_enabled())

        vault_value = "abs-secret-value-XYZ123"
        auth.save_user_secret("alice", vault_value)
        self.assertEqual(auth.load_user_secret("alice"), vault_value)
        self.assertTrue(auth.has_user_secret("alice"))

        path = storage.user_secrets_path("alice")
        self.assertTrue(path.is_file())
        raw = path.read_text(encoding="utf-8")
        self.assertNotIn(vault_value, raw)
        self.assertNotIn("abs_secret_value", raw)
        blob = json.loads(raw)
        self.assertEqual(blob["v"], 1)
        for field in ("salt", "nonce", "ciphertext", "tag"):
            self.assertIn(field, blob)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

        auth.save_user_secret("alice", "replacement-token")
        self.assertEqual(auth.load_user_secret("alice"), "replacement-token")
        self.assertNotIn("replacement-token", path.read_text(encoding="utf-8"))

        self.assertTrue(auth.delete_user_secret("alice"))
        self.assertIsNone(auth.load_user_secret("alice"))
        self.assertFalse(auth.has_user_secret("alice"))
        self.assertFalse(path.exists())
        self.assertFalse(auth.delete_user_secret("alice"))

    def test_vault_tampering_fails_gracefully(self):
        auth.create_user("alice", "alice-password")
        self.enable_vault("vault-test-key")
        auth.save_user_secret("alice", "abs-token-to-protect")
        path = storage.user_secrets_path("alice")
        original = json.loads(path.read_text(encoding="utf-8"))

        def mutate_b64(value: str) -> str:
            raw = bytearray(base64.b64decode(value))
            raw[0] ^= 0x01
            return base64.b64encode(bytes(raw)).decode("ascii")

        for field in ("ciphertext", "tag", "salt", "nonce"):
            with self.subTest(field=field):
                tampered = copy.deepcopy(original)
                tampered[field] = mutate_b64(tampered[field])
                storage.atomic_write_json(path, tampered)
                self.assertIsNone(auth.load_user_secret("alice"))
                self.assertFalse(auth.has_user_secret("alice"))

        # Wrong key must also fail authentication instead of returning garbage.
        storage.atomic_write_json(path, original)
        self.enable_vault("different-vault-key")
        self.assertIsNone(auth.load_user_secret("alice"))

        # Malformed / incomplete blobs degrade to no secret.
        for bad_blob in ({"v": 1}, [], {"v": 2, "salt": "x"}, "not-a-dict"):
            with self.subTest(blob=bad_blob):
                storage.atomic_write_json(path, bad_blob)
                self.assertIsNone(auth.load_user_secret("alice"))


class AbsTokenResolutionTest(_AuthTestCase):
    def test_resolve_precedence_and_settings_never_contain_secret(self):
        self.enable_vault("vault-key")
        uid = auth.create_user("alice", "alice-password", role="admin")
        settings = {
            "abs_url": "http://abs.local:80",
            "abs_token_env": "ABS_TOKEN_CUSTOM",
            "feeds": ["https://example.com/feed.xml"],
        }
        storage.save_user_settings(uid, settings)
        auth.save_user_secret(uid, "vault-token")

        # No env vars: vault is used.
        self.assertEqual(auth.resolve_user_abs_token(uid), "vault-token")

        # ABS_TOKEN_<USERNAME> beats the vault.
        self.set_env("ABS_TOKEN_ALICE", "user-env-token")
        self.assertEqual(auth.resolve_user_abs_token(uid), "user-env-token")

        # Valid settings.abs_token_env beats ABS_TOKEN_<USERNAME>.
        self.set_env("ABS_TOKEN_CUSTOM", "custom-env-token")
        self.assertEqual(auth.resolve_user_abs_token(uid), "custom-env-token")

        # Invalid env var names in settings are ignored (and still fall back).
        os.environ.pop("ABS_TOKEN_CUSTOM", None)
        for invalid_name in (
            "ABS_TOKEN_BAD-DASH",
            "MY_TOKEN",
            "PATH",
            "ABS_TOKEN_lower",
        ):
            with self.subTest(invalid_env_name=invalid_name):
                bad_settings = dict(settings, abs_token_env=invalid_name)
                storage.save_user_settings(uid, bad_settings)
                if invalid_name not in ("PATH", "MY_TOKEN"):
                    os.environ[invalid_name] = "should-be-ignored"
                try:
                    self.assertEqual(auth.resolve_user_abs_token(uid), "user-env-token")
                finally:
                    os.environ.pop(invalid_name, None)

        # Valid env name whose environment variable is unset falls through.
        storage.save_user_settings(uid, settings)
        self.assertEqual(auth.resolve_user_abs_token(uid), "user-env-token")

        # Removing the username env var falls back to the encrypted vault.
        os.environ.pop("ABS_TOKEN_ALICE", None)
        self.assertEqual(auth.resolve_user_abs_token(uid), "vault-token")

        # Global ABS_TOKEN is ignored unless the shared-default flag is true,
        # and even then the vault still has higher precedence.
        self.set_env("ABS_TOKEN", "global-token")
        config.reload()
        self.assertEqual(auth.resolve_user_abs_token(uid), "vault-token")
        self.set_env("ABS_ALLOW_SHARED_DEFAULT_TOKEN", "true")
        config.reload()
        self.assertEqual(auth.resolve_user_abs_token(uid), "vault-token")

        auth.delete_user_secret(uid)
        self.assertEqual(auth.resolve_user_abs_token(uid), "global-token")
        self.set_env("ABS_ALLOW_SHARED_DEFAULT_TOKEN", "false")
        config.reload()
        self.assertIsNone(auth.resolve_user_abs_token(uid))

        # Settings file and explicit settings dict never contain or gain tokens.
        stored = storage.load_user_settings(uid)
        raw = storage.user_settings_path(uid).read_text(encoding="utf-8")
        self.assertEqual(stored, settings)
        self.assertNotIn("abs_token", stored)
        for secret_value in (
            "vault-token",
            "user-env-token",
            "custom-env-token",
            "global-token",
        ):
            self.assertNotIn(secret_value, raw)
        self.assertEqual(auth.resolve_user_abs_token(uid, dict(settings)), None)
        self.assertEqual(stored, settings)

    def test_non_admin_cannot_reference_another_accounts_token_env(self):
        uid = auth.create_user("bob", "bob-password", role="user")
        self.set_env("ABS_TOKEN_ADMIN", "admin-secret-token")
        storage.save_user_settings(uid, {"abs_token_env": "ABS_TOKEN_ADMIN"})
        self.assertFalse(auth.abs_token_env_allowed(uid, "ABS_TOKEN_ADMIN"))
        self.assertTrue(auth.abs_token_env_allowed(uid, "ABS_TOKEN_BOB"))
        self.assertIsNone(auth.resolve_user_abs_token(uid))
        self.assertFalse(auth.has_abs_token_configured(uid))

        # The account's own conventional variable still works.
        self.set_env("ABS_TOKEN_BOB", "bob-secret-token")
        self.assertEqual(auth.resolve_user_abs_token(uid), "bob-secret-token")
        self.assertTrue(auth.has_abs_token_configured(uid))

    def test_username_env_var_normalization(self):
        uid = auth.create_user("alice.smith-1", "alice-password")
        self.set_env("ABS_TOKEN_ALICE_SMITH_1", "punctuated-user-token")
        self.assertEqual(auth.resolve_user_abs_token(uid), "punctuated-user-token")


class BootstrapTest(_AuthTestCase):
    def test_bootstrap_creates_admin_only_once(self):
        self.set_env("BOOTSTRAP_ADMIN_USER", "boss")
        self.set_env("BOOTSTRAP_ADMIN_PASSWORD", "bootstrap-password")
        config.reload()

        created = auth.ensure_bootstrap_admin()
        self.assertEqual(created, "boss")
        user = auth.get_user("boss")
        self.assertIsNotNone(user)
        assert user is not None
        self.assertEqual(user["role"], "admin")
        self.assertIsNotNone(auth.verify_user("boss", "bootstrap-password"))
        first_hash = self._raw_users()["users"]["boss"]["password_hash"]

        # A second call must not create, reset, or duplicate anything.
        self.assertIsNone(auth.ensure_bootstrap_admin())
        self.assertEqual(len(auth.list_users()), 1)
        self.assertEqual(
            self._raw_users()["users"]["boss"]["password_hash"], first_hash
        )

    def test_bootstrap_without_password_logs_and_returns_none(self):
        self.set_env("BOOTSTRAP_ADMIN_USER", "boss")
        os.environ.pop("BOOTSTRAP_ADMIN_PASSWORD", None)
        config.reload()
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            created = auth.ensure_bootstrap_admin()
        self.assertIsNone(created)
        self.assertIn("BOOTSTRAP_ADMIN_PASSWORD", stderr.getvalue())
        self.assertEqual(auth.list_users(), [])
        self.assertFalse(storage.users_db_path().exists())

    def test_bootstrap_short_password_and_existing_users(self):
        self.set_env("BOOTSTRAP_ADMIN_USER", "boss")
        self.set_env("BOOTSTRAP_ADMIN_PASSWORD", "short")
        config.reload()
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertIsNone(auth.ensure_bootstrap_admin())
        self.assertIn("at least 8", stderr.getvalue())
        self.assertEqual(auth.list_users(), [])

        # Existing accounts (even non-admin) prevent bootstrap creation.
        auth.create_user("alice", "alice-password", role="user")
        self.set_env("BOOTSTRAP_ADMIN_PASSWORD", "bootstrap-password")
        config.reload()
        self.assertIsNone(auth.ensure_bootstrap_admin())
        self.assertEqual([u["username"] for u in auth.list_users()], ["alice"])


class BootstrapValidationTest(_AuthTestCase):
    def test_bootstrap_rejects_dot_usernames_before_writing(self):
        for username in (".", ".."):
            with self.subTest(username=username):
                self.set_env("BOOTSTRAP_ADMIN_USER", username)
                self.set_env("BOOTSTRAP_ADMIN_PASSWORD", "bootstrap-password")
                config.reload()
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    self.assertIsNone(auth.ensure_bootstrap_admin())
                self.assertEqual(auth.list_users(), [])
                self.assertFalse(storage.users_db_path().exists())


class InsecureDefaultsWarningTest(_AuthTestCase):
    def test_placeholder_secrets_emit_stderr_warnings(self):
        self.set_env("MARROW_SECRET_KEY", "change-me-to-a-long-random-string")
        self.set_env("BOOTSTRAP_ADMIN_PASSWORD", "change-me-at-least-8-chars")
        config.reload()
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            warnings = auth.warn_insecure_defaults()
        self.assertEqual(len(warnings), 2)
        text = stderr.getvalue()
        self.assertIn("MARROW_SECRET_KEY", text)
        self.assertIn("BOOTSTRAP_ADMIN_PASSWORD", text)

        self.set_env("MARROW_SECRET_KEY", "unique-random-secret")
        self.set_env("BOOTSTRAP_ADMIN_PASSWORD", "unique-admin-password")
        config.reload()
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertEqual(auth.warn_insecure_defaults(), [])
        self.assertEqual(stderr.getvalue(), "")


class SessionManagementTests(_AuthTestCase):
    def test_logout_revocation_persists_across_process_cache_reset(self):
        auth.create_user("alice", "alice-password")
        token = auth.create_session("alice", "user", ttl=3600)
        session = auth.verify_session(token)
        self.assertIsNotNone(session)
        assert session is not None
        self.assertTrue(auth.revoke_session("alice", session["sid"]))
        self.assertFalse(auth.revoke_session("alice", session["sid"]))

        # Simulate a fresh process: drop every in-memory cache and re-verify.
        auth._invalidate_users_cache()
        auth._invalidate_sessions_cache()
        auth._SESSION_SECRET_CACHE = None
        self.assertIsNone(auth.verify_session(token))

        path = auth._sessions_path()
        self.assertTrue(path.is_file())
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_list_and_revoke_individual_sessions(self):
        auth.create_user("alice", "alice-password")
        first = auth.create_session("alice", "user", ttl=3600, ip="1.2.3.4", user_agent="Browser A")
        second = auth.create_session("alice", "user", ttl=3600, ip="5.6.7.8", user_agent="Browser B")
        first_sid = auth.verify_session(first)["sid"]
        second_sid = auth.verify_session(second)["sid"]
        listed = auth.list_sessions("alice", first_sid)
        self.assertEqual(len(listed), 2)
        self.assertEqual(sum(1 for item in listed if item["current"]), 1)
        self.assertTrue(any(item["ip"] == "5.6.7.8" for item in listed))
        self.assertFalse(any("csrf" in item for item in listed))
        self.assertTrue(auth.revoke_session("alice", second_sid))
        self.assertIsNotNone(auth.verify_session(first))
        self.assertIsNone(auth.verify_session(second))

    def test_revoke_all_sessions_invalidates_old_tokens_but_allows_new_login(self):
        auth.create_user("alice", "alice-password")
        first = auth.create_session("alice", "user", ttl=3600)
        second = auth.create_session("alice", "user", ttl=3600)
        result = auth.revoke_all_sessions("alice")
        self.assertTrue(result["ok"])
        self.assertEqual(result["revoked"], 2)
        self.assertIsNone(auth.verify_session(first))
        self.assertIsNone(auth.verify_session(second))
        self.assertEqual(auth.list_sessions("alice"), [])
        fresh = auth.create_session("alice", "user", ttl=3600)
        self.assertIsNotNone(auth.verify_session(fresh))
        self.assertFalse(auth.revoke_all_sessions("nobody")["ok"])

    def test_case_insensitive_password_and_role_changes_clear_canonical_sessions(self):
        auth.create_user("Alice", "alice-password")
        token = auth.create_session("Alice", "user", ttl=3600)
        self.assertEqual(len(auth.list_sessions("Alice")), 1)
        auth.set_password("alice", "new-alice-password")
        self.assertIsNone(auth.verify_session(token))
        self.assertEqual(auth.list_sessions("Alice"), [])
        token2 = auth.create_session("Alice", "user", ttl=3600)
        result = auth.revoke_all_sessions("alice")
        self.assertTrue(result["ok"])
        self.assertEqual(result["revoked"], 1)
        self.assertIsNone(auth.verify_session(token2))
        self.assertEqual(auth.list_sessions("Alice"), [])

    def test_password_change_and_delete_user_clear_session_records(self):
        auth.create_user("alice", "alice-password")
        token = auth.create_session("alice", "user", ttl=3600)
        self.assertEqual(len(auth.list_sessions("alice")), 1)
        auth.set_password("alice", "new-alice-password")
        self.assertIsNone(auth.verify_session(token))
        self.assertEqual(auth.list_sessions("alice"), [])
        auth.delete_user("alice")
        self.assertEqual(auth.list_sessions("alice"), [])


if __name__ == "__main__":
    unittest.main()
