# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# License: MIT. See LICENSE
"""Transaction handling on MariaDB with ``innodb_snapshot_isolation=ON`` (the default from 11.6).

With snapshot isolation on, a locking read or a write that meets a row another transaction
committed after this transaction's snapshot fails with error 1020 (``ER_CHECKREAD``), and a
deadlock fails with 1213. Either way MariaDB has already rolled back the whole transaction,
savepoints included, so a following ``ROLLBACK TO SAVEPOINT`` fails with 1305 ("SAVEPOINT does
not exist") and hides the real error.

Every test drives two real connections to the site's database: ``frappe.db`` and a second one
that commits a concurrent change, the way another request would. None of them mock the database.
"""

import threading
import time
import unittest
from contextlib import contextmanager, suppress
from unittest.mock import patch

from rauth import OAuth2Service

import frappe
import frappe.utils.oauth
from frappe.auth import CookieManager, LoginManager
from frappe.automation_engine import drainer, runner
from frappe.database import savepoint
from frappe.sessions import Session, hash_sid, update_user_metadata
from frappe.tests import IntegrationTestCase
from frappe.utils import cint, get_datetime, now, set_request
from frappe.utils.oauth import create_oauth_state

SNAPSHOT_IDP_NAME = "Snapshot Isolation IdP"
SNAPSHOT_IDP = frappe.scrub(SNAPSHOT_IDP_NAME)
_MISSING = object()
DOC_EVENT_TARGET = {}


def write_user_row_in_doc_event(doc, method=None):
	"""A doc event that writes another row in a savepoint, as `update_user_metadata()` does."""
	with savepoint(frappe.QueryDeadlockError):
		frappe.db.sql(
			"update `tabUser` set interest=%s where name=%s",
			(frappe.generate_hash(length=12), DOC_EVENT_TARGET["user"]),
		)


class OtherConnection:
	"""A second, real connection to the site's database, standing in for a concurrent request."""

	def __init__(self):
		self.conn = frappe.db.create_connection()
		self.conn.autocommit(False)
		self.id = self.query("select connection_id()")[0][0]

	def execute(self, query: str, values=None) -> int:
		cursor = self.conn.cursor()
		try:
			cursor.execute(query, values)
			return cursor.rowcount
		finally:
			cursor.close()

	def query(self, query: str, values=None) -> tuple:
		"""Read in a fresh transaction, so the result shows everything committed so far."""
		cursor = self.conn.cursor()
		try:
			cursor.execute(query, values)
			return tuple(tuple(row) for row in cursor.fetchall())
		finally:
			cursor.close()
			self.conn.rollback()

	def commit(self):
		self.conn.commit()

	def rollback(self):
		self.conn.rollback()

	def close(self):
		with suppress(Exception):
			self.conn.rollback()
		self.conn.close()

	def change_user(self, user: str):
		"""Commit a change to the user's row, as another request saving that user would."""
		changed = self.execute(
			"update `tabUser` set location=%s where name=%s", (frappe.generate_hash(length=12), user)
		)
		self.commit()
		if changed != 1:
			raise AssertionError(f"the concurrent change did not reach User {user!r}")


def global_snapshot_isolation() -> int:
	return cint(frappe.db.sql("select @@GLOBAL.innodb_snapshot_isolation")[0][0])


def make_user(prefix: str, **fields) -> str:
	email = f"{prefix}-{frappe.generate_hash(length=10)}@example.com"
	frappe.get_doc(
		{
			"doctype": "User",
			"email": email,
			"first_name": "Snapshot",
			"last_name": "Isolation",
			"send_welcome_email": 0,
			**fields,
		}
	).insert(ignore_permissions=True)
	return email


def drop_user(email: str):
	frappe.db.rollback()
	for (sid,) in frappe.db.sql("select sid from `tabSessions` where user=%s", email):
		frappe.cache.hdel("session", sid)
	frappe.db.delete("Sessions", {"user": email})
	frappe.delete_doc("User", email, force=True, ignore_permissions=True)
	frappe.db.commit()


def make_todos(count: int, description: str) -> list[str]:
	return [
		frappe.get_doc({"doctype": "ToDo", "description": f"{description} {i}"})
		.insert(ignore_permissions=True)
		.name
		for i in range(count)
	]


