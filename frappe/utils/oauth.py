# Copyright (c) 2022, Frappe Technologies Pvt. Ltd. and Contributors
# License: MIT. See LICENSE

import json
import unicodedata
from collections.abc import Callable
from typing import TYPE_CHECKING
from urllib.parse import urlparse

import requests

import frappe
import frappe.utils
from frappe import _
from frappe.apps import get_default_path
from frappe.utils.password import get_decrypted_password
from frappe.website.utils import get_home_page

if TYPE_CHECKING:
	from frappe.core.doctype.user.user import User


class SignupDisabledError(frappe.PermissionError): ...


# Machine-readable capability flag indicating that successful MAX\MUS OAuth
# sign-ins record an Activity Log entry binding the user and OAuth subject.
OAUTH_SIGNIN_ACTIVITY_LOG = True


# Default for `login_oauth_user(redirect_to=)`: no caller has redeemed `state` yet.
_UNSET = object()


def build_oauth_url(base_url: str, url: str | None = None) -> str:
	"""
	Build a complete OAuth authorization URL.

	This helper constructs a full OAuth URL starting from a given base URL.

	If `url` is omitted, the function simply returns the normalized base URL.  If the
	`url` contains the relative or absolute path, the function will return this
	appended to the base URL.  If the `url` contains a `scheme` (e.g. "https://" and a
	`netloc` (e.g. "www.example.com")), the function will return the passed `url` alone.

	Args:
		base_url (str): The base OAuth endpoint (e.g. "https://example.com").
		url (str | None): An optional path or override URL to combine with the base.

	Returns:
		str: The fully qualified OAuth URL ready for use in redirects or API calls.
	"""
	if url is None:
		return base_url
	parsed = urlparse(url)
	if not (parsed.scheme and parsed.netloc):
		return base_url + url
	return url


def get_oauth2_providers() -> dict[str, dict]:
	out = {}
	providers = frappe.get_all("Social Login Key", fields=["*"])
	for provider in providers:
		authorize_url, access_token_url, api_endpoint_url = (
			provider.authorize_url,
			provider.access_token_url,
			provider.api_endpoint,
		)

		if provider.custom_base_url:
			authorize_url = build_oauth_url(provider.base_url, provider.authorize_url)
			access_token_url = build_oauth_url(provider.base_url, provider.access_token_url)
			api_endpoint_url = build_oauth_url(provider.base_url, provider.api_endpoint)

		out[provider.name] = {
			"flow_params": {
				"name": provider.name,
				"authorize_url": authorize_url,
				"access_token_url": access_token_url,
				"base_url": provider.base_url,
			},
			"redirect_uri": provider.redirect_url,
			"api_endpoint": api_endpoint_url,
		}
		if provider.auth_url_data:
			out[provider.name]["auth_url_data"] = json.loads(provider.auth_url_data)

		if provider.api_endpoint_args:
			out[provider.name]["api_endpoint_args"] = json.loads(provider.api_endpoint_args)

	return out


def get_oauth_keys(provider: str) -> dict[str, str]:
	"""get client_id and client_secret from database or conf"""

	if keys := frappe.conf.get(f"{provider}_login"):
		return {"client_id": keys["client_id"], "client_secret": keys["client_secret"]}

	return {
		"client_id": frappe.db.get_value("Social Login Key", provider, "client_id"),
		"client_secret": get_decrypted_password("Social Login Key", provider, "client_secret"),
	}


OAUTH_LOGIN_FLOW_CACHE_PREFIX = "frappe_oauth_login"


def create_oauth_state(redirect_to: str | None) -> str:
	"""Create a single-use token referencing this login attempt's `redirect_to`.

	The returned token is what gets sent to the OAuth provider as `state`.
	"""
	state = frappe.generate_hash(length=32)
	frappe.cache.set_value(f"{OAUTH_LOGIN_FLOW_CACHE_PREFIX}:{state}", redirect_to or "", expires_in_sec=600)
	return state


def consume_oauth_state(state: str) -> str | None:
	"""Look up and invalidate the redirect_to stored for this login attempt.

	Returns None if `state` doesn't reference a known, unused login attempt.
	"""
	if not state:
		return None
	key = f"{OAUTH_LOGIN_FLOW_CACHE_PREFIX}:{state}"
	redirect_to = frappe.cache.get_value(key)
	frappe.cache.delete_value(key)
	return redirect_to


