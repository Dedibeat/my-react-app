"""Admin rights and sign-up names (src/auth.py), on a temporary local database.

    .venv/Scripts/python -m unittest scripts.test_auth -v      (Linux: .venv/bin/python)
"""
import os
import tempfile
import unittest

# Set before importing the app, and never the production database.
for name in ("TURSO_URL", "TURSO_TOKEN", "LIBSQL_AUTH_TOKEN"):
    os.environ.pop(name, None)
os.environ["LIBSQL_URL"] = os.path.join(tempfile.mkdtemp(), "test.db")
os.environ["JWT_SECRET"] = "only-for-tests-0123456789abcdef-0123456789"
os.environ["ADMIN_USERNAMES"] = "Dedibeat, second"

from fastapi import HTTPException  # noqa: E402

from src import auth, feedback  # noqa: E402
from src.db import get_conn  # noqa: E402


def signup(name):
    return auth.signup(auth.Credentials(username=name, password="secret1"))


def me(session):
    return auth.get_current_user("Bearer " + session["token"])


def add_old_account(name):
    """An account made before sign-up refused names that differ only in case."""
    password = auth.bcrypt.hashpw(b"secret1", auth.bcrypt.gensalt(4)).decode()
    conn = get_conn()
    conn.execute("INSERT INTO users (username, password_hash) VALUES (?, ?)", (name, password))
    conn.commit()


class Admin(unittest.TestCase):
    def setUp(self):
        conn = get_conn()
        conn.execute("DELETE FROM users")
        conn.commit()

    def assertStatus(self, status, call, *args):
        with self.assertRaises(HTTPException) as caught:
            call(*args)
        self.assertEqual(caught.exception.status_code, status)

    def test_the_configured_account_is_admin(self):
        self.assertTrue(signup("Dedibeat")["user"]["is_admin"])
        login = auth.login(auth.Credentials(username="Dedibeat", password="secret1"))
        self.assertTrue(login["user"]["is_admin"])
        self.assertTrue(me(login)["is_admin"])

    def test_a_lookalike_account_is_not_admin_and_cannot_read_notes(self):
        signup("Dedibeat")
        for name in ("DEDIBEAT", "dedibeat"):
            add_old_account(name)
            login = auth.login(auth.Credentials(username=name, password="secret1"))  # can still log in
            self.assertFalse(login["user"]["is_admin"], name)
            self.assertFalse(me(login)["is_admin"], name)
            self.assertStatus(403, feedback.list_all_feedback, 8072, me(login))

    def test_sign_up_refuses_a_taken_name_in_another_case(self):
        signup("Dedibeat")
        for name in ("Dedibeat", "DEDIBEAT", "dediBeat"):
            self.assertStatus(409, signup, name)
        # Also when the account's own case differs from ADMIN_USERNAMES.
        signup("SECOND")
        self.assertStatus(409, signup, "second")

    def test_ordinary_sign_up_still_works(self):
        signup("Dedibeat")
        self.assertFalse(me(signup("Dedibeat2"))["is_admin"])
        self.assertFalse(me(signup("Бат"))["is_admin"])


if __name__ == "__main__":
    unittest.main()
