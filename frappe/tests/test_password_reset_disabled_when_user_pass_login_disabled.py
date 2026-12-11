# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# License: MIT. See LICENSE
"""Security tests ensuring password reset and password-update flows are blocked
whenever ``System Settings.disable_user_pass_login`` is enabled.

When password login is disabled (for example on central-login SSO sites),
unauthenticated callers must not be able to request password reset emails or
redeem a password-reset key to obtain a Desk session via ``login_as``.
"""

from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

import frappe
import frappe.core.doctype.user.user as user_module
from frappe.auth import CookieManager, LoginManager, validate_auth
from frappe.core.doctype.system_settings.system_settings import clear_system_settings_cache
from frappe.core.doctype.user.user import (
	change_password,
	generate_keys,
	reset_password,
	update_password,
)
from frappe.sessions import clear_sessions, hash_sid
from frappe.tests import IntegrationTestCase
from frappe.utils import set_request
from frappe.utils.data import sha256_hash
from frappe.utils.password import check_password
from frappe.utils.password import update_password as set_raw_password
from frappe.website.serve import get_response, get_response_content
from frappe.www import update_password as update_password_page

_TEST_USER = "p11-reset-gate-user@example.invalid"
_DISABLED_USER = "p11-reset-gate-disabled@example.invalid"
_NEW_USER = "p11-reset-gate-new@example.invalid"
_NONEXISTENT_USER = "p11-reset-gate-nonexistent@example.invalid"
_INITIAL_PASSWORD = "Initial_Pass_91!Az"


