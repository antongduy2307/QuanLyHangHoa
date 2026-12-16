from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from pathlib import Path
import shutil

from sqlalchemy import Engine, RowMapping, text
from sqlalchemy.exc import IntegrityError, OperationalError

from core.logging import get_logger


LOGGER = get_logger(__name__)
MIGRATION_INVOICE_PAYMENT_V1 = "migrate_customer_invoice_payments_to_debt_payment_v1"
# Marker name for the run-once wrapper. Bumped from v1 because v1 ran on every startup and
# rewrote invoice charges/payments; v2 runs the corrected normalizer exactly once per database.
MIGRATION_INVOICE_PAYMENT_ONCE_NAME = "customer_invoice_payments_v2"
# Debt payments edited before CustomerService.update_debt_payment edited rows in place
# hold several rows; see collapse_debt_payments_to_single_row_once.
MIGRATION_DEBT_PAYMENT_SINGLE_ROW_NAME = "debt_payment_single_row_v1"
MIGRATIONS_TABLE = "app_migrations"
DEBT_PAYMENT_REF_ID_BASE = 8_100_000_000_000_000


@dataclass(slots=True)
class CustomerInvoicePaymentMigrationResult:
    invoices_scanned: int = 0
    invoices_migrated: int = 0
    invoice_charges_created: int = 0
    invoice_charges_updated: int = 0
    invoice_charges_removed: int = 0
    embedded_invoice_payments_removed: int = 0
    generated_payments_created: int = 0
    generated_payments_updated: int = 0
    duplicate_generated_payments_removed: int = 0
    edited_payment_invoices_skipped: int = 0
    edited_paid_amounts_synced: int = 0
    damaged_payment_invoice_codes: list[str] = field(default_factory=list)
    customers_recomputed: int = 0
    skipped_already_applied: bool = False
    backup_path: Path | None = None
    warnings: list[str] = field(default_factory=list)

    @property
    def changed_rows(self) -> int:
        return (
            self.invoice_charges_created
            + self.invoice_charges_updated
            + self.invoice_charges_removed
            + self.embedded_invoice_payments_removed
            + self.generated_payments_created
            + self.generated_payments_updated
            + self.duplicate_generated_payments_removed
            + self.edited_paid_amounts_synced
        )


def run_customer_invoice_payment_migration_once(
    engine: Engine,
    *,
    db_path: Path | None = None,
    backup_dir: Path | None = None,
) -> CustomerInvoicePaymentMigrationResult:
    """Run the customer invoice payment normalizer at most once per database.

    The normalizer rewrites ledger rows, so it must not run on every startup: later
    features (mixed sale/return invoices, edited invoice payments) legitimately produce
    rows that the legacy rules would overwrite. The marker row is written in the same
    transaction as the data changes.
    """

    name = MIGRATION_INVOICE_PAYMENT_ONCE_NAME
    result = CustomerInvoicePaymentMigrationResult()
    try:
        with engine.begin() as connection:
            _ensure_migrations_table(connection)
            if _is_migration_applied(connection, name):
                result.skipped_already_applied = True
                return result
            _run_customer_invoice_payment_migration(
                connection,
                result,
                name=name,
                db_path=db_path,
                backup_dir=backup_dir,
                sync_edited_paid_amounts=True,
            )
            note = None
            if result.damaged_payment_invoice_codes:
                note = "manual repair needed, edited payment lost replacement row: " + ", ".join(
                    result.damaged_payment_invoice_codes
                )
            try:
                _mark_migration_applied(connection, name, note=note)
            except IntegrityError as exc:
                raise _MigrationAppliedConcurrently from exc
    except _MigrationAppliedConcurrently:
        # Another app instance wrote the marker first; leaving the `with` block by exception
        # rolled back our whole transaction, data changes included.
        LOGGER.warning("%s | already applied by a concurrent startup, skipped", name)
        return CustomerInvoicePaymentMigrationResult(skipped_already_applied=True)
    except OperationalError as exc:
        if "readonly" not in str(exc).lower():
            raise
        result.warnings.append("Database is readonly; customer invoice payment migration was skipped.")
        LOGGER.warning("%s | readonly database, skipped", MIGRATION_INVOICE_PAYMENT_ONCE_NAME)
        return result

    _log_result(MIGRATION_INVOICE_PAYMENT_ONCE_NAME, result)
    return result


def migrate_customer_invoice_payments_to_debt_payment_v1(
    engine: Engine,
    *,
    db_path: Path | None = None,
    backup_dir: Path | None = None,
) -> CustomerInvoicePaymentMigrationResult:
    """Backfill legacy customer invoice payments into source-linked debt payments.

    Legacy rows may store the received amount as an INVOICE_PAYMENT ledger under the
    invoice reference. The current ledger semantics require invoice rows to represent
    only the merchandise charge and the actual received amount to be represented by a
    separate DEBT_PAYMENT linked back to the invoice.

    This function has no run-once guard; application startup must use
    `run_customer_invoice_payment_migration_once`.
    """

    result = CustomerInvoicePaymentMigrationResult()
    try:
        with engine.begin() as connection:
            _run_customer_invoice_payment_migration(
                connection,
                result,
                name=MIGRATION_INVOICE_PAYMENT_V1,
                db_path=db_path,
                backup_dir=backup_dir,
                sync_edited_paid_amounts=False,
            )
    except OperationalError as exc:
        if "readonly" not in str(exc).lower():
            raise
        result.warnings.append("Database is readonly; customer invoice payment migration was skipped.")
        LOGGER.warning("%s | readonly database, skipped", MIGRATION_INVOICE_PAYMENT_V1)
        return result

    _log_result(MIGRATION_INVOICE_PAYMENT_V1, result)
    return result