def get_oauth2_authorize_url(provider: str, redirect_to: str) -> str:
	flow = get_oauth2_flow(provider)

	state = create_oauth_state(redirect_to)

	data = {
		"redirect_uri": get_redirect_uri(provider),
		"state": state,
	}

	oauth2_providers = get_oauth2_providers()

	# additional data if any
	data.update(oauth2_providers[provider].get("auth_url_data", {}))

	return flow.get_authorize_url(**data)


def get_oauth2_flow(provider: str):
	from rauth import OAuth2Service

	# get client_id and client_secret
	params = get_oauth_keys(provider)

	oauth2_providers = get_oauth2_providers()

	# additional params for getting the flow
	params.update(oauth2_providers[provider]["flow_params"])

	# and we have setup the communication lines
	return OAuth2Service(**params)


def get_redirect_uri(provider: str) -> str:
	keys = frappe.conf.get(f"{provider}_login")

	if keys and keys.get("redirect_uri"):
		# this should be a fully qualified redirect uri
		return keys["redirect_uri"]

	oauth2_providers = get_oauth2_providers()
	redirect_uri = oauth2_providers[provider]["redirect_uri"]

	# this uses the site's url + the relative redirect uri
	return frappe.utils.get_url(redirect_uri)


def login_via_oauth2(provider: str, code: str, state: str, decoder: Callable | None = None):
	_login_via_oauth2(provider, code, state, decoder, id_token=False)


def login_via_oauth2_id_token(provider: str, code: str, state: str, decoder: Callable | None = None):
	_login_via_oauth2(provider, code, state, decoder, id_token=True)


def _login_via_oauth2(provider: str, code: str, state: str, decoder: Callable | None, *, id_token: bool):
	# Redeem the single-use state before the code: a replayed or expired callback must not reach
	# the provider at all.
	redirect_to = consume_oauth_state(state)
	if redirect_to is None:
		return _respond_sign_in_again()

	# The site's own settings: a failure here is a configuration error, not the provider's answer.
	exchange = _prepare_code_exchange(provider, code, decoder)
	try:
		info = _redeem_code(provider, exchange, id_token=id_token)
	except (KeyError, ValueError, requests.RequestException) as e:
		# A refused or unreadable exchange: usually a code that was already redeemed or expired.
		# Log the class only. The message can carry the provider's response, and with it the code.
		frappe.logger("oauth").error(f"OAuth sign-in via {provider} failed: {type(e).__name__}")
		return _respond_sign_in_again()

	login_oauth_user(info, provider=provider, state=state, redirect_to=redirect_to)


def _respond_sign_in_again():
	frappe.respond_as_web_page(
		_("Sign In Again"),
		_("This sign-in was already used or has expired. Please sign in again."),
		http_status_code=401,
		primary_action="/login",
		primary_label=_("Sign In"),
	)


def get_info_via_oauth(provider: str, code: str, decoder: Callable | None = None, id_token: bool = False):
	exchange = _prepare_code_exchange(provider, code, decoder)
	return _redeem_code(provider, exchange, id_token=id_token)


def _prepare_code_exchange(provider: str, code: str, decoder: Callable | None) -> frappe._dict:
	"""Read what the code exchange needs from the site's settings, then end the transaction."""
	if not frappe.db.get_value("Social Login Key", provider, "enable_social_login"):
		frappe.throw(_("Login with {0} is not enabled").format(provider.title()), frappe.PermissionError)

	oauth2_providers = get_oauth2_providers()
	args = {
		"data": {
			"code": code,
			"redirect_uri": get_redirect_uri(provider),
			"grant_type": "authorization_code",
		}
	}

	if decoder:
		args["decoder"] = decoder

	exchange = frappe._dict(
		flow=get_oauth2_flow(provider),
		args=args,
		api_endpoint=oauth2_providers[provider].get("api_endpoint"),
		api_endpoint_args=oauth2_providers[provider].get("api_endpoint_args"),
	)

	# Settings are read; end the transaction before calling the provider. A snapshot held across
	# these HTTPS calls makes the user's later writes conflict with whatever others committed
	# meanwhile (error 1020 under MariaDB's innodb_snapshot_isolation).
	frappe.db.commit()
	return exchange


