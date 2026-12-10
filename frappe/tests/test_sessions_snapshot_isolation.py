# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# License: MIT. See LICENSE
"""Concurrency tests for ``tabSessions`` writes under MariaDB 11.8 snapshot isolation.

Under REPEATABLE READ with ``innodb_snapshot_isolation=ON`` (MariaDB 11.6+ default),
``delete_session()`` (reached from ``clear_sessions(user, keep_current=True)`` at login,
logout, and session expiry) and ``Session.update()`` can run after consistent reads in the
same transaction. If another tab or device updated (or deleted) that ``tabSessions`` row
after this transaction's read view opened, MariaDB raises error 1020 (``ER_CHECKREAD``)
and rolls back the whole transaction, turning logins and session refreshes into HTTP 500s.

Tests F1-F4 run against a real MariaDB server with ``@@GLOBAL.innodb_snapshot_isolation=1``
and a real second database connection (never mocking the database for concurrency tests),
plus unit tests for non-MariaDB backends and MariaDB versions without the system variable.
"""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
import frappe.sessions
from frappe.auth import CookieManager
from frappe.sessions import Session, clear_sessions, delete_session, get_sessions_to_clear, hash_sid
from frappe.tests import UnitTestCase
from frappe.tests.test_mariadb_snapshot_isolation import (
	SnapshotIsolationTestCase,
	drop_user,
	global_snapshot_isolation,
	make_user,
)
from frappe.utils import add_to_date, cint, now_datetime, set_request


def session_snapshot_isolation() -> int:
	return cint(frappe.db.sql("select @@SESSION.innodb_snapshot_isolation")[0][0])