def _run_customer_invoice_payment_migration(
    connection: object,
    result: CustomerInvoicePaymentMigrationResult,
    *,
    name: str,
    db_path: Path | None,
    backup_dir: Path | None,
    sync_edited_paid_amounts: bool,
) -> None:
    _ensure_required_columns(connection)
    invoices = _list_customer_paid_invoices(connection)
    result.invoices_scanned = len(invoices)
    if not invoices:
        LOGGER.info("%s | no candidate invoices", name)
        return

    result.backup_path = _create_database_backup(db_path, backup_dir, result, name=name)
    affected_customers: set[int] = set()
    migrated_invoice_ids: set[int] = set()

    for invoice in invoices:
        customer_id = int(invoice["customer_id"])
        changed = _migrate_invoice(
            connection,
            invoice,
            result,
            name=name,
            sync_edited_paid_amounts=sync_edited_paid_amounts,
        )
        if changed:
            affected_customers.add(customer_id)
            migrated_invoice_ids.add(int(invoice["id"]))

    for customer_id in sorted(affected_customers):
        _recompute_customer_balance(connection, customer_id)
        result.customers_recomputed += 1

    result.invoices_migrated = len(migrated_invoice_ids)


def _log_result(name: str, result: CustomerInvoicePaymentMigrationResult) -> None:
    LOGGER.info(
        "%s | scanned=%s | migrated=%s | charge_created=%s | charge_updated=%s | charge_removed=%s | "
        "embedded_removed=%s | payment_created=%s | payment_updated=%s | duplicates_removed=%s | "
        "edited_payments_skipped=%s | edited_paid_synced=%s | damaged_payments=%s | "
        "customers_recomputed=%s | backup=%s | warnings=%s",
        name,
        result.invoices_scanned,
        result.invoices_migrated,
        result.invoice_charges_created,
        result.invoice_charges_updated,
        result.invoice_charges_removed,
        result.embedded_invoice_payments_removed,
        result.generated_payments_created,
        result.generated_payments_updated,
        result.duplicate_generated_payments_removed,
        result.edited_payment_invoices_skipped,
        result.edited_paid_amounts_synced,
        result.damaged_payment_invoice_codes,
        result.customers_recomputed,
        result.backup_path,
        len(result.warnings),
    )


@dataclass(slots=True)
class DebtPaymentSingleRowResult:
    payments_merged: int = 0
    rows_deleted: int = 0
    damaged_payments_removed: list[str] = field(default_factory=list)
    damaged_payments_reduced: list[str] = field(default_factory=list)
    damaged_payments_to_adjustment: list[str] = field(default_factory=list)
    invoice_paid_amounts_synced: list[str] = field(default_factory=list)
    totals_out_of_sync_kept: list[str] = field(default_factory=list)
    customers_recomputed: int = 0
    skipped_already_applied: bool = False
    backup_path: Path | None = None
    warnings: list[str] = field(default_factory=list)


@dataclass(slots=True)
class _PaymentCollapse:
    customer_id: int
    kept_id: int
    deleted_ids: list[int]
    updates: dict[str, object] | None  # None: delete the kept row too
    invoice_id: int | None  # invoice the payment was linked to before folding


class _BackupFailed(Exception):
    """The pre-migration backup could not be written; nothing is changed, retried next start."""