def drop_todos(names: list[str]):
	frappe.db.rollback()
	frappe.db.delete("ToDo", {"name": ("in", names)})
	frappe.db.commit()


def wait_until_executing(monitor: OtherConnection, connection_id: int, marker: str, timeout=10.0):
	"""Wait until `connection_id` is running the statement containing `marker`."""
	deadline = time.monotonic() + timeout
	while time.monotonic() < deadline:
		if monitor.query(
			"select 1 from information_schema.PROCESSLIST where ID=%s and INFO like %s",
			(connection_id, f"%{marker}%"),
		):
			return
		time.sleep(0.02)
	raise AssertionError(f"connection {connection_id} never ran the statement marked {marker!r}")


class SnapshotIsolationTestCase(IntegrationTestCase):
	"""Runs each test with snapshot isolation on for ``frappe.db``'s session.

	On MariaDB this fails rather than skips when the server lacks the variable or has it off
	globally: the behaviour under test only exists with it on, and the tests never turn it off.
	"""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if frappe.db.db_type != "mariadb":
			raise unittest.SkipTest("innodb_snapshot_isolation is a MariaDB setting")

	def setUp(self):
		super().setUp()
		frappe.db.rollback()
		self.assertEqual(
			global_snapshot_isolation(), 1, "the server must run with innodb_snapshot_isolation=ON"
		)
		self.addCleanup(self.assert_global_snapshot_isolation_is_on)

		previous = cint(frappe.db.sql("select @@SESSION.innodb_snapshot_isolation")[0][0])
		self.addCleanup(frappe.db.sql, "set session innodb_snapshot_isolation=%s", (previous,))
		frappe.db.sql("set session innodb_snapshot_isolation=ON")
		self.assertEqual(cint(frappe.db.sql("select @@SESSION.innodb_snapshot_isolation")[0][0]), 1)

		self.other = OtherConnection()
		self.addCleanup(self.other.close)

	def assert_global_snapshot_isolation_is_on(self):
		self.assertEqual(global_snapshot_isolation(), 1, "a test changed the global setting")

	def preserve_locals(self, *names: str):
		for name in names:
			original = getattr(frappe.local, name, _MISSING)
			if original is _MISSING:
				self.addCleanup(
					lambda name=name: delattr(frappe.local, name) if hasattr(frappe.local, name) else None
				)
			else:
				self.addCleanup(setattr, frappe.local, name, original)

	def open_snapshot(self, user: str):
		"""Take this transaction's REPEATABLE READ snapshot, as a request's first read does."""
		frappe.db.sql("select location from `tabUser` where name=%s", user)

	def write_user_row(self, user: str):
		frappe.db.sql(
			"update `tabUser` set interest=%s where name=%s", (frappe.generate_hash(length=12), user)
		)

	def assert_savepoints_work(self):
		frappe.db.savepoint("after_server_rollback")
		frappe.db.sql("select 1")
		frappe.db.rollback(save_point="after_server_rollback")
		frappe.db.release_savepoint("after_server_rollback")


