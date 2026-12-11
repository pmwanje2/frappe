# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# License: MIT. See LICENSE
"""Tests for MAX\\MUS OAuth sign-in Activity Log auditing in ``frappe.utils.oauth``.

Central-login readiness and cutover guards verify recent human-admin OAuth
sign-ins by querying ``tabActivity Log`` for ``status = 'Success'``,
``operation = 'Login'``, and
``subject = f"MAX\\MUS sign-in link (maximus:{userid})"`` matching
``User Social Login.userid``.
"""

from unittest.mock import MagicMock, patch

from rauth import OAuth2Service

import frappe
import frappe.utils.oauth as oauth_module
from frappe.auth import CookieManager, LoginManager
from frappe.core.doctype.activity_log.activity_log import ActivityLog
from frappe.core.doctype.system_settings.system_settings import clear_system_settings_cache
from frappe.sessions import clear_sessions, hash_sid
from frappe.tests import IntegrationTestCase
from frappe.utils import set_request
from frappe.utils.oauth import create_oauth_state, login_oauth_user, login_via_oauth2
from frappe.utils.password import update_password as set_raw_password

_ADMIN_USER = "pr16-oauth-admin@example.invalid"
_LINKED_ADMIN_USER = "pr16-oauth-linked-admin@example.invalid"
_CUSTOM_PROP_USER = "pr16-oauth-custom-prop@example.invalid"
_WEBSITE_USER = "pr16-oauth-website@example.invalid"
_DISABLED_USER = "pr16-oauth-disabled@example.invalid"
_UNKNOWN_USER = "pr16-oauth-unknown@example.invalid"
_TEST_PASSWORD = "Initial_OAuth_Pass_91!Az"
_MAXIMUS_PREFIX = r"MAX\MUS sign-in link"
_SITEOPS_ADMIN_SIGNIN_SQL = (
	"SELECT a.user, a.subject, a.creation FROM `tabActivity Log` a "
	"WHERE a.status = 'Success' AND SUBSTR(a.subject, 1, %s) = %s"
)
_SITEOPS_ADMIN_SIGNIN_LITERAL_SQL = (
	"SELECT a.user, a.subject, a.creation FROM `tabActivity Log` a "
	"WHERE a.status = 'Success' AND SUBSTR(a.subject, 1, 20) = 'MAX\\\\MUS sign-in link'"
)


def _refuse_on_social_login(user: str, provider: str, claims: dict) -> None:
	raise frappe.PermissionError("refused by on_social_login hook")


