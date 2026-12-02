# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# License: MIT. See LICENSE

from contextlib import contextmanager

import frappe

ISOLATION_LEVELS = ("READ UNCOMMITTED", "READ COMMITTED", "REPEATABLE READ", "SERIALIZABLE")


@contextmanager
def read_committed():
	"""Run the transactions that begin inside the block at READ COMMITTED, then restore the session's level.

	The level takes effect from the next transaction; the one already open keeps its own. Frappe
	always holds a transaction open, so the one-shot `SET TRANSACTION` cannot be used: the session
	level is set and restored instead. Under a repeatable-read snapshot, MariaDB 11.6+
	(innodb_snapshot_isolation) rejects a locking read or a write of a row that another transaction
	committed after the snapshot; at READ COMMITTED it reads the latest committed row instead.
	`innodb_snapshot_isolation` itself is never changed.
	"""
	if frappe.db.db_type not in ("mariadb", "postgres"):
		yield
		return
	previous = get_session_isolation()
	set_session_isolation("READ COMMITTED")
	try:
		yield
	finally:
		set_session_isolation(previous)


def get_session_isolation() -> str:
	if frappe.db.db_type == "postgres":
		level = frappe.db.sql("SHOW default_transaction_isolation")[0][0]
	else:
		level = frappe.db.sql("SELECT @@SESSION.tx_isolation")[0][0]
	return level.replace("-", " ").upper()


def set_session_isolation(level: str) -> None:
	if level not in ISOLATION_LEVELS:
		return
	# Takes effect from the next transaction. `level` is one of the fixed ISOLATION_LEVELS.
	if frappe.db.db_type == "postgres":
		frappe.db.sql(f"SET SESSION CHARACTERISTICS AS TRANSACTION ISOLATION LEVEL {level}")  # nosemgrep
	else:
		frappe.db.sql(f"SET SESSION TRANSACTION ISOLATION LEVEL {level}")  # nosemgrep