class TestSavepointAfterServerRollback(SnapshotIsolationTestCase):
	def setUp(self):
		super().setUp()
		self.user = make_user("savepoint")
		frappe.db.commit()
		self.addCleanup(drop_user, self.user)

	def test_savepoint_reraises_server_rollback(self):
		"""A 1020 inside `savepoint()` surfaces as QueryDeadlockError, never 1305, and the client
		forgets the transaction the server already rolled back."""
		sentinel = frappe.get_doc({"doctype": "ToDo", "description": "rolled back by the server"}).insert(
			ignore_permissions=True
		)
		frappe.db.get_value("User", self.user, "location", cache=True)
		self.open_snapshot(self.user)
		self.other.change_user(self.user)

		hooks = []
		frappe.db.after_rollback.add(lambda: hooks.append("after_rollback"))
		frappe.db.after_commit.add(lambda: hooks.append("after_commit"))

		with self.assertRaises(frappe.QueryDeadlockError):
			with savepoint(frappe.QueryDeadlockError):
				self.write_user_row(self.user)

		self.assertEqual(frappe.db.sql("select 1"), ((1,),))
		self.assertEqual(hooks, ["after_rollback"])
		self.assertEqual(len(frappe.db.after_commit), 0)
		self.assertNotIn(self.user, frappe.db.value_cache.get("User", {}))
		self.assertFalse(frappe.db.exists("ToDo", sentinel.name))
		self.assertFalse(self.other.query("select name from `tabToDo` where name=%s", (sentinel.name,)))

	def test_savepoint_reraises_real_deadlock(self):
		"""A real 1213 deadlock inside `savepoint()` surfaces as QueryDeadlockError, never 1305."""
		todos = make_todos(22, "deadlock row")
		frappe.db.commit()
		self.addCleanup(drop_todos, todos)
		first, second, ballast = todos[0], todos[1], todos[2:]
		monitor = OtherConnection()
		self.addCleanup(monitor.close)
		other = self.other
		outcome = {}
		holds_second = threading.Event()

		def concurrent_request():
			try:
				# Heavier than this transaction, so InnoDB picks this one as the deadlock victim. One
				# primary-key update per row: a range or scan would queue behind this test's row lock.
				for name in ballast:
					other.execute("update `tabToDo` set description='ballast' where name=%s", (name,))
				other.execute("update `tabToDo` set description='other second' where name=%s", (second,))
				holds_second.set()
				other.execute("update `tabToDo` set description='other first' where name=%s", (first,))
				other.commit()
				outcome["committed"] = True
			except Exception as e:
				outcome["error"] = e
				other.rollback()

		thread = threading.Thread(target=concurrent_request)
		try:
			with self.assertRaises(frappe.QueryDeadlockError):
				with savepoint(frappe.QueryDeadlockError):
					frappe.db.sql("update `tabToDo` set description='this first' where name=%s", first)
					thread.start()
					self.assertTrue(holds_second.wait(10))
					wait_until_executing(monitor, other.id, "other first")
					frappe.db.sql("update `tabToDo` set description='this second' where name=%s", second)
		finally:
			if thread.is_alive() or thread.ident:
				thread.join(60)

		self.assertEqual(outcome, {"committed": True})
		self.assertEqual(frappe.db.sql("select 1"), ((1,),))
		self.assertEqual(frappe.db.get_value("ToDo", first, "description"), "other first")

	def test_manual_savepoint_after_server_rollback_reraises(self):
		"""`rollback(save_point=)` and `release_savepoint()` after a 1020 raise QueryDeadlockError,
		never 1305, and leave the client ready for new savepoints."""
		for release in (False, True):
			with self.subTest(release_savepoint=release):
				frappe.db.rollback()
				self.open_snapshot(self.user)
				self.other.change_user(self.user)
				frappe.db.savepoint("before_user_write")
				with self.assertRaises(frappe.QueryDeadlockError):
					self.write_user_row(self.user)

				with self.assertRaises(frappe.QueryDeadlockError):
					if release:
						frappe.db.release_savepoint("before_user_write")
					else:
						frappe.db.rollback(save_point="before_user_write")

				self.assertEqual(frappe.db.sql("select 1"), ((1,),))
				self.assert_savepoints_work()

	def test_savepoints_work_again_once_the_transaction_ends(self):
		"""Regression guard: once the caller ends the rolled-back transaction, savepoints behave
		normally. Passes before the fix too (there was nothing to clear); it fails if the record
		of a server-side rollback outlives `rollback()`, `commit()` (chained or not) or `begin()`."""
		end_transaction = {
			"rollback": frappe.db.rollback,
			"rollback and chain": lambda: frappe.db.rollback(chain=True),
			"commit": frappe.db.commit,
			"commit and chain": lambda: frappe.db.commit(chain=True),
			"begin": frappe.db.begin,
		}
		for name, end in end_transaction.items():
			with self.subTest(end_transaction=name):
				frappe.db.rollback()
				self.open_snapshot(self.user)
				self.other.change_user(self.user)
				with self.assertRaises(frappe.QueryDeadlockError):
					# A locking read, not a write: `begin()` refuses to run after a counted write.
					frappe.db.sql("select name from `tabUser` where name=%s for update", self.user)

				end()
				self.assert_savepoints_work()

	def test_nested_savepoints_unwind_a_server_rollback_without_1305(self):
		"""`savepoint(Exception)` around `savepoint(QueryDeadlockError)`: the server's rollback took
		both savepoints, so both unwind with QueryDeadlockError and neither reaches the server."""
		sentinel = frappe.get_doc({"doctype": "ToDo", "description": "before the outer savepoint"}).insert(
			ignore_permissions=True
		)
		self.open_snapshot(self.user)
		self.other.change_user(self.user)

		with self.assertRaises(frappe.QueryDeadlockError):
			with savepoint(Exception):
				with savepoint(frappe.QueryDeadlockError):
					self.write_user_row(self.user)

		self.assertEqual(frappe.db.sql("select 1"), ((1,),))
		self.assertFalse(frappe.db.exists("ToDo", sentinel.name))
		self.assert_savepoints_work()

	def test_drainer_row_savepoint_around_a_runner_step_unwinds_without_1305(self):
		"""The drainer's row savepoint wraps the runner's step savepoint. A conflict in the step's
		action surfaces as QueryDeadlockError from both, not as 1305 from the row's rollback."""
		test, user = self, self.user

		class ConflictingAction:
			transactional = True

			def validate(self, params, doctype):
				pass

			def execute(self, target, params, context):
				test.write_user_row(user)

		def run_row(row_name):
			step = {"target": "trigger"}
			return runner._try_action(
				ConflictingAction(), step, None, {}, {}, "auto_step_0", 0, time.monotonic()
			)

		self.open_snapshot(self.user)
		self.other.change_user(self.user)

		with self.assertRaises(frappe.QueryDeadlockError):
			drainer._execute_in_savepoint(run_row, "snapshot-isolation-row", 0)

		self.assertEqual(frappe.db.sql("select 1"), ((1,),))
		self.assert_savepoints_work()

	def test_new_savepoints_work_after_a_deadlock_caught_without_rollback(self):
		"""Only the savepoints open at the server's rollback are dead. A caller that catches the
		error and carries on must get working savepoints, even under a name that died."""
		frappe.db.savepoint("after_server_rollback")
		self.open_snapshot(self.user)
		self.other.change_user(self.user)
		with self.assertRaises(frappe.QueryDeadlockError):
			self.write_user_row(self.user)

		self.assert_savepoints_work()

	def test_new_savepoints_work_after_reconnecting(self):
		"""A fresh connection has no savepoints, dead or alive: nothing from the old one carries over."""
		frappe.db.savepoint("after_server_rollback")
		self.open_snapshot(self.user)
		self.other.change_user(self.user)
		with self.assertRaises(frappe.QueryDeadlockError):
			self.write_user_row(self.user)

		frappe.db.close()
		frappe.db.connect()
		self.assert_savepoints_work()

	def test_server_rollback_in_a_doc_event_never_runs_its_commit_callbacks(self):
		"""Doc events run with transaction control disabled (`Document.hook`), so nothing in them can
		roll the client back. Work queued for the commit of the transaction the server rolled back
		must still never run."""
		todo = frappe.get_doc({"doctype": "ToDo", "description": "doc event"}).insert(ignore_permissions=True)
		frappe.db.commit()
		self.addCleanup(drop_todos, [todo.name])
		ran = []
		frappe.db.before_commit.add(lambda: ran.append("before_commit"))
		frappe.db.after_commit.add(lambda: ran.append("after_commit"))
		self.open_snapshot(self.user)
		self.other.change_user(self.user)
		DOC_EVENT_TARGET["user"] = self.user
		self.addCleanup(setattr, frappe.local, "doc_events_hooks", None)
		frappe.local.doc_events_hooks = None

		hooks = {"doc_events": {"ToDo": {"on_update": [f"{__name__}.write_user_row_in_doc_event"]}}}
		with self.patch_hooks(hooks), self.assertRaises(frappe.QueryDeadlockError):
			todo.run_method("on_update")

		frappe.db.commit()
		self.assertEqual(ran, [])


