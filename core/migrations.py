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
# Edited debt payments whose original row stayed at the pre-edit date (fixed in
# CustomerService.update_debt_payment); see repair_debt_payment_datetimes_once.
MIGRATION_DEBT_PAYMENT_DATETIME_NAME = "debt_payment_single_datetime_v1"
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
class DebtPaymentDatetimeRepairResult:
    split_payments_found: int = 0
    payments_repaired: int = 0
    rows_updated: int = 0
    damaged_payments_skipped: list[str] = field(default_factory=list)
    customers_recomputed: int = 0
    skipped_already_applied: bool = False
    backup_path: Path | None = None
    warnings: list[str] = field(default_factory=list)


def repair_debt_payment_datetimes_once(
    engine: Engine,
    *,
    db_path: Path | None = None,
    backup_dir: Path | None = None,
) -> DebtPaymentDatetimeRepairResult:
    """Put every row of an edited debt payment back on one datetime, once per database.

    Editing a payment used to give the rollback and replacement rows the edited datetime
    while the original row kept the old one. Balances are summed by datetime, so every
    running balance between the two dates was off by the payment amount and the edited
    payment showed no drop in debt. Only datetimes move (to the latest replacement row's,
    the one the debt tab shows), so each customer's total debt is unchanged.
    """

    name = MIGRATION_DEBT_PAYMENT_DATETIME_NAME
    result = DebtPaymentDatetimeRepairResult()
    try:
        with engine.begin() as connection:
            _ensure_migrations_table(connection)
            if _is_migration_applied(connection, name):
                result.skipped_already_applied = True
                return result
            _repair_debt_payment_datetimes(connection, result, name=name, db_path=db_path, backup_dir=backup_dir)
            note = None
            if result.damaged_payments_skipped:
                note = "left unchanged, rows do not net to the latest replacement: " + ", ".join(
                    result.damaged_payments_skipped
                )
            try:
                _mark_migration_applied(connection, name, note=note)
            except IntegrityError as exc:
                raise _MigrationAppliedConcurrently from exc
    except _MigrationAppliedConcurrently:
        LOGGER.warning("%s | already applied by a concurrent startup, skipped", name)
        return DebtPaymentDatetimeRepairResult(skipped_already_applied=True)
    except OperationalError as exc:
        if "readonly" not in str(exc).lower():
            raise
        result.warnings.append("Database is readonly; debt payment datetime repair was skipped.")
        LOGGER.warning("%s | readonly database, skipped", name)
        return result

    LOGGER.info(
        "%s | split_found=%s | repaired=%s | rows_updated=%s | damaged_skipped=%s | customers_recomputed=%s | backup=%s | warnings=%s",
        name,
        result.split_payments_found,
        result.payments_repaired,
        result.rows_updated,
        result.damaged_payments_skipped,
        result.customers_recomputed,
        result.backup_path,
        len(result.warnings),
    )
    return result


def _repair_debt_payment_datetimes(
    connection: object,
    result: DebtPaymentDatetimeRepairResult,
    *,
    name: str,
    db_path: Path | None,
    backup_dir: Path | None,
) -> None:
    rows = (
        connection.execute(
            text(
                "SELECT l.id, l.customer_id, l.ref_id, l.event_type, l.amount_delta, l.transaction_datetime, l.created_at "
                "FROM customer_balance_ledgers AS l "
                "JOIN ("
                "  SELECT customer_id, ref_id FROM customer_balance_ledgers "
                "  WHERE ref_type = 'DEBT_PAYMENT' GROUP BY customer_id, ref_id HAVING COUNT(*) > 1"
                ") AS edited ON edited.customer_id = l.customer_id AND edited.ref_id = l.ref_id "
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

    # (row ids to update, stored datetime value to write, customer id)
    repairs: list[tuple[list[int], object, int]] = []
    for (customer_id, ref_id), group in groups.items():
        # init_db already fills a NULL transaction_datetime from created_at; the fallback is defensive.
        stored = [row["transaction_datetime"] if row["transaction_datetime"] is not None else row["created_at"] for row in group]
        try:
            if any(value is None for value in stored):
                raise ValueError("ledger row without datetime")
            parsed = [_to_datetime(value) for value in stored]
        except ValueError as exc:
            # Never block app startup over one unreadable row.
            message = f"customer {customer_id} ref {ref_id}: {exc}, skipped"
            result.warnings.append(message)
            LOGGER.warning("%s | %s", name, message)
            continue
        if len(set(parsed)) == 1:
            continue
        result.split_payments_found += 1
        replacements = [index for index, row in enumerate(group) if str(row["event_type"]) == "DEBT_PAYMENT"]
        net = sum((_to_decimal(row["amount_delta"]) for row in group), start=Decimal("0"))
        # A healthy edited payment nets to its latest replacement row. Otherwise rows were lost
        # (see _edited_payment_lost_replacement); moving them would only hide that.
        if not replacements or net != _to_decimal(group[replacements[-1]]["amount_delta"]):
            label = f"customer {customer_id} ref {ref_id}"
            result.damaged_payments_skipped.append(label)
            message = f"{label}: rows do not net to the latest replacement, left unchanged (manual repair needed)"
            result.warnings.append(message)
            LOGGER.warning("%s | %s", name, message)
            continue
        target_value = stored[replacements[-1]]
        # Compare stored values, not parsed ones: a NULL transaction_datetime (shown through
        # created_at) sorts first in SQL, so it must be written too.
        row_ids = [int(row["id"]) for row in group if row["transaction_datetime"] != target_value]
        repairs.append((row_ids, target_value, customer_id))

    if not repairs:
        LOGGER.info("%s | no edited payment spans more than one datetime", name)
        return

    result.backup_path = _create_database_backup(db_path, backup_dir, result, name=name)
    affected_customers: set[int] = set()
    for row_ids, target_value, customer_id in repairs:
        for ledger_id in row_ids:
            connection.execute(
                text("UPDATE customer_balance_ledgers SET transaction_datetime = :value WHERE id = :ledger_id"),
                {"value": _to_sql_value(target_value), "ledger_id": ledger_id},
            )
        result.rows_updated += len(row_ids)
        result.payments_repaired += 1
        affected_customers.add(customer_id)

    for customer_id in sorted(affected_customers):
        before = connection.execute(
            text("SELECT current_balance FROM customers WHERE id = :customer_id"),
            {"customer_id": customer_id},
        ).scalar_one_or_none()
        _recompute_customer_balance(connection, customer_id)
        after = connection.execute(
            text("SELECT current_balance FROM customers WHERE id = :customer_id"),
            {"customer_id": customer_id},
        ).scalar_one_or_none()
        if before is not None and _to_decimal(before) != _to_decimal(after):
            # Moving datetimes cannot change a sum; a difference means current_balance had
            # already drifted from the ledger, which the app's own recompute would also correct.
            message = f"customer {customer_id}: current_balance {before} -> {after} (was out of sync with ledger)"
            result.warnings.append(message)
            LOGGER.warning("%s | %s", name, message)
        result.customers_recomputed += 1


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
    result: CustomerInvoicePaymentMigrationResult | DebtPaymentDatetimeRepairResult,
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
        # The user edited this payment (CustomerService.update_debt_payment appends a
        # DEBT_PAYMENT_EDIT_ROLLBACK row plus a replacement DEBT_PAYMENT under the same ref).
        # Those rows are intentional history, not duplicates: never rewrite the ledger here.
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