def _redeem_code(provider: str, exchange: frappe._dict, *, id_token: bool) -> dict:
	"""Exchange the code and read the user's claims. Everything here comes from the provider."""
	import jwt

	session = exchange.flow.get_auth_session(**exchange.args)

	if id_token:
		parsed_access = json.loads(session.access_token_response.text)
		token = parsed_access["id_token"]
		info = jwt.decode(token, exchange.flow.client_secret, options={"verify_signature": False})

	else:
		info = session.get(exchange.api_endpoint, params=exchange.api_endpoint_args).json()

		if provider == "github" and not info.get("email"):
			emails = session.get("/user/emails", params=exchange.api_endpoint_args).json()
			email_dict = next(filter(lambda x: x.get("primary"), emails))
			info["email"] = email_dict.get("email")

	if not (info.get("email_verified") or get_email(info)):
		frappe.throw(_("Email not verified with {0}").format(provider.title()))

	return info


def login_oauth_user(
	data: dict | str,
	*,
	provider: str | None = None,
	state: str,
	generate_login_token: bool = False,
	redirect_to: str | None = _UNSET,
):
	"""Sign in the user `data` describes.

	`redirect_to` is for a caller that already redeemed `state` with `consume_oauth_state()`, which
	returns a string. Left out, or None, `state` is redeemed and checked here."""
	if isinstance(data, str):
		data = json.loads(data)

	if redirect_to is _UNSET or redirect_to is None:
		redirect_to = consume_oauth_state(state)
		if redirect_to is None:
			frappe.respond_as_web_page(
				_("Invalid Request"),
				_("Your login attempt is invalid or has expired. Please try again."),
				http_status_code=417,
			)
			return

	# All user emails are stored as lowercase, but OAuth provider could have it in mixed case.
	# We pass the email as-is to LoginManager, which could result in a session with an incorrect email.
	user = get_email(data).lower()

	if not user:
		frappe.respond_as_web_page(
			_("Invalid Request"), _("Please ensure that your profile has an email address")
		)
		return

	try:
		if update_oauth_user(user, data, provider) is False:
			return

	except SignupDisabledError:
		return frappe.respond_as_web_page(
			"Signup is Disabled",
			"Sorry. Signup from Website is disabled.",
			success=False,
			http_status_code=403,
		)

	except frappe.QueryDeadlockError:
		# Another request changed this user meanwhile. Not retried: `on_social_login` hooks are not
		# idempotent, and the user can simply sign in again.
		frappe.db.rollback()
		return frappe.respond_as_web_page(
			_("Sign-in Interrupted"),
			_("Sign-in was interrupted — please sign in again."),
			http_status_code=503,
			primary_action="/login",
			primary_label=_("Sign In"),
		)

	for method in frappe.get_hooks("on_social_login"):
		frappe.get_attr(method)(user=user, provider=provider, claims=data)

	frappe.local.login_manager.login_as(user)
	_record_oauth_signin_activity(user, provider, data)

	# because of a GET request!
	frappe.db.commit()

	if frappe.utils.cint(generate_login_token):
		login_token = frappe.generate_hash(length=32)
		frappe.cache.set_value(f"login_token:{login_token}", frappe.local.session.sid, expires_in_sec=120)

		frappe.response["login_token"] = login_token

	else:
		redirect_post_login(
			desk_user=frappe.local.response.get("message") == "Logged In",
			redirect_to=redirect_to or None,
			provider=provider,
		)


def get_user_record(user: str, data: dict, provider: str) -> "User":
	from frappe.integrations.doctype.social_login_key.social_login_key import provider_allows_signup

	try:
		return frappe.get_doc("User", user)
	except frappe.DoesNotExistError:
		if not provider_allows_signup(provider):
			raise SignupDisabledError

	user: User = frappe.new_doc("User")

	if gender := data.get("gender", "").title():
		frappe.get_doc({"doctype": "Gender", "gender": gender}).insert(
			ignore_permissions=True, ignore_if_duplicate=True
		)

	user.update(
		{
			"doctype": "User",
			"first_name": get_first_name(data),
			"last_name": get_last_name(data),
			"email": get_email(data),
			"gender": gender,
			"enabled": 1,
			"new_password": frappe.generate_hash(),
			"location": data.get("location"),
			"user_type": "Website User",
			"user_image": data.get("picture") or data.get("avatar_url"),
		}
	)

	return user