class TestSessionWritesUnderSnapshotIsolation(SnapshotIsolationTestCase):
	def setUp(self):
		super().setUp()
		self.user = make_user("session")
		self.probe = make_todos(1, "isolation probe")[0]
		frappe.db.commit()
		self.addCleanup(drop_todos, [self.probe])
		self.addCleanup(drop_user, self.user)

		self.preserve_locals("request", "request_ip", "session")
		set_request(path="/")
		frappe.local.request_ip = "127.0.0.1"

	def start_session(self) -> Session:
		return Session(user=self.user, full_name="Snapshot Isolation", user_type="System User")

	def stored_session(self, session: Session) -> tuple:
		return self.other.query(
			"select user, status, lastupdate from `tabSessions` where sid=%s", (hash_sid(session.sid),)
		)

	def stored_user(self, fieldname: str):
		return self.other.query(f"select `{fieldname}` from `tabUser` where name=%s", (self.user,))[0][0]

	def test_session_start_survives_user_row_conflict(self):
		"""Login must not fail because another request committed a change to the user meanwhile."""
		self.open_snapshot(self.user)
		self.other.change_user(self.user)

		session = self.start_session()

		self.assertEqual([row[:2] for row in self.stored_session(session)], [(self.user, "Active")])
		self.assertIsNotNone(self.stored_user("last_login"))

	def test_session_update_persists_lastupdate_under_user_row_conflict(self):
		session = self.start_session()
		before = self.stored_session(session)[0][2]
		self.open_snapshot(self.user)
		self.other.change_user(self.user)

		self.assertTrue(session.update(force=True))

		self.assertGreater(self.stored_session(session)[0][2], before)
		self.assertGreaterEqual(get_datetime(self.stored_user("last_active")), get_datetime(before))

	def test_update_user_metadata_reraises_when_it_would_lose_caller_writes(self):
		"""With the caller's own writes in the transaction, a conflict must not be swallowed: the
		server already threw those writes away."""
		todo = frappe.get_doc({"doctype": "ToDo", "description": "caller write"}).insert(
			ignore_permissions=True
		)
		self.assertGreater(frappe.db.transaction_writes, 0)
		self.open_snapshot(self.user)
		self.other.change_user(self.user)

		with self.assertRaises(frappe.QueryDeadlockError):
			update_user_metadata(self.user, last_active=now())

		self.assertEqual(frappe.db.sql("select 1"), ((1,),))
		self.assertFalse(frappe.db.exists("ToDo", todo.name))

	def test_update_user_metadata_writes_in_its_own_read_committed_transaction(self):
		"""With `_allow_isolated_commit` (what Session.start/update pass) the metadata write gets a
		fresh READ COMMITTED transaction: it persists despite the conflict, and the session's own
		isolation level comes back after."""
		session_level = frappe.db.sql("select @@SESSION.transaction_isolation")[0][0]
		self.open_snapshot(self.user)
		self.other.change_user(self.user)
		stamp = now()

		update_user_metadata(self.user, last_active=stamp, _allow_isolated_commit=True)

		# Still inside the transaction that made the write: a READ COMMITTED read sees a change
		# committed after its previous read; a REPEATABLE READ snapshot would not.
		seen = frappe.db.sql("select description from `tabToDo` where name=%s", self.probe)[0][0]
		self.other.execute(
			"update `tabToDo` set description='changed by another request' where name=%s", (self.probe,)
		)
		self.other.commit()
		self.assertNotEqual(seen, "changed by another request")
		self.assertEqual(
			frappe.db.sql("select description from `tabToDo` where name=%s", self.probe)[0][0],
			"changed by another request",
		)
		self.assertEqual(frappe.db.sql("select @@SESSION.transaction_isolation")[0][0], session_level)

		frappe.db.commit()
		self.assertEqual(get_datetime(self.stored_user("last_active")), get_datetime(stamp))

	def test_update_user_metadata_never_commits_the_callers_transaction(self):
		"""A caught `savepoint()` resets `frappe.db.transaction_writes` while the caller's earlier
		writes are still pending. Those writes stay the caller's to commit or roll back."""
		todo = frappe.get_doc({"doctype": "ToDo", "description": "caller write"}).insert(
			ignore_permissions=True
		)
		self.addCleanup(drop_todos, [todo.name])
		with savepoint(frappe.ValidationError):
			raise frappe.ValidationError("caught by the caller")
		self.assertEqual(frappe.db.transaction_writes, 0, "precondition: the counter was reset")

		update_user_metadata(self.user, last_active=now())

		self.assertFalse(self.other.query("select name from `tabToDo` where name=%s", (todo.name,)))
		frappe.db.rollback()
		self.assertFalse(frappe.db.exists("ToDo", todo.name))

	def test_update_user_metadata_inside_an_outer_savepoint_unwinds_without_1305(self):
		"""A caller's own `savepoint()` around its writes and `update_user_metadata()`: the server's
		rollback took the caller's savepoint too, so it unwinds with QueryDeadlockError."""
		self.open_snapshot(self.user)
		self.other.change_user(self.user)

		with self.assertRaises(frappe.QueryDeadlockError):
			with savepoint(Exception):
				todo = frappe.get_doc({"doctype": "ToDo", "description": "caller write"}).insert(
					ignore_permissions=True
				)
				update_user_metadata(self.user, last_active=now())

		self.assertEqual(frappe.db.sql("select 1"), ((1,),))
		self.assertFalse(frappe.db.exists("ToDo", todo.name))
		self.assert_savepoints_work()


