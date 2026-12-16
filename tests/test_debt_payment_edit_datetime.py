"""Editing a debt payment's datetime must move the whole payment.

Field report (2026-12-16): after a payment was edited to fix its date, the debt tab showed
that payment with no drop in "Dư nợ khách hàng" and every running balance between the old
and new dates was off by its amount. The original ledger row had kept the old date while
the rollback and replacement rows took the new one.
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

import core.db
from core.db import Base
from core.migrations import (
    MIGRATION_DEBT_PAYMENT_DATETIME_NAME,
    repair_debt_payment_datetimes_once,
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


class DebtPaymentEditDatetimeTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite+pysqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, expire_on_commit=False, autoflush=False)
        self.service = CustomerService(CustomerRepository(self.Session))
        self.controller = CustomerController(self.Session)
        self.customer_id = self._insert_customer()
        self._next_adjustment_ref = 1

    def tearDown(self) -> None:
        self.service._repository.session.close()
        self.engine.dispose()

    # --- the edit itself -------------------------------------------------------------

    def test_screenshot_sequence_shows_every_payment_lowering_the_debt(self) -> None:
        # Same numbers as the customer's screenshot (chiến NĐ, 12/2026).
        self._sale(at(4), "186187500", opening="246351500")
        self.service.pay_debt(self.customer_id, Decimal("50000000"), payment_datetime=at(5))
        self.service.pay_debt(self.customer_id, Decimal("20000000"), payment_datetime=at(11))
        self._sale(at(13), "17000000")
        wrong_date = self.service.pay_debt(self.customer_id, Decimal("50000000"), payment_datetime=at(16))
        self.service.pay_debt(self.customer_id, Decimal("40000000"), payment_datetime=at(15))

        self.controller.update_debt_payment(wrong_date.id, Decimal("50000000"), payment_datetime=at(14))

        rows = self._debt_tab()
        self.assertEqual(
            [(row.transaction_type, row.amount, row.balance_after) for row in rows[:6]],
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
        self._assert_payment_on_one_datetime(wrong_date.ref_id, at(14))

    def test_moving_payment_later_keeps_rows_in_between_unpaid(self) -> None:
        self._sale(at(1), "1000")
        payment = self.service.pay_debt(self.customer_id, Decimal("300"), payment_datetime=at(2))
        self._sale(at(3), "500")

        self.controller.update_debt_payment(payment.id, Decimal("300"), payment_datetime=at(4))

        rows = self._debt_tab()
        self.assertEqual([row.balance_after for row in rows], [Decimal("1200"), Decimal("1500"), Decimal("1000")])
        self._assert_debt_tab_consistent()
        self._assert_payment_on_one_datetime(payment.ref_id, at(4))

    def test_changing_amount_and_datetime_together(self) -> None:
        self._sale(at(1), "1000")
        payment = self.service.pay_debt(self.customer_id, Decimal("300"), payment_datetime=at(5))
        self._sale(at(3), "500")

        self.controller.update_debt_payment(payment.id, Decimal("400"), payment_datetime=at(2))

        rows = self._debt_tab()
        self.assertEqual([row.balance_after for row in rows], [Decimal("1100"), Decimal("600"), Decimal("1000")])
        self._assert_debt_tab_consistent()
        self._assert_payment_on_one_datetime(payment.ref_id, at(2))

    def test_second_edit_moves_rows_left_by_the_first_edit(self) -> None:
        self._sale(at(1), "1000")
        payment = self.service.pay_debt(self.customer_id, Decimal("300"), payment_datetime=at(2))
        self._sale(at(3), "500")
        first = self.controller.update_debt_payment(payment.id, Decimal("300"), payment_datetime=at(4))

        self.controller.update_debt_payment(first.id, Decimal("250"), payment_datetime=at(2))

        self._assert_debt_tab_consistent()
        self._assert_payment_on_one_datetime(payment.ref_id, at(2))
        self.assertEqual(self._customer_balance(), Decimal("1250"))

    def test_edit_without_datetime_keeps_payment_datetime(self) -> None:
        self._sale(at(1), "1000")
        payment = self.service.pay_debt(self.customer_id, Decimal("300"), payment_datetime=at(2))
        self._sale(at(3), "500")

        self.controller.update_debt_payment(payment.id, Decimal("200"))

        self._assert_debt_tab_consistent()
        self._assert_payment_on_one_datetime(payment.ref_id, at(2))
        self.assertEqual(self._customer_balance(), Decimal("1300"))

    # --- repairing rows left behind by the old edit --------------------------------

    def test_repair_moves_rows_to_latest_replacement_datetime(self) -> None:
        payment = self._legacy_moved_payment()
        balance_before = self._customer_balance()
        self.assertFalse(self._debt_tab_consistent())

        result = repair_debt_payment_datetimes_once(self.engine)

        self.assertEqual((result.split_payments_found, result.payments_repaired, result.rows_updated), (1, 1, 1))
        self.assertEqual(result.damaged_payments_skipped, [])
        self.assertEqual(result.customers_recomputed, 1)
        self.assertEqual(result.warnings, [])
        self._assert_payment_on_one_datetime(payment.ref_id, at(14))
        self._assert_debt_tab_consistent()
        self.assertEqual(self._customer_balance(), balance_before)
        self.assertEqual(self._marker_note(), None)

    def test_repair_leaves_payment_that_lost_its_replacement(self) -> None:
        self._sale(at(1), "1000")
        payment = self.service.pay_debt(self.customer_id, Decimal("300"), payment_datetime=at(2))
        self._insert_ledger(event_type="DEBT_PAYMENT_EDIT_ROLLBACK", ref_id=payment.ref_id, amount="300", when=at(4))
        self._recompute()
        before = self._ledger_datetimes(payment.ref_id)

        result = repair_debt_payment_datetimes_once(self.engine)

        self.assertEqual(result.split_payments_found, 1)
        self.assertEqual(result.payments_repaired, 0)
        self.assertEqual(result.damaged_payments_skipped, [f"customer {self.customer_id} ref {payment.ref_id}"])
        self.assertTrue(any(f"ref {payment.ref_id}" in warning for warning in result.warnings))
        self.assertEqual(self._ledger_datetimes(payment.ref_id), before)
        self.assertIn(f"ref {payment.ref_id}", self._marker_note() or "")

    def test_repair_handles_several_customers_including_an_edit_back_to_the_first_date(self) -> None:
        moved = self._legacy_moved_payment()
        first_customer = self.customer_id
        self.customer_id = self._insert_customer()
        self._sale(at(1), "1000")
        payment = self.service.pay_debt(self.customer_id, Decimal("300"), payment_datetime=at(2))
        self._sale(at(3), "500")
        to_later = self.controller.update_debt_payment(payment.id, Decimal("300"), payment_datetime=at(4))
        self.controller.update_debt_payment(to_later.id, Decimal("300"), payment_datetime=at(2))
        # Old edits left the first edit's rollback and replacement at the 4th.
        with self.engine.begin() as connection:
            connection.execute(
                text("UPDATE customer_balance_ledgers SET transaction_datetime = :when WHERE id IN (:a, :b)"),
                {"when": stored(at(4)), "a": to_later.id - 1, "b": to_later.id},
            )
        self._recompute()

        result = repair_debt_payment_datetimes_once(self.engine)

        self.assertEqual((result.split_payments_found, result.payments_repaired, result.customers_recomputed), (2, 2, 2))
        self._assert_payment_on_one_datetime(payment.ref_id, at(2))
        self._assert_debt_tab_consistent()
        self.customer_id = first_customer
        self._assert_payment_on_one_datetime(moved.ref_id, at(14))
        self._assert_debt_tab_consistent()

    def test_repair_skips_unreadable_datetime_without_blocking_startup(self) -> None:
        payment = self._legacy_moved_payment()
        with self.engine.begin() as connection:
            connection.execute(
                text("UPDATE customer_balance_ledgers SET transaction_datetime = 'not a date' WHERE id = :id"),
                {"id": payment.id},
            )

        result = repair_debt_payment_datetimes_once(self.engine)

        self.assertEqual(result.payments_repaired, 0)
        self.assertTrue(any(f"ref {payment.ref_id}" in warning for warning in result.warnings))
        self.assertIsNone(self._marker_note())

    def test_repair_ignores_rows_that_differ_only_in_datetime_format(self) -> None:
        payment = self.service.pay_debt(self.customer_id, Decimal("300"), payment_datetime=at(2))
        self.controller.update_debt_payment(payment.id, Decimal("300"))
        with self.engine.begin() as connection:
            connection.execute(
                text("UPDATE customer_balance_ledgers SET transaction_datetime = '2026-12-02 09:00:00' WHERE id = :id"),
                {"id": payment.id},
            )

        result = repair_debt_payment_datetimes_once(self.engine)

        self.assertEqual((result.split_payments_found, result.rows_updated), (0, 0))

    def test_repair_writes_replacement_created_at_when_its_datetime_is_null(self) -> None:
        payment = self._legacy_moved_payment()
        replacement_id = self._ledger_ids(payment.ref_id)[-1]
        with self.engine.begin() as connection:
            connection.execute(
                text(
                    "UPDATE customer_balance_ledgers SET transaction_datetime = NULL, "
                    "created_at = '2026-12-14 09:00:00.000000' WHERE id = :id"
                ),
                {"id": replacement_id},
            )

        repair_debt_payment_datetimes_once(self.engine)

        with self.engine.connect() as connection:
            stored = connection.execute(
                text("SELECT transaction_datetime FROM customer_balance_ledgers WHERE ref_id = :ref_id ORDER BY id"),
                {"ref_id": payment.ref_id},
            ).scalars().all()
        self.assertEqual(stored, ["2026-12-14 09:00:00.000000"] * 3)
        self._assert_debt_tab_consistent()

    def test_repair_runs_once(self) -> None:
        payment = self._legacy_moved_payment()
        self.assertTrue(repair_debt_payment_datetimes_once(self.engine).payments_repaired)

        # Anything written after the first run is never touched again.
        with self.engine.begin() as connection:
            connection.execute(
                text("UPDATE customer_balance_ledgers SET transaction_datetime = :when WHERE id = :id"),
                {"when": stored(at(20)), "id": payment.id},
            )
        second = repair_debt_payment_datetimes_once(self.engine)

        self.assertTrue(second.skipped_already_applied)
        self.assertEqual(second.rows_updated, 0)
        self.assertEqual(self._ledger_datetimes(payment.ref_id)[0], at(20))

    def test_repair_backs_up_only_when_something_moves(self) -> None:
        with tempfile.TemporaryDirectory(prefix="debt-payment-datetime-") as tmp:
            root = Path(tmp)
            for case, needs_repair in (("clean", False), ("moved", True)):
                db_path = root / case / "app.db"
                db_path.parent.mkdir()
                backup_dir = root / case / "backups"
                file_engine = create_engine(f"sqlite+pysqlite:///{db_path.as_posix()}")
                try:
                    Base.metadata.create_all(file_engine)
                    self._use_engine(file_engine)
                    self.customer_id = self._insert_customer()
                    if needs_repair:
                        self._legacy_moved_payment()
                    first = repair_debt_payment_datetimes_once(file_engine, db_path=db_path, backup_dir=backup_dir)
                    second = repair_debt_payment_datetimes_once(file_engine, db_path=db_path, backup_dir=backup_dir)
                finally:
                    self.service._repository.session.close()
                    file_engine.dispose()

                self.assertEqual(first.backup_path is not None, needs_repair, case)
                self.assertTrue(second.skipped_already_applied, case)
                self.assertEqual(len(list(backup_dir.glob("*.db"))) if backup_dir.exists() else 0, int(needs_repair), case)

    def test_repair_on_readonly_database_is_skipped_without_error(self) -> None:
        with tempfile.TemporaryDirectory(prefix="debt-payment-datetime-ro-") as tmp:
            db_path = Path(tmp) / "app.db"
            writable = create_engine(f"sqlite+pysqlite:///{db_path.as_posix()}")
            Base.metadata.create_all(writable)
            writable.dispose()
            readonly = create_engine(f"sqlite+pysqlite:///file:{db_path.as_posix()}?mode=ro&uri=true")
            try:
                result = repair_debt_payment_datetimes_once(readonly)
            finally:
                readonly.dispose()

        self.assertFalse(result.skipped_already_applied)
        self.assertTrue(any("readonly" in warning.lower() for warning in result.warnings))

    def test_app_startup_repairs_existing_database_once(self) -> None:
        with TempMainDbRuntime(prefix="debt-payment-datetime-startup-"):
            self._use_engine(core.db.ENGINE)
            self.customer_id = self._insert_customer()
            payment = self._legacy_moved_payment()
            with self.engine.begin() as connection:
                connection.execute(
                    text("DELETE FROM app_migrations WHERE name = :name"),
                    {"name": MIGRATION_DEBT_PAYMENT_DATETIME_NAME},
                )
            self.assertFalse(self._debt_tab_consistent())

            core.db.init_db()

            self._assert_payment_on_one_datetime(payment.ref_id, at(14))
            self._assert_debt_tab_consistent()
            self.assertIsNone(self._marker_note())
            self.service._repository.session.close()

    # --- helpers ---------------------------------------------------------------------

    def _legacy_moved_payment(self):
        """What the old edit produced: rollback + replacement at the new date, original left behind."""
        self._sale(at(4), "432539000")
        self._sale(at(13), "17000000")
        payment = self.service.pay_debt(self.customer_id, Decimal("50000000"), payment_datetime=at(16))
        self.service.pay_debt(self.customer_id, Decimal("40000000"), payment_datetime=at(15))
        self.controller.update_debt_payment(payment.id, Decimal("50000000"), payment_datetime=at(14))
        with self.engine.begin() as connection:
            connection.execute(
                text("UPDATE customer_balance_ledgers SET transaction_datetime = :when WHERE id = :id"),
                {"when": stored(at(16)), "id": payment.id},
            )
        self._recompute()
        return payment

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

    def _sale(self, when: datetime, amount: str, *, opening: str | None = None) -> None:
        # A manual adjustment stands in for a sale: same ledger shape, no invoice needed.
        if opening is not None:
            self.service.adjust_balance(
                self.customer_id,
                Decimal(opening),
                ref_type="OPENING_BALANCE",
                ref_id=self.customer_id,
                event_type="OPENING_BALANCE",
                transaction_datetime=datetime(2026, 1, 1),
            )
        self.service.adjust_balance(
            self.customer_id,
            Decimal(amount),
            ref_type="BALANCE_ADJUSTMENT",
            ref_id=self._next_adjustment_ref,
            event_type="BALANCE_ADJUSTMENT",
            transaction_datetime=when,
            display_order=5,
        )
        self._next_adjustment_ref += 1

    def _insert_ledger(self, *, event_type: str, ref_id: int, amount: str, when: datetime) -> None:
        with self.engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO customer_balance_ledgers "
                    "(customer_id, event_type, ref_type, ref_id, amount_delta, balance_after, transaction_datetime, display_order) "
                    "VALUES (:customer_id, :event_type, 'DEBT_PAYMENT', :ref_id, :amount, 0, :when, 30)"
                ),
                {"customer_id": self.customer_id, "event_type": event_type, "ref_id": ref_id, "amount": amount, "when": stored(when)},
            )

    def _recompute(self) -> None:
        repository = CustomerRepository(self.Session)
        service = CustomerService(repository)
        with repository.session.begin():
            service._recompute_customer_balance(self.customer_id, reason="test")
        repository.session.close()

    def _debt_tab(self):
        return list(self.controller.list_customer_debt_history(self.customer_id))

    def _debt_tab_consistent(self) -> bool:
        # Oldest first: each shown balance is the previous one plus this row's own change.
        running = Decimal("0")
        for row in reversed(self._debt_tab()):
            delta = -row.amount if row.transaction_kind in {"DEBT_PAYMENT", "RETURN"} else row.amount
            running += delta
            if row.balance_after != running:
                return False
        return running == self._customer_balance()

    def _assert_debt_tab_consistent(self) -> None:
        rows = [(row.transaction_type, row.amount, row.balance_after) for row in self._debt_tab()]
        self.assertTrue(self._debt_tab_consistent(), rows)

    def _assert_payment_on_one_datetime(self, ref_id: int, expected: datetime) -> None:
        self.assertEqual(set(self._ledger_datetimes(ref_id)), {expected})

    def _ledger_datetimes(self, ref_id: int) -> list[datetime]:
        repository = CustomerRepository(self.Session)
        try:
            return [row.effective_transaction_datetime for row in repository.list_ledgers_by_ref(self.customer_id, "DEBT_PAYMENT", ref_id)]
        finally:
            repository.session.close()

    def _ledger_ids(self, ref_id: int) -> list[int]:
        repository = CustomerRepository(self.Session)
        try:
            return [row.id for row in repository.list_ledgers_by_ref(self.customer_id, "DEBT_PAYMENT", ref_id)]
        finally:
            repository.session.close()

    def _customer_balance(self) -> Decimal:
        with self.Session() as session:
            return session.get(Customer, self.customer_id).current_balance

    def _marker_note(self) -> str | None:
        with self.engine.connect() as connection:
            row = connection.execute(
                text("SELECT name, note FROM app_migrations WHERE name = :name"),
                {"name": MIGRATION_DEBT_PAYMENT_DATETIME_NAME},
            ).one()
        return row.note


if __name__ == "__main__":
    unittest.main()