class TestPasswordResetDisabledWhenUserPassLoginDisabled(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls._orig_disable_user_pass_login = frappe.db.get_single_value(
			"System Settings", "disable_user_pass_login"
		)
		cls._orig_password_reset_limit = frappe.db.get_single_value("System Settings", "password_reset_limit")
		cls._set_system_setting("disable_user_pass_login", 0)
		cls._set_system_setting("password_reset_limit", 50)
		cls._cleanup_test_users()

		user = frappe.get_doc(
			{
				"doctype": "User",
				"email": _TEST_USER,
				"first_name": "Reset Gate",
				"enabled": 1,
				"send_welcome_email": 0,
				"roles": [{"role": "System Manager"}],
			}
		).insert(ignore_permissions=True)
		set_raw_password(user.name, _INITIAL_PASSWORD)

		disabled_user = frappe.get_doc(
			{
				"doctype": "User",
				"email": _DISABLED_USER,
				"first_name": "Disabled Gate",
				"enabled": 0,
				"send_welcome_email": 0,
			}
		).insert(ignore_permissions=True)
		set_raw_password(disabled_user.name, _INITIAL_PASSWORD)
		frappe.db.commit()

	@classmethod
	def tearDownClass(cls):
		cls._set_system_setting("disable_user_pass_login", cls._orig_disable_user_pass_login or 0)
		cls._set_system_setting("password_reset_limit", cls._orig_password_reset_limit or 3)
		cls._cleanup_test_users()
		frappe.db.commit()
		super().tearDownClass()

	@classmethod
	def _cleanup_test_users(cls):
		for email in (_TEST_USER, _DISABLED_USER, _NEW_USER):
			if frappe.db.exists("User", email):
				frappe.delete_doc("User", email, force=True, ignore_permissions=True)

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
			"rate_limiter",
		):
			if hasattr(frappe.local, attr):
				self._saved_locals[attr] = getattr(frappe.local, attr)
			else:
				self._absent_locals.append(attr)
		self.addCleanup(self._restore_state)

		# Ensure deterministic baseline for each test
		self._set_system_setting("disable_user_pass_login", 0)
		set_raw_password(_TEST_USER, _INITIAL_PASSWORD)
		frappe.db.set_value(
			"User",
			_TEST_USER,
			{"reset_password_key": "", "last_reset_password_key_generated_on": None},
		)
		frappe.clear_messages()

	def _restore_state(self):
		self._set_system_setting("disable_user_pass_login", 0)
		if frappe.db.exists("User", _NEW_USER):
			frappe.delete_doc("User", _NEW_USER, force=True, ignore_permissions=True)
		clear_sessions(user=_TEST_USER, force=True)
		for attr, value in self._saved_locals.items():
			setattr(frappe.local, attr, value)
		for attr in self._absent_locals:
			if hasattr(frappe.local, attr):
				delattr(frappe.local, attr)
		frappe.set_user("Administrator")
		frappe.clear_messages()

	def _start_guest_request(self, method="POST", path="/api/method/frappe.core.doctype.user.user.reset_password"):
		frappe.local.form_dict = frappe._dict()
		frappe.local.response = frappe._dict()
		set_request(method=method, path=path)
		frappe.local.request_ip = "127.0.0.91"
		frappe.local.cookie_manager = CookieManager()
		frappe.local.login_manager = LoginManager()
		frappe.set_user("Guest")
		self.assertEqual(frappe.session.user, "Guest")

	def test_feature_probe_constant_is_exposed(self):
		self.assertIs(
			getattr(user_module, "PASSWORD_RESET_DISABLED_WHEN_USER_PASS_LOGIN_DISABLED", None),
			True,
		)

	def test_guest_reset_password_refused_and_non_enumerating(self):
		self._set_system_setting("disable_user_pass_login", 1)
		self._start_guest_request()

		sentinel_key = sha256_hash("pre-existing-sentinel-key")
		frappe.db.set_value("User", _TEST_USER, "reset_password_key", sentinel_key)

		errors = {}
		with patch.object(user_module.frappe, "sendmail") as sendmail:
			for candidate in (_TEST_USER, "Administrator", _DISABLED_USER, _NONEXISTENT_USER):
				frappe.clear_messages()
				with self.assertRaises(frappe.PermissionError) as ctx:
					reset_password(user=candidate)
				errors[candidate] = str(ctx.exception)

		# Zero user-enumeration oracle: identical refusal across all user states.
		self.assertEqual(len(set(errors.values())), 1, f"Refusal messages differed: {errors}")
		self.assertTrue(errors[_TEST_USER])
		sendmail.assert_not_called()
		# Must not create or overwrite reset_password_key.
		self.assertEqual(
			frappe.db.get_value("User", _TEST_USER, "reset_password_key"),
			sentinel_key,
		)

	def test_validate_reset_password_and_internal_reset_refused(self):
		self._set_system_setting("disable_user_pass_login", 1)
		user_doc = frappe.get_doc("User", _TEST_USER)

		with self.assertRaises(frappe.PermissionError):
			user_doc.validate_reset_password()

		with patch.object(user_module.frappe, "sendmail") as sendmail:
			with self.assertRaises(frappe.PermissionError):
				user_doc._reset_password(send_email=True)

		sendmail.assert_not_called()
		self.assertFalse(frappe.db.get_value("User", _TEST_USER, "reset_password_key"))

	def test_guest_update_password_with_pre_existing_valid_key_refused_and_no_session(self):
		# Mint a genuine reset key BEFORE disable_user_pass_login is turned on.
		user_doc = frappe.get_doc("User", _TEST_USER)
		link = user_doc._reset_password(send_email=False)
		pre_existing_key = parse_qs(urlparse(link).query)["key"][0]
		stored_key_hash = frappe.db.get_value("User", _TEST_USER, "reset_password_key")
		self.assertEqual(stored_key_hash, sha256_hash(pre_existing_key))

		# Create a pre-existing session to prove logout_all_sessions=1 does not run on refusal.
		frappe.local.form_dict = frappe._dict()
		frappe.local.response = frappe._dict()
		set_request(method="GET", path="/")
		frappe.local.request_ip = "127.0.0.92"
		frappe.local.cookie_manager = CookieManager()
		frappe.local.login_manager = LoginManager()
		frappe.local.login_manager.login_as(_TEST_USER)
		existing_sid_hash = hash_sid(frappe.local.session.sid)
		self.assertTrue(
			frappe.db.sql("SELECT user FROM tabSessions WHERE sid=%s", existing_sid_hash),
			"pre-existing session row must exist before update_password refusal test",
		)

		# Flip disable_user_pass_login = 1 after the reset key already exists.
		self._set_system_setting("disable_user_pass_login", 1)
		self._start_guest_request(
			method="POST", path="/api/method/frappe.core.doctype.user.user.update_password"
		)

		bypass_password = "Bypass_New_Pass_99!Qz"
		with self.assertRaises(frappe.PermissionError) as valid_key_ctx:
			update_password(new_password=bypass_password, logout_all_sessions=1, key=pre_existing_key)

		# Must NOT authenticate via login_as.
		self.assertEqual(frappe.session.user, "Guest")
		# Password must remain unchanged.
		self.assertEqual(check_password(_TEST_USER, _INITIAL_PASSWORD), _TEST_USER)
		with self.assertRaises(frappe.AuthenticationError):
			check_password(_TEST_USER, bypass_password)
		# Key and existing sessions must remain untouched (refusal precedes lookup/mutation).
		self.assertEqual(frappe.db.get_value("User", _TEST_USER, "reset_password_key"), stored_key_hash)
		self.assertTrue(
			frappe.db.sql("SELECT user FROM tabSessions WHERE sid=%s", existing_sid_hash),
			"refused update_password must not clear existing sessions",
		)

		# Invalid key must yield the exact same refusal (no key-validity oracle).
		with self.assertRaises(frappe.PermissionError) as invalid_key_ctx:
			update_password(new_password=bypass_password, logout_all_sessions=1, key="invalid-key-value")
		self.assertEqual(str(valid_key_ctx.exception), str(invalid_key_ctx.exception))
		self.assertEqual(frappe.session.user, "Guest")

	def test_update_password_with_old_password_refused(self):
		self._set_system_setting("disable_user_pass_login", 1)

		# Authenticated user attempting self-service old_password update is refused.
		frappe.local.form_dict = frappe._dict()
		frappe.local.response = frappe._dict()
		set_request(method="POST", path="/api/method/frappe.core.doctype.user.user.update_password")
		frappe.local.request_ip = "127.0.0.93"
		frappe.local.cookie_manager = CookieManager()
		frappe.local.login_manager = LoginManager()
		frappe.set_user(_TEST_USER)

		with self.assertRaises(frappe.PermissionError):
			update_password(new_password="Changed_Via_Old_99!Tx", old_password=_INITIAL_PASSWORD)
		self.assertEqual(check_password(_TEST_USER, _INITIAL_PASSWORD), _TEST_USER)

		# Guest attempting old_password update is also refused before credential checks.
		self._start_guest_request(
			method="POST", path="/api/method/frappe.core.doctype.user.user.update_password"
		)
		with self.assertRaises(frappe.PermissionError):
			update_password(new_password="Changed_Via_Old_99!Tx", old_password="wrong-password")
		self.assertEqual(frappe.session.user, "Guest")

	def test_update_password_web_page_refused(self):
		self._set_system_setting("disable_user_pass_login", 1)
		self._start_guest_request(method="GET", path="/update-password")

		with self.assertRaises(frappe.PermissionError):
			update_password_page.get_context(frappe._dict())

		resp = get_response("/update-password")
		self.assertEqual(resp.status_code, 403)

	def test_login_page_hides_forgot_password_and_me_hides_reset_link(self):
		self._set_system_setting("disable_user_pass_login", 1)

		self._start_guest_request(method="GET", path="/login")
		login_html = get_response_content("/login")
		self.assertNotIn('href="#forgot"', login_html)
		self.assertNotIn('id="forgot_email"', login_html)

		frappe.local.form_dict = frappe._dict()
		frappe.local.response = frappe._dict()
		set_request(method="GET", path="/me")
		frappe.local.request_ip = "127.0.0.94"
		frappe.set_user(_TEST_USER)
		me_html = get_response_content("/me")
		self.assertNotIn('href="/update-password"', me_html)

	def test_new_user_insert_with_welcome_email_succeeds_without_reset_key(self):
		self._set_system_setting("disable_user_pass_login", 1)
		frappe.set_user("Administrator")

		with patch.object(user_module.frappe, "sendmail") as sendmail:
			new_user = frappe.get_doc(
				{
					"doctype": "User",
					"email": _NEW_USER,
					"first_name": "SSO New User",
					"enabled": 1,
					"send_welcome_email": 1,
				}
			).insert(ignore_permissions=True)

		self.assertTrue(frappe.db.exists("User", new_user.name))
		self.assertFalse(frappe.db.get_value("User", new_user.name, "reset_password_key"))
		sendmail.assert_not_called()

	def test_admin_password_management_token_auth_and_login_as_unaffected(self):
		self._set_system_setting("disable_user_pass_login", 1)
		frappe.set_user("Administrator")

		# System Manager / User form new_password update remains allowed.
		user_doc = frappe.get_doc("User", _TEST_USER)
		user_doc.new_password = "Admin_Form_Pass_77!Kx"
		user_doc.save()
		self.assertEqual(check_password(_TEST_USER, "Admin_Form_Pass_77!Kx"), _TEST_USER)

		# Whitelisted System Manager change_password remains allowed.
		change_password(_TEST_USER, "Admin_Change_Pass_88!Lx", logout_all_sessions=0)
		self.assertEqual(check_password(_TEST_USER, "Admin_Change_Pass_88!Lx"), _TEST_USER)

		# Bench/CLI utility update_password remains allowed.
		set_raw_password(_TEST_USER, _INITIAL_PASSWORD)
		self.assertEqual(check_password(_TEST_USER, _INITIAL_PASSWORD), _TEST_USER)

		# API token auth remains unaffected.
		api_secret = generate_keys(_TEST_USER)["api_secret"]
		api_key = frappe.db.get_value("User", _TEST_USER, "api_key")
		env = EnvironBuilder(headers={"Authorization": f"token {api_key}:{api_secret}"}).get_environ()
		frappe.local.request = Request(env)
		frappe.local.request_ip = "127.0.0.95"
		frappe.local.login_manager = frappe._dict(user="Guest")
		frappe.set_user("Guest")
		validate_auth()
		self.assertEqual(frappe.session.user, _TEST_USER)

		# login_as (SSO social login / bench browse) remains unaffected.
		self._start_guest_request(method="GET", path="/")
		frappe.local.login_manager.login_as(_TEST_USER)
		self.assertEqual(frappe.session.user, _TEST_USER)

	def test_password_reset_and_update_work_normally_when_enabled(self):
		self._set_system_setting("disable_user_pass_login", 0)
		self._start_guest_request(
			method="POST", path="/api/method/frappe.core.doctype.user.user.reset_password"
		)

		with patch.object(user_module.frappe, "sendmail") as sendmail:
			mock_q = MagicMock()
			mock_q.name = "test-email-queue"
			sendmail.return_value = mock_q

			self.assertIsNone(reset_password(user=_TEST_USER))

		sendmail.assert_called_once()
		self.assertEqual(sendmail.call_args.kwargs["recipients"], _TEST_USER)
		link = sendmail.call_args.kwargs["args"]["link"]
		key = parse_qs(urlparse(link).query)["key"][0]
		self.assertTrue(frappe.db.get_value("User", _TEST_USER, "reset_password_key"))

		# Complete reset via update_password(key=...) as Guest -> updates password and logs in.
		new_pw = "Normal_Reset_Pass_55!Rx"
		self._start_guest_request(
			method="POST", path="/api/method/frappe.core.doctype.user.user.update_password"
		)
		redirect = update_password(new_password=new_pw, logout_all_sessions=1, key=key)
		self.assertEqual(redirect, "/desk")
		self.assertEqual(frappe.session.user, _TEST_USER)
		self.assertEqual(check_password(_TEST_USER, new_pw), _TEST_USER)
		self.assertFalse(frappe.db.get_value("User", _TEST_USER, "reset_password_key"))

		# Authenticated old_password update also works when enabled.
		update_password(new_password=_INITIAL_PASSWORD, old_password=new_pw)
		self.assertEqual(check_password(_TEST_USER, _INITIAL_PASSWORD), _TEST_USER)

		# Web pages render normally when enabled.
		self._start_guest_request(method="GET", path="/update-password")
		ctx = frappe._dict()
		update_password_page.get_context(ctx)
		self.assertTrue(ctx.no_breadcrumbs)
		self.assertEqual(get_response("/update-password").status_code, 200)

		self._start_guest_request(method="GET", path="/login")
		login_html = get_response_content("/login")
		self.assertIn('href="#forgot"', login_html)
		self.assertIn('id="forgot_email"', login_html)