social_login_calls = []


def record_social_login(user: str, provider: str, claims: dict) -> None:
	social_login_calls.append(user)


class FakeIdP:
	"""Stands in for rauth's code exchange and the provider's userinfo endpoint."""

	def __init__(self, userinfo: dict, during_exchange=None):
		self.userinfo = userinfo
		self.during_exchange = during_exchange
		self.exchanges = []

	@contextmanager
	def installed(self):
		def get_auth_session(flow, **kwargs):
			self.exchanges.append(kwargs)
			if self.during_exchange:
				self.during_exchange()
			return FakeOAuthSession(self.userinfo)

		with patch.object(OAuth2Service, "get_auth_session", new=get_auth_session):
			yield self


class FakeOAuthSession:
	def __init__(self, userinfo: dict):
		self.userinfo = userinfo

	def get(self, url, params=None):
		return FakeResponse(self.userinfo)


class FakeResponse:
	status_code = 200

	def __init__(self, data: dict):
		self.data = data

	def json(self):
		return dict(self.data)


def make_custom_social_login_key():
	if frappe.db.exists("Social Login Key", SNAPSHOT_IDP):
		return
	frappe.get_doc(
		{
			"doctype": "Social Login Key",
			"provider_name": SNAPSHOT_IDP_NAME,
			"social_login_provider": "Custom",
			"enable_social_login": 1,
			"client_id": "snapshot-isolation-client",
			"client_secret": "snapshot-isolation-secret",
			"custom_base_url": 1,
			"base_url": "https://idp.invalid",
			"authorize_url": "/authorize",
			"access_token_url": "/token",
			"api_endpoint": "/userinfo",
			"redirect_url": f"/api/method/frappe.integrations.oauth2_logins.custom/{SNAPSHOT_IDP}",
			"user_id_property": "sub",
			"sign_ups": "Allow",
		}
	).insert(ignore_permissions=True)