class TestSessionsWriteUnderSnapshotIsolation(SnapshotIsolationTestCase):
	"""Real MariaDB 11.8 two-connection tests for ``tabSessions`` writes (F1-F4)."""

	def setUp(self):
		super().setUp()
		self.user = make_user("fsession", simultaneous_sessions=1)
		frappe.db.commit()
		self.addCleanup(drop_user, self.user)

		self.preserve_locals("request", "request_ip", "session", "response", "cookie_manager")
		set_request(path="/")
		frappe.local.request_ip = "127.0.0.1"
		frappe.local.response = frappe._dict()
		frappe.local.cookie_manager = CookieManager()

	def start_session(self) -> Session:
		return Session(user=self.user, full_name="Session Snapshot", user_type="System User")

	def stored_session(self, sid_hash: str) -> tuple:
		return self.other.query(
			"select user, status, lastupdate, sessiondata from `tabSessions` where sid=%s", (sid_hash,)
		)

	def concurrent_update_session(self, sid_hash: str, *, marker: str = "other-tab"):
		"""Commit an UPDATE to ``tabSessions`` from a second connection, as another tab's
		``Session.update()`` would."""
		payload = json.dumps({"user": self.user, "concurrent_marker": marker}, separators=(",", ":"))
		stamp = add_to_date(now_datetime(), seconds=5)
		changed = self.other.execute(
			"update `tabSessions` set lastupdate=%s, sessiondata=%s where sid=%s",
			(stamp, payload, sid_hash),
		)
		self.other.commit()
		if changed != 1:
			raise AssertionError(f"concurrent session update did not reach sid_hash {sid_hash!r}")
		return stamp

	def concurrent_delete_session(self, sid_hash: str):
		"""Commit a DELETE on ``tabSessions`` from a second connection, as another tab's
		logout or ``clear_sessions()`` would."""
		changed = self.other.execute("delete from `tabSessions` where sid=%s", (sid_hash,))
		self.other.commit()
		if changed != 1:
			raise AssertionError(f"concurrent session delete did not reach sid_hash {sid_hash!r}")

	# --- F1: delete_session / clear_sessions under concurrent tabSessions UPDATE ---

	def test_f1_delete_session_after_get_sessions_to_clear_survives_concurrent_update(self):
		"""F1: Connection A opens a REPEATABLE READ view via ``get_sessions_to_clear``,
		Connection B updates that session row and commits, then Connection A calls
		``delete_session()``. The row must be deleted cleanly without MariaDB 1020."""
		old_session = self.start_session()
		new_session = self.start_session()
		frappe.db.commit()

		# Opens REPEATABLE READ read view on Connection A (reads User + tabSessions).
		sids = get_sessions_to_clear(self.user, keep_current=True)
		self.assertEqual(sids, [old_session.sid_hash])

		# Connection B simulates another tab flushing Session.update() on the older session.
		self.concurrent_update_session(old_session.sid_hash, marker="tab-b-update")

		# Connection A deletes the older session.
		delete_session(sid_hash=sids[0], reason="Logged In From Another Session")

		self.assertEqual(self.stored_session(old_session.sid_hash), ())
		self.assertIsNone(frappe.cache.hget("session", old_session.sid_hash))
		self.assertEqual(len(self.stored_session(new_session.sid_hash)), 1)
		self.assertEqual(session_snapshot_isolation(), 1)
		self.assertEqual(global_snapshot_isolation(), 1)

	def test_f1_clear_sessions_survives_concurrent_session_update(self):
		"""F1 (end-to-end): ``clear_sessions(user, keep_current=True)`` survives when another tab
		updates the evicted session between ``get_sessions_to_clear`` and ``delete_session``."""
		old_session = self.start_session()
		new_session = self.start_session()
		frappe.db.commit()

		real_get_sessions = frappe.sessions.get_sessions_to_clear

		def get_sessions_then_concurrent_update(*args, **kwargs):
			sids = real_get_sessions(*args, **kwargs)
			self.assertEqual(sids, [old_session.sid_hash])
			self.concurrent_update_session(old_session.sid_hash, marker="tab-b-during-clear")
			return sids

		with patch("frappe.sessions.get_sessions_to_clear", side_effect=get_sessions_then_concurrent_update):
			clear_sessions(self.user, keep_current=True)

		self.assertEqual(self.stored_session(old_session.sid_hash), ())
		self.assertIsNone(frappe.cache.hget("session", old_session.sid_hash))
		self.assertEqual(len(self.stored_session(new_session.sid_hash)), 1)
		self.assertEqual(session_snapshot_isolation(), 1)
		self.assertEqual(global_snapshot_isolation(), 1)

	# --- F2: Session.update under concurrent tabSessions UPDATE / DELETE ---

	def test_f2_session_update_survives_concurrent_session_update(self):
		"""F2: Connection A opens a REPEATABLE READ view on ``tabSessions``, Connection B
		updates that session row and commits, then Connection A runs ``Session.update()``.
		The last-writer-wins update must persist cleanly without MariaDB 1020."""
		session = self.start_session()
		frappe.db.commit()

		# Open REPEATABLE READ read view on Connection A.
		self.assertIsNotNone(session.get_session_data_from_db())

		# Connection B concurrently updates the same tabSessions row and commits.
		self.concurrent_update_session(session.sid_hash, marker="tab-b-win-first")

		# Connection A runs Session.update(force=True) with its own payload.
		marker = f"tab-a-{frappe.generate_hash(length=8)}"
		session.data.data["f2_marker"] = marker
		self.assertTrue(session.update(force=True))

		rows = self.stored_session(session.sid_hash)
		self.assertEqual(len(rows), 1)
		stored_payload = json.loads(rows[0][3])
		self.assertEqual(stored_payload.get("f2_marker"), marker)
		self.assertEqual(session_snapshot_isolation(), 1)
		self.assertEqual(global_snapshot_isolation(), 1)

	def test_f2_session_update_survives_concurrent_session_delete(self):
		"""F2 (delete race): If another tab logs out and deletes the ``tabSessions`` row after
		Connection A opened its read view, ``Session.update()`` must not fail with 1020 and must
		not resurrect the deleted DB row."""
		session = self.start_session()
		frappe.db.commit()

		self.assertIsNotNone(session.get_session_data_from_db())
		self.concurrent_delete_session(session.sid_hash)

		self.assertTrue(session.update(force=True))

		self.assertEqual(self.stored_session(session.sid_hash), ())
		self.assertEqual(session_snapshot_isolation(), 1)
		self.assertEqual(global_snapshot_isolation(), 1)

	# --- F3: @@SESSION.innodb_snapshot_isolation restored in all paths ---

	def test_f3_snapshot_isolation_restored_and_enforced_after_session_writes(self):
		"""F3: After F1 and F2 complete, ``@@SESSION.innodb_snapshot_isolation`` is ``1`` and
		snapshot isolation conflict detection remains actively enforced for ordinary table writes."""
		old_session = self.start_session()
		active_session = self.start_session()
		frappe.db.commit()

		# Run F1 under conflict
		sids = get_sessions_to_clear(self.user, keep_current=True)
		self.concurrent_update_session(old_session.sid_hash, marker="f3-delete-race")
		delete_session(sid_hash=sids[0], reason="Logged In From Another Session")
		self.assertEqual(session_snapshot_isolation(), 1)

		# Run F2 under conflict
		self.assertIsNotNone(active_session.get_session_data_from_db())
		self.concurrent_update_session(active_session.sid_hash, marker="f3-update-race")
		self.assertTrue(active_session.update(force=True))
		self.assertEqual(session_snapshot_isolation(), 1)

		# Prove snapshot isolation is genuinely back ON by triggering 1020 on tabUser
		self.open_snapshot(self.user)
		self.other.change_user(self.user)
		with self.assertRaises(frappe.QueryDeadlockError):
			self.write_user_row(self.user)
		frappe.db.rollback()
		self.assertEqual(session_snapshot_isolation(), 1)
		self.assertEqual(global_snapshot_isolation(), 1)

	def test_f3_snapshot_isolation_restored_when_delete_session_raises(self):
		"""F3 (exception in delete_session): ``innodb_snapshot_isolation`` is 0 during the
		``Sessions`` DELETE and restored to 1 in ``finally`` even when an exception is raised."""
		session = self.start_session()
		frappe.db.commit()

		observed_during_delete = []

		def fail_delete(doctype, *args, **kwargs):
			observed_during_delete.append((doctype, session_snapshot_isolation()))
			raise RuntimeError("injected delete failure")

		with (
			patch.object(frappe.db, "delete", side_effect=fail_delete),
			self.assertRaisesRegex(RuntimeError, "injected delete failure"),
		):
			delete_session(sid=session.sid, user=self.user, reason="Test Failure Restore")

		self.assertEqual(observed_during_delete, [("Sessions", 0)])
		self.assertEqual(session_snapshot_isolation(), 1)
		self.assertEqual(global_snapshot_isolation(), 1)

	def test_f3_snapshot_isolation_restored_when_session_update_raises(self):
		"""F3 (exception in Session.update): ``innodb_snapshot_isolation`` is 0 during the
		``tabSessions`` UPDATE and restored to 1 in ``finally`` even when an exception is raised."""
		session = self.start_session()
		frappe.db.commit()

		real_sql = frappe.db.sql
		observed_during_update = []

		def spy_sql(query, *args, **kwargs):
			q_lower = str(query).lower()
			if q_lower.lstrip().startswith("update") and "tabsessions" in q_lower:
				observed_during_update.append(
					cint(real_sql("select @@SESSION.innodb_snapshot_isolation")[0][0])
				)
				raise RuntimeError("injected update failure")
			return real_sql(query, *args, **kwargs)

		with (
			patch.object(frappe.db, "sql", side_effect=spy_sql),
			self.assertRaisesRegex(RuntimeError, "injected update failure"),
		):
			session.update(force=True)

		self.assertEqual(observed_during_update, [0])
		self.assertEqual(session_snapshot_isolation(), 1)
		self.assertEqual(global_snapshot_isolation(), 1)

	def test_f3_preserves_existing_zero_session_setting(self):
		"""F3: When the caller already had ``@@SESSION.innodb_snapshot_isolation = 0``, the
		helper leaves it ``0`` instead of forcing it to ``1``; nested usage stays 0 until the
		outer block exits."""
		helper = frappe.sessions._without_mariadb_snapshot_isolation

		# Nested when initially 1: stays 0 inside inner and after inner exits, restored to 1 on outer exit.
		with helper():
			self.assertEqual(session_snapshot_isolation(), 0)
			with helper():
				self.assertEqual(session_snapshot_isolation(), 0)
			self.assertEqual(session_snapshot_isolation(), 0)
		self.assertEqual(session_snapshot_isolation(), 1)

		# Initially 0: stays 0 throughout and after exit.
		frappe.db.sql("set session innodb_snapshot_isolation = 0")
		self.assertEqual(session_snapshot_isolation(), 0)

		with helper():
			self.assertEqual(session_snapshot_isolation(), 0)

		self.assertEqual(session_snapshot_isolation(), 0)
		self.assertEqual(global_snapshot_isolation(), 1)

	# --- F4: Logout + Redis miss cannot resume session from DB ---

	def test_f4_deleted_session_cannot_resume_after_redis_miss(self):
		"""F4: After logout (both uncontended and under a concurrent tab update race) followed by
		a Redis miss, ``get_session_data_from_db()`` returns ``None`` and ``Session(resume=True)``
		cannot resume the logged-out user from ``tabSessions``."""
		for contended in (False, True):
			with self.subTest(contended=contended):
				session = self.start_session()
				raw_sid = session.sid
				stored_sid = hash_sid(raw_sid)
				frappe.db.commit()
				self.assertEqual(len(self.stored_session(stored_sid)), 1)

				if contended:
					# Open read view, then commit a concurrent update from another tab.
					self.assertIsNotNone(session.get_session_data_from_db())
					self.concurrent_update_session(stored_sid, marker="f4-concurrent-logout")

				delete_session(sid=raw_sid, user=self.user, reason="User Manually Logged Out")

				# Confirm DB row is gone and simulate a Redis miss.
				self.assertEqual(self.stored_session(stored_sid), ())
				frappe.cache.hdel("session", stored_sid)
				self.assertIsNone(frappe.cache.hget("session", stored_sid))

				# Direct DB lookup must return None.
				probe = Session.__new__(Session)
				probe.sid = raw_sid
				probe.user = None
				self.assertIsNone(probe.get_session_data_from_db())

				# Full Session(resume=True) with the logged-out cookie must fall back to Guest.
				set_request(path="/")
				frappe.local.request.cookies = {"sid": raw_sid}
				frappe.local.response = frappe._dict()
				frappe.local.cookie_manager = CookieManager()
				resumed = Session(user=None, resume=True)
				self.assertEqual(resumed.user, "Guest")
				self.assertEqual(resumed.sid, "Guest")
				self.assertEqual(frappe.local.response.get("session_expired"), 1)
				self.assertEqual(session_snapshot_isolation(), 1)