def collapse_debt_payments_to_single_row_once(
    engine: Engine,
    *,
    db_path: Path | None = None,
    backup_dir: Path | None = None,
) -> DebtPaymentSingleRowResult:
    """Make every debt payment a single ledger row and refresh running balances, once.

    Payment edits used to append a rollback row and a replacement row under the same
    reference. The debt tab shows one line per payment, so whenever those rows split
    across dates or orderings its running balances disagreed with the ledger; the old
    invoice payment migration also deleted some replacement rows. Each reference is
    folded into its first row, carrying the net amount and the latest edit's datetime,
    note and display order. A reference whose rows do not net to its latest replacement
    lost rows and is rewritten to what the ledger actually holds: removed at net zero,
    one payment of the net when it lowers the debt, one balance adjustment when it
    raises it. Folding keeps every reference's net, so ledger sums do not move; a
    customer total that already disagreed with its ledger is kept as it is and noted.
    Running balances are then recomputed in ledger order, and invoices whose linked
    payments were rewritten get paid_amount = linked payments again.
    """

    name = MIGRATION_DEBT_PAYMENT_SINGLE_ROW_NAME
    result = DebtPaymentSingleRowResult()
    try:
        with engine.begin() as connection:
            _ensure_migrations_table(connection)
            if _is_migration_applied(connection, name):
                result.skipped_already_applied = True
                return result
            _collapse_debt_payments(connection, result, name=name, db_path=db_path, backup_dir=backup_dir)
            try:
                _mark_migration_applied(connection, name, note=_single_row_note(result))
            except IntegrityError as exc:
                raise _MigrationAppliedConcurrently from exc
    except _MigrationAppliedConcurrently:
        LOGGER.warning("%s | already applied by a concurrent startup, skipped", name)
        return DebtPaymentSingleRowResult(skipped_already_applied=True)
    except _BackupFailed:
        LOGGER.warning("%s | backup failed, nothing changed; will retry on next start", name)
        return DebtPaymentSingleRowResult(warnings=["Backup failed; debt payment single-row migration was not applied."])
    except OperationalError as exc:
        if "readonly" not in str(exc).lower():
            raise
        LOGGER.warning("%s | readonly database, skipped", name)
        return DebtPaymentSingleRowResult(warnings=["Database is readonly; debt payment single-row migration was skipped."])

    LOGGER.info(
        "%s | merged=%s | rows_deleted=%s | damaged_removed=%s | damaged_reduced=%s | damaged_to_adjustment=%s | "
        "paid_synced=%s | totals_kept=%s | customers_recomputed=%s | backup=%s | warnings=%s",
        name,
        result.payments_merged,
        result.rows_deleted,
        result.damaged_payments_removed,
        result.damaged_payments_reduced,
        result.damaged_payments_to_adjustment,
        result.invoice_paid_amounts_synced,
        result.totals_out_of_sync_kept,
        result.customers_recomputed,
        result.backup_path,
        len(result.warnings),
    )
    return result


def _single_row_note(result: DebtPaymentSingleRowResult) -> str | None:
    parts = (
        [f"{label} removed (net 0)" for label in result.damaged_payments_removed]
        + [f"{label} kept as one payment of its net" for label in result.damaged_payments_reduced]
        + [f"{label} turned into a balance adjustment" for label in result.damaged_payments_to_adjustment]
    )
    sections = []
    if parts:
        sections.append("rows did not net to the latest replacement: " + "; ".join(parts))
    if result.invoice_paid_amounts_synced:
        sections.append("invoice paid_amount synced to linked payments: " + "; ".join(result.invoice_paid_amounts_synced))
    if result.totals_out_of_sync_kept:
        sections.append("customer total kept, differs from ledger: " + "; ".join(result.totals_out_of_sync_kept))
    return " | ".join(sections) or None


def _collapse_debt_payments(
    connection: object,
    result: DebtPaymentSingleRowResult,
    *,
    name: str,
    db_path: Path | None,
    backup_dir: Path | None,
) -> None:
    rows = (
        connection.execute(
            text(
                "SELECT l.id, l.customer_id, l.ref_id, l.event_type, l.amount_delta, l.transaction_datetime, "
                "l.created_at, l.note, l.display_order, l.source_ref_type, l.source_ref_id "
                "FROM customer_balance_ledgers AS l "
                "JOIN ("
                "  SELECT customer_id, ref_id FROM customer_balance_ledgers "
                "  WHERE ref_type = 'DEBT_PAYMENT' GROUP BY customer_id, ref_id HAVING COUNT(*) > 1"
                ") AS split ON split.customer_id = l.customer_id AND split.ref_id = l.ref_id "
                "WHERE l.ref_type = 'DEBT_PAYMENT' "
                "ORDER BY l.customer_id ASC, l.ref_id ASC, l.id ASC"
            )
        )
        .mappings()
        .all()
    )
    groups: dict[tuple[int, int], list[RowMapping]] = {}
    for row in rows:
        groups.setdefault((int(row["customer_id"]), int(row["ref_id"])), []).append(row)

    collapses = [
        collapse
        for (customer_id, ref_id), group in groups.items()
        if (collapse := _plan_payment_collapse(connection, result, customer_id, ref_id, group, name=name)) is not None
    ]
    stale_customers = _customers_with_stale_running_balances(connection)
    if not collapses and not stale_customers:
        LOGGER.info("%s | every debt payment is already one row and every running balance is current", name)
        return

    result.backup_path = _create_database_backup(db_path, backup_dir, result, name=name)
    if result.backup_path is None and db_path is not None and backup_dir is not None:
        raise _BackupFailed()

    for collapse in collapses:
        ids_to_delete = list(collapse.deleted_ids)
        if collapse.updates is None:
            ids_to_delete.append(collapse.kept_id)
        else:
            _update_ledger(connection, collapse.kept_id, collapse.updates)
        _delete_ledgers(connection, ids_to_delete)
        result.rows_deleted += len(ids_to_delete)

    customers = {collapse.customer_id for collapse in collapses} | stale_customers
    for customer_id in sorted(customers):
        before = _customer_current_balance(connection, customer_id)
        _recompute_customer_balance(connection, customer_id)
        after = _customer_current_balance(connection, customer_id)
        if before is not None and before != after:
            # Folding keeps every net, so the total only moves when it already disagreed
            # with the ledger. Changing a shop's debt figure is not this migration's call.
            connection.execute(
                text("UPDATE customers SET current_balance = :balance WHERE id = :customer_id"),
                {"balance": _to_sql_value(before), "customer_id": customer_id},
            )
            message = f"customer {customer_id}: total {before}, ledger sums to {after}"
            result.totals_out_of_sync_kept.append(message)
            result.warnings.append(message)
            LOGGER.warning("%s | %s (total left unchanged)", name, message)
        result.customers_recomputed += 1

    for invoice_id in sorted({collapse.invoice_id for collapse in collapses if collapse.invoice_id is not None}):
        _sync_invoice_paid_amount(connection, result, invoice_id, name=name)


