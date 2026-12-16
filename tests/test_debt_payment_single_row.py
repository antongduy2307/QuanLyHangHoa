"""A debt payment is exactly one ledger row, and the debt tab follows the ledger order.

Field report (2026-12-16): after a payment was edited to fix its date, the debt tab showed
that payment with no drop in "Dư nợ khách hàng". Edits used to append a rollback row and a
replacement row; the original row kept the old date, so the running balances between the
two dates were off by the payment. Edits now change the payment row in place, and a
run-once migration folds the rows older edits left behind.
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

import core.db
from core.db import Base
from core.enums import InvoiceStatus
from core.migrations import (
    MIGRATION_DEBT_PAYMENT_SINGLE_ROW_NAME,
    collapse_debt_payments_to_single_row_once,
)
from modules.customer.controller import CustomerController
from modules.customer.models import Customer
from modules.customer.repository import CustomerRepository
from modules.customer.service import CustomerService
import modules.inventory.models  # noqa: F401
import modules.returns.models  # noqa: F401
import modules.sales.models  # noqa: F401
from tests.helpers.runtime import TempMainDbRuntime


def at(day: int, hour: int = 9) -> datetime:
    return datetime(2026, 12, day, hour, 0, 0)


def stored(moment: datetime) -> str:
    """The text SQLAlchemy writes for a DateTime column in SQLite."""
    return moment.strftime("%Y-%m-%d %H:%M:%S.%f")


class _LedgerTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._use_engine(create_engine("sqlite+pysqlite:///:memory:"))
        Base.metadata.create_all(self.engine)
        self.customer_id = self._insert_customer()
        self._next_ref = 1

    def tearDown(self) -> None:
        self.service._repository.session.close()
        self.engine.dispose()

    def _use_engine(self, engine) -> None:
        self.engine = engine
        self.Session = sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
        self.service = CustomerService(CustomerRepository(self.Session))
        self.controller = CustomerController(self.Session)

    def _insert_customer(self) -> int:
        with self.engine.begin() as connection:
            result = connection.execute(
                text("INSERT INTO customers (customer_name, current_balance, total_sales, is_walk_in) VALUES ('Khach', 0, 0, 0)")
            )
            return int(result.lastrowid)

    def _sale(self, when: datetime, amount: str) -> None:
        # A manual adjustment stands in for a sale: same ledger shape, no invoice needed.
        self.service.adjust_balance(
            self.customer_id,
            Decimal(amount),
            ref_type="BALANCE_ADJUSTMENT",
            ref_id=self._next_ref,
            event_type="BALANCE_ADJUSTMENT",
            transaction_datetime=when,
        )
        self._next_ref += 1

    def _legacy_payment(self, rows: list[tuple[str, str, datetime]], *, note: str | None = None) -> int:
        """Insert the rows an old edit left under one payment ref: (event_type, amount, when)."""
        ref_id = 900_000 + self._next_ref
        self._next_ref += 1
        with self.engine.begin() as connection:
            for index, (event_type, amount, when) in enumerate(rows):
                connection.execute(
                    text(
                        "INSERT INTO customer_balance_ledgers (customer_id, event_type, ref_type, ref_id, amount_delta, "
                        "balance_after, transaction_datetime, display_order, note) "
                        "VALUES (:customer_id, :event_type, 'DEBT_PAYMENT', :ref_id, :amount, 0, :when, 30, :note)"
                    ),
                    {
                        "customer_id": self.customer_id,
                        "event_type": event_type,
                        "ref_id": ref_id,
                        "amount": amount,
                        "when": stored(when),
                        "note": f"{note} #{index}" if note else None,
                    },
                )
        self._recompute()
        return ref_id

    def _link(self, ref_id: int, invoice_id: int, *, only_first: bool = False) -> None:
        condition = " AND id = (SELECT MIN(id) FROM customer_balance_ledgers WHERE ref_id = :ref_id)" if only_first else ""
        with self.engine.begin() as connection:
            connection.execute(
                text(f"UPDATE customer_balance_ledgers SET source_ref_type = 'INVOICE', source_ref_id = :invoice_id WHERE ref_id = :ref_id{condition}"),
                {"ref_id": ref_id, "invoice_id": invoice_id},
            )

    def _insert_invoice(self, paid_amount: str) -> int:
        with self.engine.begin() as connection:
            result = connection.execute(
                text(
                    "INSERT INTO invoices (invoice_code, customer_id, customer_snapshot_name, invoice_datetime, total_amount, paid_amount, status) "
                    "VALUES ('HD-T', :customer_id, 'Khach', :when, 1000, :paid, :status)"
                ),
                {"customer_id": self.customer_id, "when": stored(at(1)), "paid": paid_amount, "status": InvoiceStatus.COMPLETED.value},
            )
            return int(result.lastrowid)

    def _paid_amount(self, invoice_id: int) -> Decimal:
        with self.engine.connect() as connection:
            return Decimal(str(connection.execute(text("SELECT paid_amount FROM invoices WHERE id = :id"), {"id": invoice_id}).scalar_one()))

    def _split_rows(self) -> int:
        with self.engine.connect() as connection:
            return connection.execute(
                text("SELECT COUNT(*) FROM (SELECT 1 FROM customer_balance_ledgers GROUP BY customer_id, ref_type, ref_id HAVING COUNT(*) > 1)")
            ).scalar_one()

    def _recompute(self) -> None:
        repository = CustomerRepository(self.Session)
        service = CustomerService(repository)
        with repository.session.begin():
            service._recompute_customer_balance(self.customer_id, reason="test")
        repository.session.close()

    def _debt_tab(self):
        return list(self.controller.list_customer_debt_history(self.customer_id))

    def _debt_tab_consistent(self) -> bool:
        # Oldest first: each shown balance is the previous shown balance plus this row's change.
        previous = Decimal("0")
        for row in reversed(self._debt_tab()):
            delta = -row.amount if row.transaction_kind in {"DEBT_PAYMENT", "RETURN"} else row.amount
            if row.balance_after != previous + delta:
                return False
            previous = row.balance_after
        return previous == self._customer_balance()

    def _assert_debt_tab_consistent(self) -> None:
        rows = [(row.transaction_type, row.amount, row.balance_after) for row in self._debt_tab()]
        self.assertTrue(self._debt_tab_consistent(), rows)

    def _payment_rows(self, ref_id: int) -> list[tuple[int, str, Decimal, datetime, str | None]]:
        repository = CustomerRepository(self.Session)
        try:
            return [
                (row.id, row.event_type, row.amount_delta, row.effective_transaction_datetime, row.note)
                for row in repository.list_ledgers_by_ref(self.customer_id, "DEBT_PAYMENT", ref_id)
            ]
        finally:
            repository.session.close()

    def _customer_balance(self) -> Decimal:
        with self.Session() as session:
            return session.get(Customer, self.customer_id).current_balance

    def _marker_note(self) -> str | None:
        with self.engine.connect() as connection:
            return connection.execute(
                text("SELECT note FROM app_migrations WHERE name = :name"),
                {"name": MIGRATION_DEBT_PAYMENT_SINGLE_ROW_NAME},
            ).scalar_one()


class DebtPaymentEditTestCase(_LedgerTestCase):
    def test_screenshot_sequence_shows_every_payment_lowering_the_debt(self) -> None:
        # Same numbers as the customer's screenshot (chiến NĐ, 12/2026).
        self._sale(datetime(2026, 1, 1), "246351500")
        self._sale(at(4), "186187500")
        self.service.pay_debt(self.customer_id, Decimal("50000000"), payment_datetime=at(5))
        self.service.pay_debt(self.customer_id, Decimal("20000000"), payment_datetime=at(11))
        self._sale(at(13), "17000000")
        wrong_date = self.service.pay_debt(self.customer_id, Decimal("50000000"), payment_datetime=at(16))
        self.service.pay_debt(self.customer_id, Decimal("40000000"), payment_datetime=at(15))

        self.controller.update_debt_payment(wrong_date.id, Decimal("50000000"), payment_datetime=at(14))

        self.assertEqual(
            [(row.transaction_type, row.amount, row.balance_after) for row in self._debt_tab()[:6]],
            [
                ("Trả nợ", Decimal("40000000"), Decimal("289539000")),
                ("Trả nợ", Decimal("50000000"), Decimal("329539000")),
                ("Điều chỉnh công nợ", Decimal("17000000"), Decimal("379539000")),
                ("Trả nợ", Decimal("20000000"), Decimal("362539000")),
                ("Trả nợ", Decimal("50000000"), Decimal("382539000")),
                ("Điều chỉnh công nợ", Decimal("186187500"), Decimal("432539000")),
            ],
        )
        self._assert_debt_tab_consistent()
        self.assertEqual(self._payment_rows(wrong_date.ref_id), [(wrong_date.id, "DEBT_PAYMENT", Decimal("-50000000"), at(14), None)])

    def test_edit_changes_the_one_row_in_place(self) -> None:
        self._sale(at(1), "1000")
        payment = self.service.pay_debt(self.customer_id, Decimal("300"), note="cu", payment_datetime=at(5))
        self._sale(at(3), "500")

        updated = self.controller.update_debt_payment(payment.id, Decimal("400"), note="moi", payment_datetime=at(2))

        self.assertEqual(updated.id, payment.id)
        self.assertEqual(self._payment_rows(payment.ref_id), [(payment.id, "DEBT_PAYMENT", Decimal("-400"), at(2), "moi")])
        self.assertEqual([row.balance_after for row in self._debt_tab()], [Decimal("1100"), Decimal("600"), Decimal("1000")])
        self._assert_debt_tab_consistent()

    def test_moving_payment_later_keeps_rows_in_between_unpaid(self) -> None:
        self._sale(at(1), "1000")
        payment = self.service.pay_debt(self.customer_id, Decimal("300"), payment_datetime=at(2))
        self._sale(at(3), "500")

        self.controller.update_debt_payment(payment.id, Decimal("300"), payment_datetime=at(4))

        self.assertEqual([row.balance_after for row in self._debt_tab()], [Decimal("1200"), Decimal("1500"), Decimal("1000")])
        self._assert_debt_tab_consistent()

    def test_edit_without_datetime_keeps_payment_datetime(self) -> None:
        self._sale(at(1), "1000")
        payment = self.service.pay_debt(self.customer_id, Decimal("300"), payment_datetime=at(2))

        self.controller.update_debt_payment(payment.id, Decimal("200"))

        self.assertEqual(self._payment_rows(payment.ref_id), [(payment.id, "DEBT_PAYMENT", Decimal("-200"), at(2), None)])
        self.assertEqual(self._customer_balance(), Decimal("800"))

    def test_edit_onto_the_exact_datetime_of_another_payment(self) -> None:
        # Same datetime and display order: the ledger breaks the tie by row id, and the
        # debt tab must follow the same order.
        self._sale(at(1), "1000")
        later = self.service.pay_debt(self.customer_id, Decimal("300"), payment_datetime=at(16))
        self.service.pay_debt(self.customer_id, Decimal("100"), payment_datetime=at(14))

        self.controller.update_debt_payment(later.id, Decimal("300"), payment_datetime=at(14))

        self._assert_debt_tab_consistent()
        self.assertEqual(self._customer_balance(), Decimal("600"))

    def test_edit_folds_rows_left_by_an_old_style_edit(self) -> None:
        self._sale(at(1), "1000")
        ref_id = self._legacy_payment(
            [("DEBT_PAYMENT", "-300", at(5)), ("DEBT_PAYMENT_EDIT_ROLLBACK", "300", at(2)), ("DEBT_PAYMENT", "-300", at(2))]
        )
        latest_id = self._payment_rows(ref_id)[-1][0]
        first_id = self._payment_rows(ref_id)[0][0]

        self.controller.update_debt_payment(latest_id, Decimal("250"))

        self.assertEqual(self._payment_rows(ref_id), [(first_id, "DEBT_PAYMENT", Decimal("-250"), at(2), None)])
        self.assertEqual(self._customer_balance(), Decimal("750"))
        self._assert_debt_tab_consistent()


    def test_edit_keeps_the_invoice_link_of_an_old_style_payment(self) -> None:
        self._sale(at(1), "1000")
        ref_id = self._legacy_payment(
            [("DEBT_PAYMENT", "-300", at(2)), ("DEBT_PAYMENT_EDIT_ROLLBACK", "300", at(2)), ("DEBT_PAYMENT", "-300", at(2))]
        )
        self._link(ref_id, 7, only_first=True)

        self.controller.update_debt_payment(self._payment_rows(ref_id)[-1][0], Decimal("200"))

        self.assertEqual(self.service.total_source_debt_payments(self.customer_id, "INVOICE", 7), Decimal("200"))
        self.service._repository.session.close()


class DebtPaymentSingleRowMigrationTestCase(_LedgerTestCase):
    def test_split_edit_is_folded_into_its_first_row(self) -> None:
        self._sale(at(4), "432539000")
        self._sale(at(13), "17000000")
        ref_id = self._legacy_payment(
            [
                ("DEBT_PAYMENT", "-50000000", at(16)),
                ("DEBT_PAYMENT_EDIT_ROLLBACK", "50000000", at(14)),
                ("DEBT_PAYMENT", "-50000000", at(14)),
            ],
            note="ghi chu",
        )
        self.service.pay_debt(self.customer_id, Decimal("40000000"), payment_datetime=at(15))
        first_id = self._payment_rows(ref_id)[0][0]
        balance = self._customer_balance()
        self.assertFalse(self._debt_tab_consistent())

        result = collapse_debt_payments_to_single_row_once(self.engine)

        self.assertEqual((result.payments_merged, result.rows_deleted, result.customers_recomputed), (1, 2, 1))
        self.assertEqual(result.warnings, [])
        # Net amount, plus the latest edit's datetime and note.
        self.assertEqual(self._payment_rows(ref_id), [(first_id, "DEBT_PAYMENT", Decimal("-50000000"), at(14), "ghi chu #2")])
        self.assertEqual(self._customer_balance(), balance)
        self._assert_debt_tab_consistent()
        self.assertIsNone(self._marker_note())

    def test_edit_back_to_first_date_and_amount_change_fold_to_latest(self) -> None:
        self._sale(at(1), "1000")
        ref_id = self._legacy_payment(
            [
                ("DEBT_PAYMENT", "-300", at(2)),
                ("DEBT_PAYMENT_EDIT_ROLLBACK", "300", at(4)),
                ("DEBT_PAYMENT", "-300", at(4)),
                ("DEBT_PAYMENT_EDIT_ROLLBACK", "300", at(2)),
                ("DEBT_PAYMENT", "-250", at(2)),
            ]
        )

        collapse_debt_payments_to_single_row_once(self.engine)

        self.assertEqual([row[1:4] for row in self._payment_rows(ref_id)], [("DEBT_PAYMENT", Decimal("-250"), at(2))])
        self.assertEqual(self._customer_balance(), Decimal("750"))
        self._assert_debt_tab_consistent()

    def test_lost_replacement_with_zero_net_is_removed(self) -> None:
        self._sale(at(1), "1000")
        ref_id = self._legacy_payment([("DEBT_PAYMENT", "-300", at(2)), ("DEBT_PAYMENT_EDIT_ROLLBACK", "300", at(2))])

        result = collapse_debt_payments_to_single_row_once(self.engine)

        self.assertEqual(result.damaged_payments_removed, [f"customer {self.customer_id} ref {ref_id}"])
        self.assertEqual(self._payment_rows(ref_id), [])
        self.assertEqual(self._customer_balance(), Decimal("1000"))
        self._assert_debt_tab_consistent()
        self.assertIn(f"ref {ref_id} removed", self._marker_note() or "")

    def test_lost_replacements_raising_the_debt_become_a_balance_adjustment(self) -> None:
        # Customer 77's shape: two rollbacks survived, both replacements were deleted.
        self._sale(at(1), "200000000")
        ref_id = self._legacy_payment(
            [
                ("DEBT_PAYMENT", "-110000000", at(2)),
                ("DEBT_PAYMENT_EDIT_ROLLBACK", "110000000", at(2)),
                ("DEBT_PAYMENT_EDIT_ROLLBACK", "110111500", at(2)),
            ]
        )
        with self.engine.begin() as connection:
            connection.execute(
                text("UPDATE customer_balance_ledgers SET source_ref_type = 'INVOICE', source_ref_id = 77 WHERE ref_id = :ref_id"),
                {"ref_id": ref_id},
            )
        balance = self._customer_balance()

        result = collapse_debt_payments_to_single_row_once(self.engine)

        self.assertEqual(result.damaged_payments_to_adjustment, [f"customer {self.customer_id} ref {ref_id}"])
        self.assertEqual(self._payment_rows(ref_id), [])
        self.assertEqual(self._customer_balance(), balance)
        newest = self._debt_tab()[0]
        self.assertEqual((newest.transaction_type, newest.amount), ("Điều chỉnh công nợ", Decimal("110111500")))
        self._assert_debt_tab_consistent()
        # No longer linked to the invoice: editing that invoice must not remove it.
        self.assertEqual(self.service.remove_source_debt_payments(self.customer_id, "INVOICE", 77), ())
        self.service._repository.session.commit()
        self.assertEqual(self._customer_balance(), balance)

    def test_duplicate_replacements_keep_what_the_ledger_deducted(self) -> None:
        self._sale(at(1), "1000")
        ref_id = self._legacy_payment([("DEBT_PAYMENT", "-300", at(2)), ("DEBT_PAYMENT", "-300", at(2))])

        result = collapse_debt_payments_to_single_row_once(self.engine)

        self.assertEqual(result.damaged_payments_reduced, [f"customer {self.customer_id} ref {ref_id}"])
        self.assertEqual([row[1:3] for row in self._payment_rows(ref_id)], [("DEBT_PAYMENT", Decimal("-600"))])
        self.assertEqual(self._customer_balance(), Decimal("400"))
        self._assert_debt_tab_consistent()

    def test_lost_replacement_without_any_payment_row_keeps_first_row_details(self) -> None:
        self._sale(at(1), "1000")
        ref_id = self._legacy_payment(
            [("DEBT_PAYMENT_EDIT_ROLLBACK", "-300", at(2)), ("DEBT_PAYMENT_EDIT_ROLLBACK", "-100", at(3))], note="goc"
        )
        with self.engine.begin() as connection:
            connection.execute(text("UPDATE customer_balance_ledgers SET display_order = 0 WHERE ref_id = :ref_id"), {"ref_id": ref_id})

        result = collapse_debt_payments_to_single_row_once(self.engine)

        self.assertEqual(result.damaged_payments_reduced, [f"customer {self.customer_id} ref {ref_id}"])
        self.assertEqual([row[1:] for row in self._payment_rows(ref_id)], [("DEBT_PAYMENT", Decimal("-400"), at(2), "goc #0")])
        with self.engine.connect() as connection:
            order = connection.execute(text("SELECT display_order FROM customer_balance_ledgers WHERE ref_id = :ref_id"), {"ref_id": ref_id}).scalar_one()
        self.assertEqual(order, 30)
        self._assert_debt_tab_consistent()

    def test_several_customers_null_datetime_and_mixed_formats(self) -> None:
        first_customer = self.customer_id
        self._sale(at(1), "1000")
        mixed = self._legacy_payment([("DEBT_PAYMENT", "-300", at(2)), ("DEBT_PAYMENT_EDIT_ROLLBACK", "300", at(2)), ("DEBT_PAYMENT", "-300", at(2))])
        with self.engine.begin() as connection:
            connection.execute(
                text("UPDATE customer_balance_ledgers SET transaction_datetime = '2026-12-02 09:00:00' WHERE id = (SELECT MIN(id) FROM customer_balance_ledgers WHERE ref_id = :ref_id)"),
                {"ref_id": mixed},
            )
        self.customer_id = self._insert_customer()
        self._sale(at(1), "800")
        nulled = self._legacy_payment([("DEBT_PAYMENT", "-200", at(5)), ("DEBT_PAYMENT_EDIT_ROLLBACK", "200", at(3)), ("DEBT_PAYMENT", "-200", at(3))])
        with self.engine.begin() as connection:
            connection.execute(
                text(
                    "UPDATE customer_balance_ledgers SET transaction_datetime = NULL, created_at = :created "
                    "WHERE id = (SELECT MAX(id) FROM customer_balance_ledgers WHERE ref_id = :ref_id)"
                ),
                {"created": stored(at(3)), "ref_id": nulled},
            )

        result = collapse_debt_payments_to_single_row_once(self.engine)

        self.assertEqual((result.payments_merged, result.customers_recomputed), (2, 2))
        self.assertEqual([row[2:4] for row in self._payment_rows(nulled)], [(Decimal("-200"), at(3))])
        self._assert_debt_tab_consistent()
        self.customer_id = first_customer
        self.assertEqual([row[2:4] for row in self._payment_rows(mixed)], [(Decimal("-300"), at(2))])
        self._assert_debt_tab_consistent()
        self.assertEqual(self._split_rows(), 0)

    def test_first_link_wins_when_only_some_rows_are_linked(self) -> None:
        self._sale(at(1), "1000")
        ref_id = self._legacy_payment([("DEBT_PAYMENT", "-300", at(2)), ("DEBT_PAYMENT_EDIT_ROLLBACK", "300", at(2)), ("DEBT_PAYMENT", "-300", at(2))])
        self._link(ref_id, 7, only_first=True)

        result = collapse_debt_payments_to_single_row_once(self.engine)

        self.assertEqual(self.service.total_source_debt_payments(self.customer_id, "INVOICE", 7), Decimal("300"))
        self.service._repository.session.close()
        self.assertEqual(result.payments_merged, 1)

    def test_rows_linked_to_different_invoices_keep_the_first_and_warn(self) -> None:
        self._sale(at(1), "1000")
        ref_id = self._legacy_payment([("DEBT_PAYMENT", "-300", at(2)), ("DEBT_PAYMENT_EDIT_ROLLBACK", "300", at(2)), ("DEBT_PAYMENT", "-300", at(2))])
        self._link(ref_id, 8)
        self._link(ref_id, 7, only_first=True)

        result = collapse_debt_payments_to_single_row_once(self.engine)

        self.assertEqual(self.service.total_source_debt_payments(self.customer_id, "INVOICE", 7), Decimal("300"))
        self.assertEqual(self.service.total_source_debt_payments(self.customer_id, "INVOICE", 8), Decimal("0"))
        self.service._repository.session.close()
        self.assertTrue(any("different sources" in warning for warning in result.warnings))

    def test_invoice_paid_amount_follows_rewritten_payments(self) -> None:
        self._sale(at(1), "1000")
        invoice_id = self._insert_invoice(paid_amount="300")
        ref_id = self._legacy_payment([("DEBT_PAYMENT", "-300", at(2)), ("DEBT_PAYMENT_EDIT_ROLLBACK", "300", at(2))])
        self._link(ref_id, invoice_id)

        result = collapse_debt_payments_to_single_row_once(self.engine)

        self.assertEqual(self._paid_amount(invoice_id), Decimal("0"))
        self.assertEqual(len(result.invoice_paid_amounts_synced), 1)
        self.assertIn("paid_amount synced", self._marker_note() or "")

    def test_total_that_already_disagreed_with_the_ledger_is_kept(self) -> None:
        self._sale(at(1), "1000")
        self._legacy_payment([("DEBT_PAYMENT", "-300", at(5)), ("DEBT_PAYMENT_EDIT_ROLLBACK", "300", at(2)), ("DEBT_PAYMENT", "-300", at(2))])
        with self.engine.begin() as connection:
            connection.execute(text("UPDATE customers SET current_balance = 5000 WHERE id = :id"), {"id": self.customer_id})

        result = collapse_debt_payments_to_single_row_once(self.engine)

        self.assertEqual(self._customer_balance(), Decimal("5000"))
        self.assertEqual(len(result.totals_out_of_sync_kept), 1)
        self.assertIn("customer total kept", self._marker_note() or "")

    def test_concurrent_start_that_wrote_the_marker_first_rolls_this_run_back(self) -> None:
        self._sale(at(1), "1000")
        ref_id = self._legacy_payment([("DEBT_PAYMENT", "-300", at(5)), ("DEBT_PAYMENT_EDIT_ROLLBACK", "300", at(2)), ("DEBT_PAYMENT", "-300", at(2))])

        with patch("core.migrations._mark_migration_applied", side_effect=IntegrityError("insert", {}, Exception("dup"))):
            result = collapse_debt_payments_to_single_row_once(self.engine)

        self.assertTrue(result.skipped_already_applied)
        self.assertEqual(len(self._payment_rows(ref_id)), 3)

    def test_failed_backup_changes_nothing_and_retries_next_start(self) -> None:
        with tempfile.TemporaryDirectory(prefix="debt-payment-single-row-backup-") as tmp:
            db_path = Path(tmp) / "app.db"
            file_engine = create_engine(f"sqlite+pysqlite:///{db_path.as_posix()}")
            try:
                Base.metadata.create_all(file_engine)
                self._use_engine(file_engine)
                self.customer_id = self._insert_customer()
                ref_id = self._legacy_payment([("DEBT_PAYMENT", "-300", at(5)), ("DEBT_PAYMENT_EDIT_ROLLBACK", "300", at(2)), ("DEBT_PAYMENT", "-300", at(2))])
                with patch("core.migrations._create_database_backup", return_value=None):
                    failed = collapse_debt_payments_to_single_row_once(file_engine, db_path=db_path, backup_dir=Path(tmp) / "backups")
                rows_after_failure = len(self._payment_rows(ref_id))
                retried = collapse_debt_payments_to_single_row_once(file_engine, db_path=db_path, backup_dir=Path(tmp) / "backups")
                rows_after_retry = len(self._payment_rows(ref_id))
            finally:
                self.service._repository.session.close()
                file_engine.dispose()

        self.assertTrue(any("backup failed" in warning.lower() for warning in failed.warnings))
        self.assertEqual(rows_after_failure, 3)
        self.assertEqual((retried.payments_merged, rows_after_retry), (1, 1))

    def test_stale_running_balances_are_recomputed(self) -> None:
        # Data from before every write recomputed balances: stored in entry order, not ledger order.
        payment = self.service.pay_debt(self.customer_id, Decimal("300"), payment_datetime=at(1))
        self._sale(at(2), "300")
        with self.engine.begin() as connection:
            connection.execute(text("UPDATE customer_balance_ledgers SET balance_after = 0 WHERE id = :id"), {"id": payment.id})
            connection.execute(text("UPDATE customer_balance_ledgers SET balance_after = 300 WHERE id != :id"), {"id": payment.id})
        self.assertFalse(self._debt_tab_consistent())

        result = collapse_debt_payments_to_single_row_once(self.engine)

        self.assertEqual((result.payments_merged, result.customers_recomputed), (0, 1))
        self._assert_debt_tab_consistent()
        self.assertEqual(self._customer_balance(), Decimal("0"))

    def test_unreadable_datetime_is_skipped_without_blocking_startup(self) -> None:
        ref_id = self._legacy_payment([("DEBT_PAYMENT", "-300", at(5)), ("DEBT_PAYMENT", "-300", at(2))])
        with self.engine.begin() as connection:
            connection.execute(
                text("UPDATE customer_balance_ledgers SET transaction_datetime = 'not a date' WHERE ref_id = :ref_id AND amount_delta = -300 AND id = (SELECT MIN(id) FROM customer_balance_ledgers WHERE ref_id = :ref_id)"),
                {"ref_id": ref_id},
            )

        result = collapse_debt_payments_to_single_row_once(self.engine)

        with self.engine.connect() as connection:
            remaining = connection.execute(
                text("SELECT COUNT(*) FROM customer_balance_ledgers WHERE ref_id = :ref_id"), {"ref_id": ref_id}
            ).scalar_one()
        self.assertEqual(remaining, 2)
        self.assertTrue(any(f"ref {ref_id}" in warning for warning in result.warnings))

    def test_runs_once(self) -> None:
        ref_id = self._legacy_payment([("DEBT_PAYMENT", "-300", at(5)), ("DEBT_PAYMENT_EDIT_ROLLBACK", "300", at(2)), ("DEBT_PAYMENT", "-300", at(2))])
        self.assertEqual(collapse_debt_payments_to_single_row_once(self.engine).payments_merged, 1)

        # Anything written after the first run is never touched again.
        self._legacy_payment([("DEBT_PAYMENT", "-100", at(6)), ("DEBT_PAYMENT_EDIT_ROLLBACK", "100", at(3)), ("DEBT_PAYMENT", "-100", at(3))])
        second = collapse_debt_payments_to_single_row_once(self.engine)

        self.assertTrue(second.skipped_already_applied)
        self.assertEqual(second.rows_deleted, 0)
        self.assertEqual(len(self._payment_rows(ref_id)), 1)

    def test_backs_up_only_when_something_changes(self) -> None:
        with tempfile.TemporaryDirectory(prefix="debt-payment-single-row-") as tmp:
            root = Path(tmp)
            for case, needs_change in (("clean", False), ("split", True)):
                db_path = root / case / "app.db"
                db_path.parent.mkdir()
                backup_dir = root / case / "backups"
                file_engine = create_engine(f"sqlite+pysqlite:///{db_path.as_posix()}")
                try:
                    Base.metadata.create_all(file_engine)
                    self._use_engine(file_engine)
                    self.customer_id = self._insert_customer()
                    self._sale(at(1), "1000")
                    self.service.pay_debt(self.customer_id, Decimal("100"), payment_datetime=at(2))
                    if needs_change:
                        self._legacy_payment([("DEBT_PAYMENT", "-300", at(5)), ("DEBT_PAYMENT_EDIT_ROLLBACK", "300", at(2)), ("DEBT_PAYMENT", "-300", at(2))])
                    first = collapse_debt_payments_to_single_row_once(file_engine, db_path=db_path, backup_dir=backup_dir)
                    second = collapse_debt_payments_to_single_row_once(file_engine, db_path=db_path, backup_dir=backup_dir)
                finally:
                    self.service._repository.session.close()
                    file_engine.dispose()

                self.assertEqual(first.backup_path is not None, needs_change, case)
                self.assertTrue(second.skipped_already_applied, case)
                self.assertEqual(len(list(backup_dir.glob("*.db"))) if backup_dir.exists() else 0, int(needs_change), case)

    def test_readonly_database_is_skipped_without_error(self) -> None:
        with tempfile.TemporaryDirectory(prefix="debt-payment-single-row-ro-") as tmp:
            db_path = Path(tmp) / "app.db"
            writable = create_engine(f"sqlite+pysqlite:///{db_path.as_posix()}")
            Base.metadata.create_all(writable)
            writable.dispose()
            readonly = create_engine(f"sqlite+pysqlite:///file:{db_path.as_posix()}?mode=ro&uri=true")
            try:
                result = collapse_debt_payments_to_single_row_once(readonly)
            finally:
                readonly.dispose()

        self.assertFalse(result.skipped_already_applied)
        self.assertTrue(any("readonly" in warning.lower() for warning in result.warnings))

    def test_app_startup_folds_existing_database_once(self) -> None:
        with TempMainDbRuntime(prefix="debt-payment-single-row-startup-"):
            self._use_engine(core.db.ENGINE)
            self.customer_id = self._insert_customer()
            self._sale(at(1), "1000")
            ref_id = self._legacy_payment([("DEBT_PAYMENT", "-300", at(5)), ("DEBT_PAYMENT_EDIT_ROLLBACK", "300", at(2)), ("DEBT_PAYMENT", "-300", at(2))])
            self._sale(at(3), "500")
            with self.engine.begin() as connection:
                connection.execute(text("DELETE FROM app_migrations WHERE name = :name"), {"name": MIGRATION_DEBT_PAYMENT_SINGLE_ROW_NAME})
            self.assertFalse(self._debt_tab_consistent())

            core.db.init_db()

            self.assertEqual([row[1:4] for row in self._payment_rows(ref_id)], [("DEBT_PAYMENT", Decimal("-300"), at(2))])
            self._assert_debt_tab_consistent()
            self.assertIsNone(self._marker_note())
            self.service._repository.session.close()


if __name__ == "__main__":
    unittest.main()