class TestWithoutMariaDBSnapshotIsolationUnit(UnitTestCase):
	"""Backend-independent unit tests for ``_without_mariadb_snapshot_isolation`` (F3)."""

	def _make_fake_db(self, db_type: str, sql_side_effect=None):
		class FakeOperationalError(Exception):
			pass

		class FakeInternalError(Exception):
			pass

		db = SimpleNamespace(
			db_type=db_type,
			OperationalError=FakeOperationalError,
			InternalError=FakeInternalError,
			sql=MagicMock(side_effect=sql_side_effect),
		)
		return db

	def test_non_mariadb_backends_are_clean_noop(self):
		"""Postgres and SQLite execute zero SQL statements in the context manager."""
		helper = frappe.sessions._without_mariadb_snapshot_isolation
		for db_type in ("postgres", "sqlite"):
			with self.subTest(db_type=db_type):
				fake_db = self._make_fake_db(db_type)
				entered = False
				with patch.object(frappe, "db", fake_db):
					with helper():
						entered = True
				self.assertTrue(entered)
				fake_db.sql.assert_not_called()

	def test_mariadb_without_sysvar_1193_is_clean_noop(self):
		"""Older MariaDB versions (< 11.6) lacking ``innodb_snapshot_isolation`` (error 1193)
		take the clean no-op branch without executing ``SET SESSION``."""
		helper = frappe.sessions._without_mariadb_snapshot_isolation
		for exc_attr in ("OperationalError", "InternalError"):
			with self.subTest(exc_attr=exc_attr):
				fake_db = self._make_fake_db("mariadb")
				exc_cls = getattr(fake_db, exc_attr)
				fake_db.sql.side_effect = exc_cls(1193, "Unknown system variable 'innodb_snapshot_isolation'")

				entered = False
				with patch.object(frappe, "db", fake_db):
					with helper():
						entered = True

				self.assertTrue(entered)
				self.assertEqual(fake_db.sql.call_count, 1)
				self.assertIn("innodb_snapshot_isolation", fake_db.sql.call_args_list[0].args[0])

	def test_unrelated_operational_error_is_not_swallowed(self):
		"""Non-1193 MariaDB OperationalErrors (e.g. lost connection 2006) propagate."""
		helper = frappe.sessions._without_mariadb_snapshot_isolation
		fake_db = self._make_fake_db("mariadb")
		fake_db.sql.side_effect = fake_db.OperationalError(2006, "MariaDB server has gone away")

		with patch.object(frappe, "db", fake_db):
			with self.assertRaises(fake_db.OperationalError):
				with helper():
					pass

	def test_restores_previous_value_on_exception(self):
		"""On MariaDB with ``innodb_snapshot_isolation=1``, an exception inside the block still
		restores ``SET SESSION innodb_snapshot_isolation = 1`` in ``finally``."""
		helper = frappe.sessions._without_mariadb_snapshot_isolation
		calls = []

		def fake_sql(query, values=None):
			calls.append((query, values))
			if query.lower().startswith("select"):
				return ((1,),)
			return ()

		fake_db = self._make_fake_db("mariadb", sql_side_effect=fake_sql)

		with patch.object(frappe, "db", fake_db):
			with self.assertRaisesRegex(ValueError, "boom"):
				with helper():
					raise ValueError("boom")

		self.assertEqual(len(calls), 3)
		self.assertIn("@@SESSION.innodb_snapshot_isolation", calls[0][0])
		self.assertIn("SET SESSION innodb_snapshot_isolation = 0", calls[1][0])
		self.assertIn("SET SESSION innodb_snapshot_isolation = 1", calls[2][0])

	def test_no_set_session_when_already_disabled(self):
		"""When ``@@SESSION.innodb_snapshot_isolation`` is already ``0``, no ``SET SESSION`` runs."""
		helper = frappe.sessions._without_mariadb_snapshot_isolation
		calls = []

		def fake_sql(query, values=None):
			calls.append((query, values))
			return ((0,),)

		fake_db = self._make_fake_db("mariadb", sql_side_effect=fake_sql)

		entered = False
		with patch.object(frappe, "db", fake_db):
			with helper():
				entered = True

		self.assertTrue(entered)
		self.assertEqual(len(calls), 1)
		self.assertIn("@@SESSION.innodb_snapshot_isolation", calls[0][0])