def _plan_payment_collapse(
    connection: object,
    result: DebtPaymentSingleRowResult,
    customer_id: int,
    ref_id: int,
    group: list[RowMapping],
    *,
    name: str,
) -> _PaymentCollapse | None:
    stored = [row["transaction_datetime"] if row["transaction_datetime"] is not None else row["created_at"] for row in group]
    try:
        if any(value is None for value in stored):
            raise ValueError("ledger row without datetime")
        for value in stored:
            _to_datetime(value)
    except ValueError as exc:
        # Never block app startup over one unreadable row; the service folds it on next edit.
        message = f"customer {customer_id} ref {ref_id}: {exc}, left unchanged"
        result.warnings.append(message)
        LOGGER.warning("%s | %s", name, message)
        return None

    kept = group[0]
    deleted_ids = [int(row["id"]) for row in group[1:]]
    net = sum((_to_decimal(row["amount_delta"]) for row in group), start=Decimal("0"))
    replacements = [index for index, row in enumerate(group) if str(row["event_type"]) == "DEBT_PAYMENT"]
    # Datetime, note and order follow the latest edit; without any replacement row left,
    # the original row is the only one that describes the payment.
    latest_index = replacements[-1] if replacements else 0
    latest = group[latest_index]
    # Same rule as CustomerService.update_debt_payment: the first row carrying a link.
    linked = next((row for row in group if row["source_ref_type"] is not None), None)
    sources = {(row["source_ref_type"], row["source_ref_id"]) for row in group if row["source_ref_type"] is not None}
    if len(sources) > 1:
        message = f"customer {customer_id} ref {ref_id}: rows linked to different sources {sorted(map(str, sources))}, kept the first"
        result.warnings.append(message)
        LOGGER.warning("%s | %s", name, message)
    invoice_id = (
        int(linked["source_ref_id"])
        if linked is not None and str(linked["source_ref_type"]).upper() == "INVOICE" and linked["source_ref_id"] is not None
        else None
    )
    payment_updates: dict[str, object] = {
        "event_type": "DEBT_PAYMENT",
        "amount_delta": net,
        "transaction_datetime": stored[latest_index],
        "note": latest["note"],
        "display_order": latest["display_order"] or 30,
        "source_ref_type": None if linked is None else linked["source_ref_type"],
        "source_ref_id": None if linked is None else linked["source_ref_id"],
    }

    if replacements and net == _to_decimal(latest["amount_delta"]):
        result.payments_merged += 1
        return _PaymentCollapse(customer_id, int(kept["id"]), deleted_ids, payment_updates, invoice_id)

    label = f"customer {customer_id} ref {ref_id}"
    invoice_code = _invoice_code(connection, invoice_id)
    if invoice_code:
        label = f"{label} (invoice {invoice_code})"
    message = f"{label}: rows net {net}, not the latest replacement; rewritten to the ledger's net"
    result.warnings.append(message)
    LOGGER.warning("%s | %s", name, message)
    if net == 0:
        result.damaged_payments_removed.append(label)
        return _PaymentCollapse(customer_id, int(kept["id"]), deleted_ids, None, invoice_id)
    if net < 0:
        result.damaged_payments_reduced.append(label)
        return _PaymentCollapse(customer_id, int(kept["id"]), deleted_ids, payment_updates, invoice_id)
    result.damaged_payments_to_adjustment.append(label)
    # Unlinked from the invoice on purpose: an invoice edit removes and recreates its
    # linked payments, which would silently drop this amount from the balance.
    return _PaymentCollapse(
        customer_id,
        int(kept["id"]),
        deleted_ids,
        {
            "event_type": "BALANCE_ADJUSTMENT",
            "ref_type": "BALANCE_ADJUSTMENT",
            "amount_delta": net,
            "transaction_datetime": stored[latest_index],
            "note": f"Điều chỉnh thay khoản trả nợ bị lỗi (ref {ref_id})",
            "display_order": 0,
            "source_ref_type": None,
            "source_ref_id": None,
        },
        invoice_id,
    )


def _invoice_code(connection: object, invoice_id: int | None) -> str | None:
    if invoice_id is None:
        return None
    return connection.execute(
        text("SELECT invoice_code FROM invoices WHERE id = :invoice_id"),
        {"invoice_id": invoice_id},
    ).scalar_one_or_none()