def update_oauth_user(user: str, data: dict, provider: str):
	if isinstance(data.get("location"), dict):
		data["location"] = data["location"].get("name")

	user: User = get_user_record(user, data, provider)
	update_user_record = user.is_new()

	if not user.enabled:
		frappe.respond_as_web_page(_("Not Allowed"), _("User {0} is disabled").format(user.email))
		return False

	if not user.get_social_login_userid(provider):
		update_user_record = True
		match provider:
			case "facebook":
				user.set_social_login_userid(provider, userid=data["id"], username=data.get("username"))
				user.update({"user_image": f"https://graph.facebook.com/{data['id']}/picture"})
			case "google":
				user.set_social_login_userid(provider, userid=data["id"])
			case "github":
				user.set_social_login_userid(provider, userid=data["id"], username=data.get("login"))
			case "frappe" | "office_365":
				user.set_social_login_userid(provider, userid=data["sub"])
			case "salesforce":
				user.set_social_login_userid(provider, userid="/".join(data["sub"].split("/")[-2:]))
			case "maximus":
				if userid := _extract_maximus_userid(data):
					user.set_social_login_userid(provider, userid=userid)
				else:
					update_user_record = user.is_new()
			case _:
				user_id_property = _get_oauth_userid_property(provider)
				user.set_social_login_userid(provider, userid=data[user_id_property])

	if update_user_record:
		user.flags.ignore_permissions = True
		user.flags.no_welcome_mail = True

		if default_role := frappe.db.get_single_value("Portal Settings", "default_role"):
			user.add_roles(default_role)

		user.save()


def _get_oauth_userid_property(provider: str) -> str:
	return frappe.db.get_value("Social Login Key", provider, "user_id_property") or "sub"


def _extract_maximus_userid(data: dict) -> str:
	if not isinstance(data, dict):
		return ""

	raw_userid = data.get(_get_oauth_userid_property("maximus"))
	if isinstance(raw_userid, str):
		cleaned = raw_userid.strip()
	elif isinstance(raw_userid, int) and not isinstance(raw_userid, bool):
		cleaned = str(raw_userid)
	else:
		return ""

	if not cleaned or any(unicodedata.category(ch) in ("Cc", "Cf") for ch in cleaned):
		return ""
	return cleaned


def _record_oauth_signin_activity(user: str, provider: str | None, data: dict) -> None:
	if provider != "maximus" or not user or user.lower() in ("administrator", "guest"):
		return
	if getattr(frappe.flags, "read_only", False) or getattr(frappe.db, "in_read_only_transaction", False):
		return

	userid = _extract_maximus_userid(data)
	if not userid:
		return

	savepoint = "oauth_signin_activity_log"
	savepoint_created = False
	try:
		frappe.db.savepoint(savepoint)
		savepoint_created = True
		frappe.get_doc(
			{
				"doctype": "Activity Log",
				"user": user,
				"operation": "Login",
				"status": "Success",
				"subject": f"MAX\\MUS sign-in link ({provider}:{userid})",
			}
		).insert(ignore_permissions=True)
		frappe.db.release_savepoint(savepoint)
	except Exception as e:
		if savepoint_created:
			try:
				frappe.db.rollback(save_point=savepoint)
				frappe.db.release_savepoint(savepoint)
			except Exception:
				try:
					frappe.db.rollback()
				except Exception:
					pass
		frappe.logger("oauth").error(
			f"Failed to record OAuth sign-in Activity Log for {user} via {provider}: {type(e).__name__}"
		)


def get_first_name(data: dict) -> str:
	return data.get("first_name") or data.get("given_name") or data.get("name") or data.get("login")


def get_last_name(data: dict) -> str:
	return data.get("last_name") or data.get("family_name")


def get_email(data: dict) -> str:
	return data.get("email") or data.get("upn") or data.get("unique_name")


def redirect_post_login(desk_user: bool, redirect_to: str | None = None, provider: str | None = None):
	frappe.local.response["type"] = "redirect"

	if not redirect_to:
		desk_uri = "/desk/workspace" if provider == "facebook" else get_default_path()
		website_uri = get_default_path() or get_home_page() or "/me"
		redirect_to = frappe.utils.get_url(desk_uri if desk_user else website_uri)

	frappe.local.response["location"] = redirect_to