class TestOAuthCallbackUnderSnapshotIsolation(SnapshotIsolationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		make_custom_social_login_key()
		frappe.db.commit()

	@classmethod
	def tearDownClass(cls):
		frappe.db.rollback()
		frappe.delete_doc("Social Login Key", SNAPSHOT_IDP, force=True, ignore_permissions=True)
		frappe.db.commit()
		super().tearDownClass()

	def setUp(self):
		super().setUp()
		self.preserve_locals(
			"request", "request_ip", "session", "session_obj", "response", "login_manager", "cookie_manager"
		)

	def make_sso_user(self, *, linked: bool) -> tuple[str, str]:
		frappe.db.rollback()
		frappe.set_user("Administrator")
		subject = f"snapshot-{frappe.generate_hash(length=10)}"
		social_logins = [{"provider": SNAPSHOT_IDP, "userid": subject}] if linked else []
		email = make_user("sso", social_logins=social_logins)
		frappe.db.commit()
		self.addCleanup(drop_user, email)
		return email, subject

	def start_callback_request(self):
		frappe.db.rollback()
		set_request(path=f"/api/method/frappe.integrations.oauth2_logins.custom/{SNAPSHOT_IDP}")
		frappe.local.response = frappe._dict({"docs": []})
		frappe.local.message = ""
		frappe.local.cookie_manager = CookieManager()
		frappe.local.login_manager = LoginManager()

	def userinfo(self, email: str, subject: str) -> dict:
		return {"sub": subject, "email": email, "email_verified": True, "given_name": "Snapshot"}

	def test_oauth_login_survives_concurrent_user_update(self):
		"""Another request saving the user while the IdP redeems the code must not break sign-in,
		whether the account is already linked or gets linked by this sign-in."""
		for linked in (True, False):
			with self.subTest(already_linked=linked):
				email, subject = self.make_sso_user(linked=linked)
				self.start_callback_request()
				idp = FakeIdP(
					self.userinfo(email, subject),
					during_exchange=lambda email=email: self.other.change_user(email),
				)
				state = create_oauth_state("/app/after-sso")
				self.open_snapshot(email)

				with idp.installed():
					frappe.utils.oauth.login_via_oauth2(SNAPSHOT_IDP, "snapshot-code", state)

				self.assertEqual(len(idp.exchanges), 1)
				self.assertEqual(frappe.local.response.get("type"), "redirect")
				self.assertEqual(frappe.local.response.get("location"), "/app/after-sso")
				self.assertEqual(frappe.session.user, email)
				self.assertEqual(
					self.other.query(
						"select user, status from `tabSessions` where sid=%s", (hash_sid(frappe.session.sid),)
					),
					((email, "Active"),),
				)
				self.assertEqual(
					self.other.query(
						"select userid from `tabUser Social Login` where parent=%s and provider=%s",
						(email, SNAPSHOT_IDP),
					),
					((subject,),),
				)

	def test_oauth_user_update_conflict_renders_503(self):
		"""A conflict while saving the OAuth user is a clean 503 asking to sign in again, with the
		transaction rolled back and no `on_social_login` hook run, never a 500."""
		email, subject = self.make_sso_user(linked=False)
		self.start_callback_request()
		idp = FakeIdP(self.userinfo(email, subject))
		get_user_record = frappe.utils.oauth.get_user_record
		committed, rolled_back = [], []

		def read_user_then_concurrent_save(user, data, provider):
			record = get_user_record(user, data, provider)
			# Work the sign-in queued for its commit, which the server's rollback has undone.
			frappe.db.after_commit.add(lambda: committed.append(user))
			frappe.db.after_rollback.add(lambda: rolled_back.append(user))
			self.other.change_user(user)
			return record

		social_login_calls.clear()
		with (
			idp.installed(),
			patch("frappe.utils.oauth.get_user_record", new=read_user_then_concurrent_save),
			self.patch_hooks({"on_social_login": [f"{__name__}.record_social_login"]}),
		):
			frappe.utils.oauth.login_via_oauth2(SNAPSHOT_IDP, "snapshot-code", create_oauth_state("/app/x"))

		self.assertEqual(frappe.local.response.get("http_status_code"), 503)
		self.assertNotEqual(frappe.local.response.get("type"), "redirect")
		self.assertIn("interrupted", frappe.local.message)
		self.assertEqual(frappe.session.user, "Guest")
		self.assertEqual(social_login_calls, [])
		self.assertEqual(rolled_back, [email], "the 503 handler must roll back, running rollback watchers")
		self.assertEqual(frappe.db.sql("select 1"), ((1,),))
		# The client was rolled back with the server: savepoints work, queued callbacks are gone.
		self.assert_savepoints_work()
		frappe.db.commit()
		self.assertEqual(committed, [])
		self.assertFalse(self.other.query("select sid from `tabSessions` where user=%s", (email,)))
		self.assertFalse(
			self.other.query(
				"select name from `tabUser Social Login` where parent=%s and provider=%s",
				(email, SNAPSHOT_IDP),
			)
		)