def _sync_invoice_paid_amount(connection: object, result: DebtPaymentSingleRowResult, invoice_id: int, *, name: str) -> None:
    """paid_amount = what the invoice's linked payments take off the debt (never negative)."""
    invoice = (
        connection.execute(
            text("SELECT invoice_code, customer_id, COALESCE(paid_amount, 0) AS paid_amount FROM invoices WHERE id = :invoice_id"),
            {"invoice_id": invoice_id},
        )
        .mappings()
        .one_or_none()
    )
    if invoice is None or invoice["customer_id"] is None:
        return
    linked_net = connection.execute(
        text(
            "SELECT COALESCE(SUM(amount_delta), 0) FROM customer_balance_ledgers "
            "WHERE customer_id = :customer_id AND ref_type = 'DEBT_PAYMENT' "
            "AND UPPER(source_ref_type) = 'INVOICE' AND source_ref_id = :invoice_id"
        ),
        {"customer_id": int(invoice["customer_id"]), "invoice_id": invoice_id},
    ).scalar_one()
    paid = max(-_to_decimal(linked_net), Decimal("0"))
    if paid == _to_decimal(invoice["paid_amount"]):
        return
    connection.execute(
        text("UPDATE invoices SET paid_amount = :paid WHERE id = :invoice_id"),
        {"paid": _to_sql_value(paid), "invoice_id": invoice_id},
    )
    message = f"invoice {invoice['invoice_code']}: {invoice['paid_amount']} -> {paid}"
    result.invoice_paid_amounts_synced.append(message)
    LOGGER.warning("%s | paid_amount synced | %s", name, message)


def _customers_with_stale_running_balances(connection: object) -> set[int]:
    """Customers whose stored running balances differ from the ledger summed in order."""
    stale: set[int] = set()
    running: dict[int, Decimal] = {}
    for row in connection.execute(
        text(
            "SELECT customer_id, amount_delta, balance_after FROM customer_balance_ledgers "
            "ORDER BY customer_id ASC, transaction_datetime ASC, display_order ASC, id ASC"
        )
    ).mappings():
        customer_id = int(row["customer_id"])
        running[customer_id] = running.get(customer_id, Decimal("0")) + _to_decimal(row["amount_delta"])
        if row["balance_after"] is None or _to_decimal(row["balance_after"]) != running[customer_id]:
            stale.add(customer_id)
    return stale


def _customer_current_balance(connection: object, customer_id: int) -> Decimal | None:
    value = connection.execute(
        text("SELECT current_balance FROM customers WHERE id = :customer_id"),
        {"customer_id": customer_id},
    ).scalar_one_or_none()
    return None if value is None else _to_decimal(value)


class _MigrationAppliedConcurrently(Exception):
    """The run-once marker was inserted by another process between our check and insert."""


def _ensure_migrations_table(connection: object) -> None:
    connection.execute(
        text(
            f"CREATE TABLE IF NOT EXISTS {MIGRATIONS_TABLE} ("
            "name VARCHAR(100) NOT NULL PRIMARY KEY, "
            "applied_at DATETIME NOT NULL, "
            "note TEXT)"
        )
    )


def _is_migration_applied(connection: object, name: str) -> bool:
    return (
        connection.execute(
            text(f"SELECT 1 FROM {MIGRATIONS_TABLE} WHERE name = :name LIMIT 1"),
            {"name": name},
        ).scalar_one_or_none()
        is not None
    )


def _mark_migration_applied(connection: object, name: str, *, note: str | None = None) -> None:
    connection.execute(
        text(f"INSERT INTO {MIGRATIONS_TABLE} (name, applied_at, note) VALUES (:name, :applied_at, :note)"),
        {"name": name, "applied_at": datetime.now().isoformat(sep=" "), "note": note},
    )


def _ensure_required_columns(connection: object) -> None:
    table_info = connection.execute(text("PRAGMA table_info(customer_balance_ledgers)")).mappings().all()
    column_names = {str(row["name"]) for row in table_info}
    missing = {"source_ref_type", "source_ref_id", "display_order"} - column_names
    if missing:
        raise RuntimeError(f"Missing required migration columns: {', '.join(sorted(missing))}")


def _list_customer_paid_invoices(connection: object) -> list[RowMapping]:
    invoice_columns = {
        str(row["name"]) for row in connection.execute(text("PRAGMA table_info(invoices)")).mappings().all()
    }
    return_amount_sql = "COALESCE(return_amount, 0)" if "return_amount" in invoice_columns else "0"
    return list(
        connection.execute(
            text(
                "SELECT id, customer_id, invoice_code, invoice_datetime, total_amount, "
                f"{return_amount_sql} AS return_amount, "
                "COALESCE(paid_amount, 0) AS paid_amount "
                "FROM invoices "
                "WHERE customer_id IS NOT NULL AND COALESCE(paid_amount, 0) > 0 "
                "ORDER BY customer_id ASC, invoice_datetime ASC, id ASC"
            )
        )
        .mappings()
        .all()
    )