class TestOAuthSigninActivityLog(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls._orig_disable_user_pass_login = frappe.db.get_single_value(
			"System Settings", "disable_user_pass_login"
		)
		cls._set_system_setting("disable_user_pass_login", 0)
		cls._cleanup_fixtures()

		cls._create_user(_ADMIN_USER, "OAuth Admin", roles=["System Manager"], password=_TEST_PASSWORD)
		cls._create_user(
			_LINKED_ADMIN_USER,
			"Linked Admin",
			roles=["System Manager"],
			social_logins=[{"provider": "maximus", "userid": "kc-sub-linked-002"}],
		)
		cls._create_user(_CUSTOM_PROP_USER, "Custom Prop User", roles=["System Manager"])
		cls._create_user(_WEBSITE_USER, "OAuth Website", user_type="Website User")
		cls._create_user(_DISABLED_USER, "OAuth Disabled", enabled=0)
		cls._ensure_maximus_social_login_key()
		frappe.db.commit()

	@classmethod
	def tearDownClass(cls):
		cls._set_system_setting("disable_user_pass_login", cls._orig_disable_user_pass_login or 0)
		cls._cleanup_fixtures()
		frappe.db.commit()
		super().tearDownClass()

	@classmethod
	def _cleanup_fixtures(cls):
		frappe.set_user("Administrator")
		for email in (
			_ADMIN_USER,
			_LINKED_ADMIN_USER,
			_CUSTOM_PROP_USER,
			_WEBSITE_USER,
			_DISABLED_USER,
			_UNKNOWN_USER,
		):
			if frappe.db.exists("User", email):
				frappe.delete_doc("User", email, force=True, ignore_permissions=True)
		frappe.db.delete("Activity Log", {"user": ("in", [
			_ADMIN_USER,
			_LINKED_ADMIN_USER,
			_CUSTOM_PROP_USER,
			_WEBSITE_USER,
			_DISABLED_USER,
			_UNKNOWN_USER,
		])})
		frappe.db.sql(
			"DELETE FROM `tabUser Social Login` WHERE parent IN ('Administrator', 'Guest') AND provider = 'maximus'"
		)
		if frappe.db.exists("Social Login Key", "maximus"):
			frappe.delete_doc("Social Login Key", "maximus", force=True, ignore_permissions=True)

	@classmethod
	def _create_user(
		cls,
		email: str,
		first_name: str,
		*,
		enabled: int = 1,
		user_type: str = "System User",
		roles: list[str] | None = None,
		social_logins: list[dict[str, str]] | None = None,
		password: str | None = None,
	):
		doc = frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": first_name,
				"enabled": enabled,
				"user_type": user_type,
				"send_welcome_email": 0,
				"roles": [{"role": r} for r in (roles or [])],
				"social_logins": social_logins or [],
			}
		).insert(ignore_permissions=True)
		if password:
			set_raw_password(doc.name, password)
		return doc

	@classmethod
	def _ensure_maximus_social_login_key(cls):
		key = frappe.get_doc(
			{
				"doctype": "Social Login Key",
				"social_login_provider": "Custom",
				"provider_name": "Maximus",
				"enable_social_login": 1,
				"sign_ups": "Deny",
				"client_id": "tenant-web-pr16-test",
				"client_secret": "pr16-maximus-client-secret-sentinel",
				"custom_base_url": 1,
				"base_url": "https://auth.example.invalid/realms/maximus",
				"authorize_url": "/protocol/openid-connect/auth",
				"access_token_url": "/protocol/openid-connect/token",
				"api_endpoint": "/protocol/openid-connect/userinfo",
				"redirect_url": "/api/method/frappe.integrations.oauth2_logins.custom/maximus",
				"user_id_property": "sub",
			}
		).insert(ignore_permissions=True)
		# Match production label relabelling while preserving name == "maximus".
		key.db_set("provider_name", r"MAX\MUS")
		return key

	@staticmethod
	def _set_system_setting(fieldname: str, value) -> None:
		frappe.db.set_single_value("System Settings", fieldname, value)
		if hasattr(frappe.local, "system_settings"):
			delattr(frappe.local, "system_settings")
		clear_system_settings_cache()

	def setUp(self):
		super().setUp()
		self._saved_locals = {}
		self._absent_locals = []
		for attr in (
			"request",
			"request_ip",
			"form_dict",
			"response",
			"cookie_manager",
			"login_manager",
			"session",
			"session_obj",
			"message",
		):
			if hasattr(frappe.local, attr):
				self._saved_locals[attr] = getattr(frappe.local, attr)
			else:
				self._absent_locals.append(attr)
		self.addCleanup(self._restore_state)
		self._clear_test_activity_logs()

	def _restore_state(self):
		frappe.flags.read_only = False
		frappe.db.rollback()
		frappe.set_user("Administrator")
		for email in (_ADMIN_USER, _LINKED_ADMIN_USER, _CUSTOM_PROP_USER, _WEBSITE_USER):
			clear_sessions(user=email, force=True)
		frappe.db.sql(
			"DELETE FROM `tabUser Social Login` WHERE parent IN (%s, %s, %s, 'Administrator', 'Guest')",
			(_ADMIN_USER, _CUSTOM_PROP_USER, _WEBSITE_USER),
		)
		if frappe.db.exists("Social Login Key", "maximus"):
			frappe.db.set_value("Social Login Key", "maximus", "user_id_property", "sub")
		self._clear_test_activity_logs()
		frappe.db.commit()
		for attr, value in self._saved_locals.items():
			setattr(frappe.local, attr, value)
		for attr in self._absent_locals:
			if hasattr(frappe.local, attr):
				delattr(frappe.local, attr)
		frappe.set_user("Administrator")
		frappe.clear_messages()

	@staticmethod
	def _clear_test_activity_logs():
		frappe.db.sql(
			"DELETE FROM `tabActivity Log` WHERE user IN (%s, %s, %s, %s, %s, %s) "
			"OR SUBSTR(subject, 1, %s) = %s",
			(
				_ADMIN_USER,
				_LINKED_ADMIN_USER,
				_CUSTOM_PROP_USER,
				_WEBSITE_USER,
				_DISABLED_USER,
				_UNKNOWN_USER,
				len(_MAXIMUS_PREFIX),
				_MAXIMUS_PREFIX,
			),
		)
		frappe.db.commit()

	def _start_guest_oauth_request(self, path: str = "/api/method/frappe.integrations.oauth2_logins.custom/maximus"):
		frappe.local.form_dict = frappe._dict()
		frappe.local.response = frappe._dict()
		frappe.local.message = ""
		set_request(method="GET", path=path)
		frappe.local.request_ip = "127.0.0.96"
		frappe.local.cookie_manager = CookieManager()
		frappe.local.login_manager = LoginManager()
		frappe.set_user("Guest")

	@staticmethod
	def _maximus_activity_rows(user: str | None = None) -> list[frappe._dict]:
		conditions = ["SUBSTR(subject, 1, %s) = %s"]
		values: list[object] = [len(_MAXIMUS_PREFIX), _MAXIMUS_PREFIX]
		if user is not None:
			conditions.append("user = %s")
			values.append(user)
		return frappe.db.sql(
			"SELECT name, user, operation, status, subject, content, reference_doctype, reference_name, creation "
			f"FROM `tabActivity Log` WHERE {' AND '.join(conditions)} ORDER BY creation DESC",
			tuple(values),
			as_dict=True,
		)

	def test_capability_sentinel_exposed(self):
		self.assertIs(getattr(oauth_module, "OAUTH_SIGNIN_ACTIVITY_LOG", None), True)

	def test_maximus_first_link_oauth_login_records_activity_log_and_matches_siteops_sql(self):
		self._start_guest_oauth_request()
		sub = "kc-sub-admin-first-001"
		state = create_oauth_state("/desk")

		login_oauth_user(
			{"email": _ADMIN_USER, "sub": sub, "email_verified": True, "given_name": "OAuth"},
			provider="maximus",
			state=state,
		)

		self.assertEqual(frappe.session.user, _ADMIN_USER)
		linked_userid = frappe.db.get_value(
			"User Social Login",
			{"parent": _ADMIN_USER, "parenttype": "User", "parentfield": "social_logins", "provider": "maximus"},
			"userid",
		)
		self.assertEqual(linked_userid, sub)

		rows = self._maximus_activity_rows(_ADMIN_USER)
		self.assertEqual(len(rows), 1, f"Expected 1 MAX\\MUS Activity Log row, got: {rows}")
		row = rows[0]
		expected_subject = f"MAX\\MUS sign-in link (maximus:{linked_userid})"
		self.assertEqual(row.user, _ADMIN_USER)
		self.assertEqual(row.operation, "Login")
		self.assertEqual(row.status, "Success")
		self.assertFalse(row.reference_doctype)
		self.assertFalse(row.reference_name)
		self.assertEqual(row.subject, expected_subject)

		# Verify exact SiteOps parameterized and literal SQL queries return the row.
		param_matches = frappe.db.sql(
			_SITEOPS_ADMIN_SIGNIN_SQL, (len(_MAXIMUS_PREFIX), _MAXIMUS_PREFIX)
		)
		self.assertTrue(
			any(u == _ADMIN_USER and subj == expected_subject and created for u, subj, created in param_matches),
			f"Parameterized SiteOps SQL did not match: {param_matches}",
		)
		literal_matches = frappe.db.sql(_SITEOPS_ADMIN_SIGNIN_LITERAL_SQL)
		self.assertTrue(
			any(u == _ADMIN_USER and subj == expected_subject and created for u, subj, created in literal_matches),
			f"Literal SiteOps SQL did not match: {literal_matches}",
		)

	def test_maximus_linked_user_login_via_oauth2_records_activity_log(self):
		self._start_guest_oauth_request()
		sub = "kc-sub-linked-002"
		mock_session = MagicMock()
		mock_session.get.return_value = MagicMock(
			status_code=200,
			json=MagicMock(
				return_value={
					"email": _LINKED_ADMIN_USER.upper(),
					"sub": sub,
					"email_verified": True,
					"given_name": "Linked",
				}
			),
		)

		with patch.object(OAuth2Service, "get_auth_session", return_value=mock_session):
			login_via_oauth2("maximus", "dummy-oauth-code", create_oauth_state("/desk"))

		self.assertEqual(frappe.session.user, _LINKED_ADMIN_USER)
		rows = self._maximus_activity_rows(_LINKED_ADMIN_USER)
		self.assertEqual(len(rows), 1, f"Expected 1 MAX\\MUS Activity Log row, got: {rows}")
		row = rows[0]
		self.assertEqual(row.user, _LINKED_ADMIN_USER)
		self.assertEqual(row.operation, "Login")
		self.assertEqual(row.status, "Success")
		self.assertFalse(row.reference_doctype)
		self.assertFalse(row.reference_name)
		self.assertEqual(row.subject, f"MAX\\MUS sign-in link (maximus:{sub})")

	def test_maximus_custom_user_id_property_matches_social_login_userid(self):
		frappe.db.set_value("Social Login Key", "maximus", "user_id_property", "maximus_uid")
		frappe.db.commit()
		self._start_guest_oauth_request()
		custom_uid = "custom-uid-987"

		login_oauth_user(
			{
				"email": _CUSTOM_PROP_USER,
				"sub": "ignored-default-sub",
				"maximus_uid": custom_uid,
				"email_verified": True,
			},
			provider="maximus",
			state=create_oauth_state("/desk"),
		)

		self.assertEqual(frappe.session.user, _CUSTOM_PROP_USER)
		linked_userid = frappe.db.get_value(
			"User Social Login",
			{"parent": _CUSTOM_PROP_USER, "provider": "maximus"},
			"userid",
		)
		self.assertEqual(linked_userid, custom_uid)

		rows = self._maximus_activity_rows(_CUSTOM_PROP_USER)
		self.assertEqual(len(rows), 1, f"Expected 1 MAX\\MUS Activity Log row, got: {rows}")
		self.assertEqual(rows[0].status, "Success")
		self.assertEqual(rows[0].operation, "Login")
		self.assertEqual(rows[0].subject, f"MAX\\MUS sign-in link (maximus:{custom_uid})")

	def test_maximus_non_admin_user_records_activity_log(self):
		self._start_guest_oauth_request()
		sub = "kc-sub-web-003"

		login_oauth_user(
			{"email": _WEBSITE_USER, "sub": sub, "email_verified": True},
			provider="maximus",
			state=create_oauth_state("/me"),
		)

		self.assertEqual(frappe.session.user, _WEBSITE_USER)
		rows = self._maximus_activity_rows(_WEBSITE_USER)
		self.assertEqual(len(rows), 1, f"Expected 1 MAX\\MUS Activity Log row for Website User, got: {rows}")
		self.assertEqual(rows[0].operation, "Login")
		self.assertEqual(rows[0].status, "Success")
		self.assertEqual(rows[0].subject, f"MAX\\MUS sign-in link (maximus:{sub})")

	def test_maximus_trims_userid_in_activity_log(self):
		self._start_guest_oauth_request()
		login_oauth_user(
			{"email": _LINKED_ADMIN_USER, "sub": "  kc-sub-linked-002  ", "email_verified": True},
			provider="maximus",
			state=create_oauth_state("/desk"),
		)

		self.assertEqual(frappe.session.user, _LINKED_ADMIN_USER)
		rows = self._maximus_activity_rows(_LINKED_ADMIN_USER)
		self.assertEqual(len(rows), 1, f"Expected trimmed MAX\\MUS Activity Log row, got: {rows}")
		self.assertEqual(rows[0].status, "Success")
		self.assertEqual(rows[0].subject, "MAX\\MUS sign-in link (maximus:kc-sub-linked-002)")

	def test_maximus_empty_or_missing_userid_emits_no_maximus_activity_log(self):
		for bad_claims in (
			{"email": _LINKED_ADMIN_USER, "sub": "", "email_verified": True},
			{"email": _LINKED_ADMIN_USER, "sub": "   ", "email_verified": True},
			{"email": _LINKED_ADMIN_USER, "email_verified": True},
		):
			with self.subTest(bad_claims=bad_claims):
				self._clear_test_activity_logs()
				self._start_guest_oauth_request()
				login_oauth_user(bad_claims, provider="maximus", state=create_oauth_state("/desk"))
				self.assertEqual(frappe.session.user, _LINKED_ADMIN_USER)
				self.assertEqual(self._maximus_activity_rows(_LINKED_ADMIN_USER), [])

	def test_non_maximus_providers_do_not_emit_maximus_activity_log(self):
		for provider, claims in (
			("google", {"email": _ADMIN_USER, "id": "google-sub-111", "email_verified": True}),
			("github", {"email": _ADMIN_USER, "id": "github-sub-222", "login": "ghadmin", "email_verified": True}),
		):
			with self.subTest(provider=provider):
				self._clear_test_activity_logs()
				self._start_guest_oauth_request(
					path=f"/api/method/frappe.integrations.oauth2_logins.login_via_{provider}"
				)
				login_oauth_user(claims, provider=provider, state=create_oauth_state("/desk"))
				self.assertEqual(frappe.session.user, _ADMIN_USER)
				self.assertEqual(self._maximus_activity_rows(), [])

	def test_refused_or_failed_maximus_oauth_login_emits_no_activity_log(self):
		# 1. Disabled user -> update_oauth_user returns False.
		self._start_guest_oauth_request()
		login_oauth_user(
			{"email": _DISABLED_USER, "sub": "kc-sub-disabled", "email_verified": True},
			provider="maximus",
			state=create_oauth_state("/desk"),
		)
		self.assertEqual(frappe.session.user, "Guest")
		self.assertEqual(self._maximus_activity_rows(), [])

		# 2. Unknown user with sign_ups="Deny" -> SignupDisabledError (403).
		self._start_guest_oauth_request()
		login_oauth_user(
			{"email": _UNKNOWN_USER, "sub": "kc-sub-unknown", "email_verified": True},
			provider="maximus",
			state=create_oauth_state("/desk"),
		)
		self.assertEqual(frappe.session.user, "Guest")
		self.assertEqual(frappe.local.response.get("http_status_code"), 403)
		self.assertEqual(self._maximus_activity_rows(), [])

		# 3. on_social_login hook raises PermissionError.
		self._start_guest_oauth_request()
		with self.patch_hooks({"on_social_login": [f"{__name__}._refuse_on_social_login"]}):
			with self.assertRaises(frappe.PermissionError):
				login_oauth_user(
					{"email": _LINKED_ADMIN_USER, "sub": "kc-sub-linked-002", "email_verified": True},
					provider="maximus",
					state=create_oauth_state("/desk"),
				)
		self.assertEqual(frappe.session.user, "Guest")
		self.assertEqual(self._maximus_activity_rows(), [])

		# 4. Forged state token -> HTTP 417.
		self._start_guest_oauth_request()
		login_oauth_user(
			{"email": _LINKED_ADMIN_USER, "sub": "kc-sub-linked-002", "email_verified": True},
			provider="maximus",
			state="forged-state-token",
		)
		self.assertEqual(frappe.session.user, "Guest")
		self.assertEqual(frappe.local.response.get("http_status_code"), 417)
		self.assertEqual(self._maximus_activity_rows(), [])

		# 5. login_as raises AuthenticationError -> no Activity Log written.
		self._start_guest_oauth_request()
		with patch.object(
			LoginManager,
			"login_as",
			side_effect=frappe.AuthenticationError("blocked by post-login check"),
		):
			with self.assertRaises(frappe.AuthenticationError):
				login_oauth_user(
					{"email": _LINKED_ADMIN_USER, "sub": "kc-sub-linked-002", "email_verified": True},
					provider="maximus",
					state=create_oauth_state("/desk"),
				)
		self.assertEqual(self._maximus_activity_rows(), [])

	def test_standard_users_administrator_and_guest_excluded(self):
		for standard_user in ("Administrator", "Guest"):
			with self.subTest(standard_user=standard_user):
				self._clear_test_activity_logs()
				self._start_guest_oauth_request()
				with (
					patch.object(oauth_module, "update_oauth_user", return_value=None),
					patch.object(LoginManager, "login_as", return_value=None),
				):
					login_oauth_user(
						{"email": standard_user, "sub": f"kc-sub-{standard_user.lower()}"},
						provider="maximus",
						state=create_oauth_state("/desk"),
					)
				self.assertEqual(self._maximus_activity_rows(), [])

	def test_password_login_does_not_emit_maximus_activity_log(self):
		self._set_system_setting("disable_user_pass_login", 0)
		frappe.local.form_dict = frappe._dict(
			{"cmd": "login", "sid": "Guest", "usr": _ADMIN_USER, "pwd": _TEST_PASSWORD}
		)
		frappe.local.response = frappe._dict()
		set_request(method="POST", path="/api/method/login")
		frappe.local.request_ip = "127.0.0.97"
		frappe.local.cookie_manager = CookieManager()
		frappe.local.login_manager = LoginManager()

		self.assertEqual(frappe.session.user, _ADMIN_USER)
		login_logs = frappe.get_all(
			"Activity Log",
			filters={"user": _ADMIN_USER, "operation": "Login", "status": "Success"},
			fields=["subject"],
		)
		self.assertTrue(login_logs, "Expected standard LoginManager Activity Log entry")
		self.assertEqual(self._maximus_activity_rows(_ADMIN_USER), [])

	def test_activity_log_never_leaks_oauth_tokens_or_secrets(self):
		self._start_guest_oauth_request()
		sub = "kc-sub-linked-002"
		secret_code = "dummy-oauth-code-9f8e7d6c"
		state = create_oauth_state("/desk")
		access_tok = "dummy-access-tok-payload-9a8b"
		id_tok = "dummy-id-tok-payload-7c6d"
		refresh_tok = "dummy-refresh-tok-payload-5e4f"
		client_secret = frappe.get_doc("Social Login Key", "maximus").get_password("client_secret")

		mock_session = MagicMock()
		mock_session.get.return_value = MagicMock(
			status_code=200,
			json=MagicMock(
				return_value={
					"email": _LINKED_ADMIN_USER,
					"sub": sub,
					"email_verified": True,
					"access_token": access_tok,
					"id_token": id_tok,
					"refresh_token": refresh_tok,
				}
			),
		)

		with patch.object(OAuth2Service, "get_auth_session", return_value=mock_session):
			login_via_oauth2("maximus", secret_code, state)

		rows = self._maximus_activity_rows(_LINKED_ADMIN_USER)
		self.assertEqual(len(rows), 1)
		all_logs = frappe.get_all(
			"Activity Log",
			filters={"user": _LINKED_ADMIN_USER},
			fields=["subject", "content"],
		)
		secrets = (secret_code, state, client_secret, access_tok, id_tok, refresh_tok)
		for log in all_logs:
			combined = f"{log.subject or ''}\n{log.content or ''}"
			for secret in secrets:
				self.assertNotIn(secret, combined)

	def test_maximus_first_link_whitespace_userid_normalized_in_social_login_and_activity_log(self):
		self.assertIsNone(
			frappe.db.get_value(
				"User Social Login",
				{"parent": _ADMIN_USER, "provider": "maximus"},
				"userid",
			)
		)
		self._start_guest_oauth_request()
		login_oauth_user(
			{"email": _ADMIN_USER, "sub": "  sub-1  ", "email_verified": True},
			provider="maximus",
			state=create_oauth_state("/desk"),
		)

		self.assertEqual(frappe.session.user, _ADMIN_USER)
		linked_userid = frappe.db.get_value(
			"User Social Login",
			{
				"parent": _ADMIN_USER,
				"parenttype": "User",
				"parentfield": "social_logins",
				"provider": "maximus",
			},
			"userid",
		)
		self.assertEqual(linked_userid, "sub-1")

		rows = self._maximus_activity_rows(_ADMIN_USER)
		self.assertEqual(len(rows), 1, f"Expected 1 MAX\\MUS Activity Log row, got: {rows}")
		row = rows[0]
		expected_subject = f"{_MAXIMUS_PREFIX} (maximus:{linked_userid})"
		self.assertEqual(row.operation, "Login")
		self.assertEqual(row.status, "Success")
		self.assertEqual(row.subject, "MAX\\MUS sign-in link (maximus:sub-1)")
		self.assertEqual(row.subject, expected_subject)

		# Exact SiteOps parameterized SQL + _matches_signin_subject parity.
		param_matches = frappe.db.sql(
			_SITEOPS_ADMIN_SIGNIN_SQL, (len(_MAXIMUS_PREFIX), _MAXIMUS_PREFIX)
		)
		self.assertTrue(
			any(u == _ADMIN_USER and subj == expected_subject and created for u, subj, created in param_matches),
			f"Parameterized SiteOps SQL did not match trimmed userid: {param_matches}",
		)

	def test_maximus_first_link_empty_whitespace_or_missing_userid_persists_no_social_login(self):
		for bad_claims in (
			{"email": _ADMIN_USER, "sub": "", "email_verified": True},
			{"email": _ADMIN_USER, "sub": "   ", "email_verified": True},
			{"email": _ADMIN_USER, "email_verified": True},
		):
			with self.subTest(bad_claims=bad_claims):
				frappe.db.sql(
					"DELETE FROM `tabUser Social Login` WHERE parent = %s AND provider = 'maximus'",
					(_ADMIN_USER,),
				)
				self._clear_test_activity_logs()
				self._start_guest_oauth_request()

				login_oauth_user(bad_claims, provider="maximus", state=create_oauth_state("/desk"))

				self.assertEqual(frappe.session.user, _ADMIN_USER)
				social_rows = frappe.get_all(
					"User Social Login",
					filters={"parent": _ADMIN_USER, "provider": "maximus"},
					fields=["userid"],
				)
				self.assertEqual(social_rows, [], f"Expected no blank User Social Login row, got: {social_rows}")
				self.assertEqual(self._maximus_activity_rows(_ADMIN_USER), [])

	def test_maximus_rejects_control_and_format_chars_in_userid(self):
		for bad_sub in (
			"sub-1\nforged",
			"sub-1\rforged",
			"sub-1\x00forged",
			"sub-1\u200bforged",
		):
			with self.subTest(bad_sub=bad_sub):
				frappe.db.sql(
					"DELETE FROM `tabUser Social Login` WHERE parent = %s AND provider = 'maximus'",
					(_ADMIN_USER,),
				)
				self._clear_test_activity_logs()
				self._start_guest_oauth_request()

				login_oauth_user(
					{"email": _ADMIN_USER, "sub": bad_sub, "email_verified": True},
					provider="maximus",
					state=create_oauth_state("/desk"),
				)

				self.assertEqual(frappe.session.user, _ADMIN_USER)
				social_rows = frappe.get_all(
					"User Social Login",
					filters={"parent": _ADMIN_USER, "provider": "maximus"},
					fields=["userid"],
				)
				self.assertEqual(
					social_rows,
					[],
					f"Expected no dirty User Social Login row for {bad_sub!r}, got: {social_rows}",
				)
				self.assertEqual(self._maximus_activity_rows(_ADMIN_USER), [])

	def test_maximus_read_only_mode_skips_activity_log_without_raising(self):
		self._start_guest_oauth_request()
		orig_login_as = LoginManager.login_as

		def _login_as_then_enter_read_only(manager, user, *args, **kwargs):
			orig_login_as(manager, user, *args, **kwargs)
			frappe.flags.read_only = True
			# Start a genuine MariaDB READ ONLY transaction so any subsequent DB
			# write raises frappe.InReadOnlyMode instead of silently succeeding.
			frappe.db.commit()

		orig_logger = frappe.logger
		mock_oauth_logger = MagicMock()

		def _route_logger(module=None, *args, **kwargs):
			if module == "oauth":
				return mock_oauth_logger
			return orig_logger(module, *args, **kwargs)

		try:
			with (
				patch.object(
					LoginManager, "login_as", autospec=True, side_effect=_login_as_then_enter_read_only
				),
				patch.object(frappe, "logger", side_effect=_route_logger),
			):
				login_oauth_user(
					{"email": _LINKED_ADMIN_USER, "sub": "kc-sub-linked-002", "email_verified": True},
					provider="maximus",
					state=create_oauth_state("/desk"),
				)
		finally:
			frappe.flags.read_only = False
			frappe.db.rollback()

		self.assertEqual(frappe.session.user, _LINKED_ADMIN_USER)
		self.assertEqual(frappe.local.response.get("type"), "redirect")
		self.assertEqual(self._maximus_activity_rows(_LINKED_ADMIN_USER), [])
		mock_oauth_logger.error.assert_not_called()

	def test_maximus_activity_log_failure_is_non_fatal_rolls_back_and_preserves_session(self):
		orig_insert = ActivityLog.insert
		orig_logger = frappe.logger
		client_secret = frappe.get_doc("Social Login Key", "maximus").get_password("client_secret")

		def _deadlock_after_partial_write(doc, *args, **kwargs):
			res = orig_insert(doc, *args, **kwargs)
			if (doc.subject or "").startswith(_MAXIMUS_PREFIX):
				raise frappe.QueryDeadlockError("simulated deadlock after partial Activity Log write")
			return res

		def _db_error_before_write(doc, *args, **kwargs):
			if (doc.subject or "").startswith(_MAXIMUS_PREFIX):
				raise RuntimeError("simulated database write failure")
			return orig_insert(doc, *args, **kwargs)

		for case_name, failing_insert, expected_exc_name in (
			("deadlock_after_partial_write", _deadlock_after_partial_write, "QueryDeadlockError"),
			("db_error_before_write", _db_error_before_write, "RuntimeError"),
		):
			with self.subTest(case=case_name):
				clear_sessions(user=_LINKED_ADMIN_USER, force=True)
				self._clear_test_activity_logs()
				self._start_guest_oauth_request()

				secret_code = f"dummy-oauth-code-{case_name}-9f8e"
				state = create_oauth_state("/desk")
				access_tok = f"dummy-access-tok-{case_name}-9a8b"
				id_tok = f"dummy-id-tok-{case_name}-7c6d"
				refresh_tok = f"dummy-refresh-tok-{case_name}-5e4f"

				mock_session = MagicMock()
				mock_session.get.return_value = MagicMock(
					status_code=200,
					json=MagicMock(
						return_value={
							"email": _LINKED_ADMIN_USER,
							"sub": "kc-sub-linked-002",
							"email_verified": True,
							"access_token": access_tok,
							"id_token": id_tok,
							"refresh_token": refresh_tok,
						}
					),
				)

				mock_oauth_logger = MagicMock()

				def _route_logger(module=None, *args, **kwargs):
					if module == "oauth":
						return mock_oauth_logger
					return orig_logger(module, *args, **kwargs)

				with (
					patch.object(OAuth2Service, "get_auth_session", return_value=mock_session),
					patch.object(ActivityLog, "insert", autospec=True, side_effect=failing_insert),
					patch.object(frappe, "logger", side_effect=_route_logger),
				):
					login_via_oauth2("maximus", secret_code, state)

				self.assertEqual(frappe.session.user, _LINKED_ADMIN_USER)
				self.assertEqual(frappe.local.response.get("type"), "redirect")
				self.assertTrue(frappe.local.session.sid)
				self.assertTrue(
					frappe.db.sql(
						"SELECT user FROM `tabSessions` WHERE sid = %s AND user = %s",
						(hash_sid(frappe.local.session.sid), _LINKED_ADMIN_USER),
					),
					"Expected authenticated session to stay committed in tabSessions",
				)
				self.assertEqual(
					self._maximus_activity_rows(_LINKED_ADMIN_USER),
					[],
					"Expected failed/partial MAX\\MUS Activity Log write to be rolled back cleanly",
				)
				login_logs = frappe.get_all(
					"Activity Log",
					filters={"user": _LINKED_ADMIN_USER, "operation": "Login", "status": "Success"},
					fields=["subject"],
				)
				self.assertTrue(
					login_logs,
					"Expected standard LoginManager Activity Log entry to survive secondary rollback",
				)
				mock_oauth_logger.error.assert_called_once()
				call_args = mock_oauth_logger.error.call_args
				logged = (
					call_args.args[0] % call_args.args[1:]
					if len(call_args.args) > 1
					else str(call_args.args[0])
				)
				self.assertIn("maximus", logged)
				self.assertIn(_LINKED_ADMIN_USER, logged)
				self.assertIn(expected_exc_name, logged)
				for secret in (secret_code, state, client_secret, access_tok, id_tok, refresh_tok):
					self.assertNotIn(secret, logged)