def _create_database_backup(
    db_path: Path | None,
    backup_dir: Path | None,
    result: CustomerInvoicePaymentMigrationResult | DebtPaymentSingleRowResult,
    *,
    name: str,
) -> Path | None:
    if db_path is None or backup_dir is None:
        LOGGER.info("%s | backup skipped because db_path or backup_dir is missing", name)
        return None

    resolved_db_path = db_path.resolve()
    if not resolved_db_path.exists():
        result.warnings.append(f"Database file does not exist for backup: {resolved_db_path}")
        LOGGER.warning("%s | backup skipped because database file does not exist: %s", name, resolved_db_path)
        return None

    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup_path = backup_dir / f"{resolved_db_path.stem}-before-{name}-{timestamp}{resolved_db_path.suffix}"
        shutil.copy2(resolved_db_path, backup_path)
        LOGGER.info("%s | database backup created at %s", name, backup_path)
        return backup_path
    except OSError as exc:
        result.warnings.append(f"Database backup failed: {exc}")
        LOGGER.warning("%s | database backup failed: %s", name, exc)
        return None


def _edited_payment_lost_replacement(payment_rows: list[RowMapping]) -> bool:
    """True if some payment reference has no replacement row left after its edit rollbacks."""
    payments_by_ref: dict[int, int] = {}
    rollbacks_by_ref: dict[int, int] = {}
    for row in payment_rows:
        ref_id = int(row["ref_id"])
        if str(row["event_type"]) == "DEBT_PAYMENT":
            payments_by_ref[ref_id] = payments_by_ref.get(ref_id, 0) + 1
        else:
            rollbacks_by_ref[ref_id] = rollbacks_by_ref.get(ref_id, 0) + 1
    return any(payments_by_ref.get(ref_id, 0) <= count for ref_id, count in rollbacks_by_ref.items())


def _migrate_invoice(
    connection: object,
    invoice: RowMapping,
    result: CustomerInvoicePaymentMigrationResult,
    *,
    name: str,
    sync_edited_paid_amounts: bool,
) -> bool:
    invoice_id = int(invoice["id"])
    customer_id = int(invoice["customer_id"])
    invoice_code = str(invoice["invoice_code"])
    invoice_datetime = _to_datetime(invoice["invoice_datetime"])
    # `total_amount` is the SALE-line total; RETURN lines (mixed invoices) are in `return_amount`.
    # SalesService charges the customer the net amount, and creates no charge row when net is 0.
    expected_charge = _to_decimal(invoice["total_amount"]) - _to_decimal(invoice["return_amount"] or 0)
    paid_amount = _to_decimal(invoice["paid_amount"])

    changed = False
    expected_charge_note = f"Invoice charge {invoice_code}"
    expected_payment_note = f"Auto payment from invoice {invoice_code}"
    invoice_ledgers = _list_invoice_ledgers(connection, customer_id, invoice_id)
    charge_ledgers = [row for row in invoice_ledgers if str(row["event_type"]) == "INVOICE_CHARGE"]
    extra_invoice_ledgers = [row for row in invoice_ledgers if str(row["event_type"]) != "INVOICE_CHARGE"]

    if expected_charge == Decimal("0"):
        if charge_ledgers:
            _delete_ledgers(connection, [int(row["id"]) for row in charge_ledgers])
            result.invoice_charges_removed += len(charge_ledgers)
            changed = True
    elif charge_ledgers:
        keep_charge = charge_ledgers[0]
        if _update_charge_if_needed(
            connection,
            keep_charge,
            expected_charge,
            invoice_datetime,
            invoice_id,
            expected_charge_note,
        ):
            result.invoice_charges_updated += 1
            changed = True
        duplicate_charge_ids = [int(row["id"]) for row in charge_ledgers[1:]]
        if duplicate_charge_ids:
            _delete_ledgers(connection, duplicate_charge_ids)
            result.embedded_invoice_payments_removed += len(duplicate_charge_ids)
            changed = True
    else:
        _insert_invoice_charge(
            connection,
            customer_id,
            invoice_id,
            expected_charge,
            invoice_datetime,
            expected_charge_note,
        )
        result.invoice_charges_created += 1
        changed = True

    extra_invoice_ledger_ids = [int(row["id"]) for row in extra_invoice_ledgers]
    if extra_invoice_ledger_ids:
        _delete_ledgers(connection, extra_invoice_ledger_ids)
        result.embedded_invoice_payments_removed += len(extra_invoice_ledger_ids)
        changed = True

    payment_rows = _list_invoice_payment_rows(connection, customer_id, invoice_id)
    if any(str(row["event_type"]) != "DEBT_PAYMENT" for row in payment_rows):
        # The user edited this payment (app versions before debt_payment_single_row_v1
        # appended a DEBT_PAYMENT_EDIT_ROLLBACK row plus a replacement DEBT_PAYMENT under the
        # same ref). Those rows are intentional history, not duplicates: never rewrite the
        # ledger here; collapse_debt_payments_to_single_row_once folds them afterwards.
        result.edited_payment_invoices_skipped += 1
        if _edited_payment_lost_replacement(payment_rows):
            # Left by the old every-startup migration, which deleted replacement rows. The
            # edited amount is not recoverable from this database: report for manual repair
            # (editing the payment again in history restores a consistent reference).
            result.damaged_payment_invoice_codes.append(invoice_code)
            result.warnings.append(f"Invoice {invoice_code}: edited payment lost its replacement row; manual repair needed.")
            LOGGER.warning(
                "%s | invoice %s (id=%s) edited payment lost its replacement row; ledger left unchanged, manual repair needed",
                name,
                invoice_code,
                invoice_id,
            )
        if sync_edited_paid_amounts:
            # paid_amount must match the ledger. Stale after edits made before paid_amount
            # followed payment edits; for damaged groups it still holds the original amount.
            # Either way a later invoice edit would re-apply that stale amount (for damaged
            # groups: silently restore the payment on top of any manual compensation).
            received = sum((_to_decimal(row["amount_delta"]) for row in payment_rows), start=Decimal("0")) * Decimal("-1")
            synced_paid = max(received, Decimal("0"))
            if synced_paid != paid_amount:
                connection.execute(
                    text("UPDATE invoices SET paid_amount = :paid_amount WHERE id = :invoice_id"),
                    {"paid_amount": _to_sql_value(synced_paid), "invoice_id": invoice_id},
                )
                result.edited_paid_amounts_synced += 1
                LOGGER.info(
                    "%s | invoice %s (id=%s) paid_amount synced to edited payment: %s -> %s",
                    name,
                    invoice_code,
                    invoice_id,
                    paid_amount,
                    synced_paid,
                )
        return changed

    generated_payments = list(payment_rows)
    expected_delta = paid_amount * Decimal("-1")
    if generated_payments:
        keep_payment = generated_payments[0]
        if _update_generated_payment_if_needed(
            connection,
            keep_payment,
            expected_delta,
            invoice_datetime,
            invoice_id,
            expected_payment_note,
        ):
            result.generated_payments_updated += 1
            changed = True
        duplicate_ids = [int(row["id"]) for row in generated_payments[1:]]
        if duplicate_ids:
            _delete_ledgers(connection, duplicate_ids)
            result.duplicate_generated_payments_removed += len(duplicate_ids)
            changed = True
    else:
        _insert_generated_payment(
            connection,
            customer_id,
            invoice_id,
            expected_delta,
            invoice_datetime,
            expected_payment_note,
        )
        result.generated_payments_created += 1
        changed = True

    return changed


def _list_invoice_ledgers(connection: object, customer_id: int, invoice_id: int) -> list[RowMapping]:
    return list(
        connection.execute(
            text(
                "SELECT id, event_type, ref_type, ref_id, source_ref_type, source_ref_id, display_order, "
                "amount_delta, transaction_datetime, note "
                "FROM customer_balance_ledgers "
                "WHERE customer_id = :customer_id AND ref_type = 'INVOICE' AND ref_id = :invoice_id "
                "ORDER BY id ASC"
            ),
            {"customer_id": customer_id, "invoice_id": invoice_id},
        )
        .mappings()
        .all()
    )


def _list_invoice_payment_rows(connection: object, customer_id: int, invoice_id: int) -> list[RowMapping]:
    """All DEBT_PAYMENT-ref rows linked to the invoice, including edit rollback rows."""
    return list(
        connection.execute(
            text(
                "SELECT id, event_type, ref_type, ref_id, source_ref_type, source_ref_id, display_order, "
                "amount_delta, transaction_datetime, note "
                "FROM customer_balance_ledgers "
                "WHERE customer_id = :customer_id "
                "AND ref_type = 'DEBT_PAYMENT' "
                "AND source_ref_type = 'INVOICE' "
                "AND source_ref_id = :invoice_id "
                "ORDER BY id ASC"
            ),
            {"customer_id": customer_id, "invoice_id": invoice_id},
        )
        .mappings()
        .all()
    )


def _update_charge_if_needed(
    connection: object,
    ledger: RowMapping,
    invoice_total: Decimal,
    invoice_datetime: datetime,
    invoice_id: int,
    note: str,
) -> bool:
    updates: dict[str, object] = {}
    if _to_decimal(ledger["amount_delta"]) != invoice_total:
        updates["amount_delta"] = invoice_total
    if _to_datetime(ledger["transaction_datetime"]) != invoice_datetime:
        updates["transaction_datetime"] = invoice_datetime
    if ledger["source_ref_type"] != "INVOICE":
        updates["source_ref_type"] = "INVOICE"
    if ledger["source_ref_id"] != invoice_id:
        updates["source_ref_id"] = invoice_id
    if int(ledger["display_order"] or 0) != 10:
        updates["display_order"] = 10
    if (ledger["note"] or "") != note:
        updates["note"] = note
    if not updates:
        return False

    _update_ledger(connection, int(ledger["id"]), updates)
    return True


def _update_generated_payment_if_needed(
    connection: object,
    ledger: RowMapping,
    expected_delta: Decimal,
    invoice_datetime: datetime,
    invoice_id: int,
    note: str,
) -> bool:
    updates: dict[str, object] = {}
    if _to_decimal(ledger["amount_delta"]) != expected_delta:
        updates["amount_delta"] = expected_delta
    if _to_datetime(ledger["transaction_datetime"]) != invoice_datetime:
        updates["transaction_datetime"] = invoice_datetime
    if ledger["source_ref_type"] != "INVOICE":
        updates["source_ref_type"] = "INVOICE"
    if ledger["source_ref_id"] != invoice_id:
        updates["source_ref_id"] = invoice_id
    if int(ledger["display_order"] or 0) != 20:
        updates["display_order"] = 20
    current_note = ledger["note"] or ""
    if not current_note or current_note.startswith("Overpayment from invoice "):
        updates["note"] = note
    if not updates:
        return False

    _update_ledger(connection, int(ledger["id"]), updates)
    return True


def _update_ledger(connection: object, ledger_id: int, updates: dict[str, object]) -> None:
    assignments = ", ".join(f"{column} = :{column}" for column in updates)
    params = {key: _to_sql_value(value) for key, value in updates.items()}
    params["ledger_id"] = ledger_id
    connection.execute(
        text(f"UPDATE customer_balance_ledgers SET {assignments} WHERE id = :ledger_id"),
        params,
    )


def _insert_invoice_charge(
    connection: object,
    customer_id: int,
    invoice_id: int,
    invoice_total: Decimal,
    invoice_datetime: datetime,
    note: str,
) -> None:
    connection.execute(
        text(
            "INSERT INTO customer_balance_ledgers "
            "(customer_id, event_type, ref_type, ref_id, source_ref_type, source_ref_id, display_order, "
            "amount_delta, balance_after, transaction_datetime, note) "
            "VALUES (:customer_id, 'INVOICE_CHARGE', 'INVOICE', :invoice_id, 'INVOICE', :invoice_id, 10, "
            ":amount_delta, 0, :transaction_datetime, :note)"
        ),
        {
            "customer_id": customer_id,
            "invoice_id": invoice_id,
            "amount_delta": _to_sql_value(invoice_total),
            "transaction_datetime": invoice_datetime,
            "note": note,
        },
    )


def _insert_generated_payment(
    connection: object,
    customer_id: int,
    invoice_id: int,
    amount_delta: Decimal,
    invoice_datetime: datetime,
    note: str,
) -> None:
    ref_id = _next_debt_payment_ref_id(connection, invoice_id)
    connection.execute(
        text(
            "INSERT INTO customer_balance_ledgers "
            "(customer_id, event_type, ref_type, ref_id, source_ref_type, source_ref_id, display_order, "
            "amount_delta, balance_after, transaction_datetime, note) "
            "VALUES (:customer_id, 'DEBT_PAYMENT', 'DEBT_PAYMENT', :ref_id, 'INVOICE', :invoice_id, 20, "
            ":amount_delta, 0, :transaction_datetime, :note)"
        ),
        {
            "customer_id": customer_id,
            "ref_id": ref_id,
            "invoice_id": invoice_id,
            "amount_delta": _to_sql_value(amount_delta),
            "transaction_datetime": invoice_datetime,
            "note": note,
        },
    )


def _next_debt_payment_ref_id(connection: object, invoice_id: int) -> int:
    candidate = DEBT_PAYMENT_REF_ID_BASE + int(invoice_id)
    while True:
        exists = connection.execute(
            text(
                "SELECT 1 FROM customer_balance_ledgers "
                "WHERE ref_type = 'DEBT_PAYMENT' AND ref_id = :ref_id LIMIT 1"
            ),
            {"ref_id": candidate},
        ).scalar_one_or_none()
        if exists is None:
            return candidate
        candidate += 1


def _delete_ledgers(connection: object, ledger_ids: list[int]) -> None:
    for ledger_id in ledger_ids:
        connection.execute(text("DELETE FROM customer_balance_ledgers WHERE id = :ledger_id"), {"ledger_id": ledger_id})


def _recompute_customer_balance(connection: object, customer_id: int) -> None:
    ledgers = (
        connection.execute(
            text(
                "SELECT id, amount_delta "
                "FROM customer_balance_ledgers "
                "WHERE customer_id = :customer_id "
                "ORDER BY transaction_datetime ASC, display_order ASC, id ASC"
            ),
            {"customer_id": customer_id},
        )
        .mappings()
        .all()
    )
    running_balance = Decimal("0")
    for ledger in ledgers:
        running_balance += _to_decimal(ledger["amount_delta"])
        connection.execute(
            text("UPDATE customer_balance_ledgers SET balance_after = :balance_after WHERE id = :ledger_id"),
            {"balance_after": _to_sql_value(running_balance), "ledger_id": int(ledger["id"])},
        )
    connection.execute(
        text("UPDATE customers SET current_balance = :current_balance WHERE id = :customer_id"),
        {"current_balance": _to_sql_value(running_balance), "customer_id": customer_id},
    )


def _to_decimal(value: object) -> Decimal:
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def _to_sql_value(value: object) -> object:
    if isinstance(value, Decimal):
        return str(value)
    return value


def _to_datetime(value: object) -> datetime:
    if isinstance(value, datetime):
        return value.replace(microsecond=value.microsecond)
    raw = str(value)
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    return datetime.fromisoformat(raw)
