from __future__ import annotations

from datetime import datetime
from decimal import Decimal
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker

import core.db
from core.db import Base
from core.enums import InvoiceLineType, UnitMode, UnitType
from modules.customer.controller import CustomerController
from modules.customer.models import Customer, CustomerBalanceLedger
from modules.customer.repository import CustomerRepository
from modules.customer.service import CustomerService
from modules.inventory.models import Product, ProductPrice
from modules.inventory.repository import InventoryRepository
from modules.inventory.service import InventoryService
from modules.sales.models import Invoice
from modules.sales.repository import SalesRepository
from modules.sales.service import SalesService
import modules.orders.models  # noqa: F401
import modules.returns.models  # noqa: F401
from tests.helpers.runtime import TempMainDbRuntime


INVOICE_TIME = datetime(2026, 10, 13, 11, 23, 37)


def _sale_line(product_id: int, quantity: str, unit_price: str) -> dict[str, object]:
    return {"product_id": product_id, "unit_type": UnitType.KG, "quantity": Decimal(quantity), "unit_price": Decimal(unit_price)}


def _return_line(product_id: int, quantity: str, unit_price: str) -> dict[str, object]:
    return {**_sale_line(product_id, quantity, unit_price), "line_type": InvoiceLineType.RETURN}


def _seed_product_and_customer(session_factory: sessionmaker) -> tuple[int, int]:
    with session_factory() as session:
        product = Product(product_code_base="L1", product_name="L1", unit_mode=UnitMode.BAO_KG, is_active=True)
        session.add(product)
        session.flush()
        session.add(ProductPrice(product_id=product.id, unit_type=UnitType.KG, price=Decimal("43500"), is_enabled=True))
        customer = Customer(customer_name="Khach quen", current_balance=Decimal("0"), total_sales=Decimal("0"))
        session.add(customer)
        session.commit()
        return product.id, customer.id


def _invoice_payment_ledger_id(session_factory: sessionmaker, invoice_id: int) -> int:
    with session_factory() as session:
        return session.scalars(
            select(CustomerBalanceLedger.id)
            .where(CustomerBalanceLedger.event_type == "DEBT_PAYMENT")
            .where(CustomerBalanceLedger.source_ref_type == "INVOICE")
            .where(CustomerBalanceLedger.source_ref_id == invoice_id)
            .order_by(CustomerBalanceLedger.id.desc())
        ).first()


class InvoicePaymentSyncTestCase(unittest.TestCase):
    """Invoice-generated payments edited/deleted from history keep invoice.paid_amount in sync."""

    def setUp(self) -> None:
        self.engine = create_engine("sqlite+pysqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, expire_on_commit=False, autoflush=False)
        self.product_id, self.customer_id = _seed_product_and_customer(self.Session)
        self.controller = CustomerController(self.Session)
        self.items = [_sale_line(self.product_id, "1000", "43500")]
        self.invoice_id = self._create_invoice(self.items, paid_amount="32625000")

    def tearDown(self) -> None:
        self.engine.dispose()

    def test_editing_invoice_payment_updates_invoice_paid_amount(self) -> None:
        self.controller.update_debt_payment(self._payment_ledger_id(), Decimal("40000000"))

        self.assertEqual(self._paid_amount(), Decimal("40000000"))
        self.assertEqual(self._balance(), Decimal("3500000"))

    def test_edited_payment_survives_later_invoice_edit(self) -> None:
        self.controller.update_debt_payment(self._payment_ledger_id(), Decimal("40000000"))

        self._sales_service().update_invoice(self.invoice_id, items=self.items, note="sua ghi chu")

        self.assertEqual(self._paid_amount(), Decimal("40000000"))
        self.assertEqual(self._balance(), Decimal("3500000"))

    def test_editing_payment_twice_keeps_latest_amount(self) -> None:
        self.controller.update_debt_payment(self._payment_ledger_id(), Decimal("40000000"))
        self.controller.update_debt_payment(self._payment_ledger_id(), Decimal("43500000"))

        self.assertEqual(self._paid_amount(), Decimal("43500000"))
        self.assertEqual(self._balance(), Decimal("0"))

    def test_deleting_invoice_payment_sets_paid_amount_to_zero(self) -> None:
        self.controller.delete_debt_payment(self._payment_ledger_id())

        self.assertEqual(self._paid_amount(), Decimal("0"))
        self.assertEqual(self._balance(), Decimal("43500000"))

        self._sales_service().update_invoice(self.invoice_id, items=self.items, note="sua ghi chu")

        self.assertEqual(self._paid_amount(), Decimal("0"))
        self.assertEqual(self._balance(), Decimal("43500000"))

    def test_manual_payment_edit_does_not_touch_invoices(self) -> None:
        # Sentinel that differs from the ledger: any re-sync of this invoice would overwrite it.
        self._set_paid_amount(Decimal("1"))
        manual = self.controller.pay_debt(self.customer_id, Decimal("1000000"))

        self.controller.update_debt_payment(manual.id, Decimal("2000000"))
        self.controller.delete_debt_payment(self._latest_manual_payment_id())

        self.assertEqual(self._paid_amount(), Decimal("1"))
        self.assertEqual(self._balance(), Decimal("10875000"))

    def test_failed_paid_amount_sync_rolls_back_payment_edit(self) -> None:
        payment_id = self._payment_ledger_id()

        with patch.object(SalesService, "sync_paid_amount_from_payments", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.controller.update_debt_payment(payment_id, Decimal("40000000"))

        self.assertEqual(self._paid_amount(), Decimal("32625000"))
        self.assertEqual(self._balance(), Decimal("10875000"))
        with self.Session() as session:
            payment_amount = session.get(CustomerBalanceLedger, payment_id).amount_delta
        self.assertEqual(payment_amount, Decimal("-32625000"))

    def _create_invoice(self, items: list[dict[str, object]], *, paid_amount: str) -> int:
        service = self._sales_service()
        invoice = service.create_invoice(
            customer_id=self.customer_id,
            customer_snapshot_name="",
            invoice_datetime=INVOICE_TIME,
            items=items,
            paid_amount=Decimal(paid_amount),
        )
        service._repository.session.commit()
        service._repository.session.close()
        return invoice.id

    def _sales_service(self) -> SalesService:
        return SalesService(
            SalesRepository(self.Session),
            inventory_service=InventoryService(InventoryRepository(self.Session)),
            customer_service=CustomerService(CustomerRepository(self.Session)),
        )

    def _payment_ledger_id(self) -> int:
        return _invoice_payment_ledger_id(self.Session, self.invoice_id)

    def _latest_manual_payment_id(self) -> int:
        with self.Session() as session:
            return session.scalars(
                select(CustomerBalanceLedger.id)
                .where(CustomerBalanceLedger.event_type == "DEBT_PAYMENT")
                .where(CustomerBalanceLedger.source_ref_type.is_(None))
                .order_by(CustomerBalanceLedger.id.desc())
            ).first()

    def _paid_amount(self) -> Decimal:
        with self.Session() as session:
            return session.get(Invoice, self.invoice_id).paid_amount

    def _set_paid_amount(self, value: Decimal) -> None:
        with self.Session() as session:
            session.get(Invoice, self.invoice_id).paid_amount = value
            session.commit()

    def _balance(self) -> Decimal:
        with self.Session() as session:
            return session.get(Customer, self.customer_id).current_balance


class StartupMigrationRegressionTestCase(unittest.TestCase):
    """App start (core.db.init_db) must never rewrite ledgers written by the current services."""

    def test_upgrade_start_then_restart_keeps_mixed_invoice_and_edited_payment_ledgers(self) -> None:
        with TempMainDbRuntime(prefix="ledger-restart-"):
            session_factory = core.db.SessionFactory
            product_id, customer_id = _seed_product_and_customer(session_factory)
            sales = SalesService(
                SalesRepository(session_factory),
                customer_service=CustomerService(CustomerRepository(session_factory)),
            )
            sales.create_invoice(
                customer_id=customer_id,
                customer_snapshot_name="",
                invoice_datetime=datetime(2026, 11, 17, 17, 33, 29),
                items=[_sale_line(product_id, "75", "43500"), _return_line(product_id, "5.9", "38000")],
                paid_amount=Decimal("3038300"),
            )
            paid = sales.create_invoice(
                customer_id=customer_id,
                customer_snapshot_name="",
                invoice_datetime=INVOICE_TIME,
                items=[_sale_line(product_id, "1000", "43500")],
                paid_amount=Decimal("32625000"),
            )
            sales._repository.session.commit()
            sales._repository.session.close()
            # Pre-upgrade style edit (app <= 0.8.9): rollback + replacement rows under the
            # payment's ref, invoice.paid_amount left stale.
            payment_id = _invoice_payment_ledger_id(session_factory, paid.id)
            with core.db.ENGINE.begin() as connection:
                for event_type, amount in (("DEBT_PAYMENT_EDIT_ROLLBACK", "32625000"), ("DEBT_PAYMENT", "-40000000")):
                    connection.execute(
                        text(
                            "INSERT INTO customer_balance_ledgers (customer_id, event_type, ref_type, ref_id, "
                            "source_ref_type, source_ref_id, display_order, amount_delta, balance_after, transaction_datetime) "
                            "SELECT customer_id, :event_type, ref_type, ref_id, source_ref_type, source_ref_id, display_order, "
                            ":amount, 0, transaction_datetime FROM customer_balance_ledgers WHERE id = :payment_id"
                        ),
                        {"event_type": event_type, "amount": amount, "payment_id": payment_id},
                    )
            customer_service = CustomerService(CustomerRepository(session_factory))
            with customer_service._repository.session.begin():
                customer_service._recompute_customer_balance(customer_id, reason="test")
            customer_service._repository.session.close()
            # Simulate a database coming from a version without the run-once markers.
            with core.db.ENGINE.begin() as connection:
                connection.execute(text("DELETE FROM app_migrations"))
            balance_before, rows_before = self._ledger_snapshot(session_factory, customer_id)
            self.assertEqual(balance_before, Decimal("3500000"))
            self.assertEqual(len(rows_before), 6)  # 2 invoices x (charge + payment) + 2 legacy edit rows

            snapshots = []
            for _ in range(2):
                core.db.reset_engine_cache()
                core.db.init_db()
                snapshots.append(self._ledger_snapshot(core.db.SessionFactory, customer_id))
            # First start: the invoice migration keeps the edited payment, the single-row
            # migration folds it into its first row. Second start changes nothing.
            balance_after, rows_after = snapshots[0]
            self.assertEqual(balance_after, balance_before)
            self.assertEqual(
                [row for row in rows_after if row[0] == payment_id or row[0] > payment_id],
                [(payment_id, "DEBT_PAYMENT", Decimal("-40000000"))],
            )
            self.assertEqual(snapshots[1], snapshots[0])

            with core.db.SessionFactory() as session:
                self.assertEqual(session.get(Invoice, paid.id).paid_amount, Decimal("40000000"))

    @staticmethod
    def _ledger_snapshot(session_factory: sessionmaker, customer_id: int) -> tuple[Decimal, tuple[tuple[int, str, Decimal], ...]]:
        with session_factory() as session:
            balance = session.get(Customer, customer_id).current_balance
            rows = session.scalars(
                select(CustomerBalanceLedger).where(CustomerBalanceLedger.customer_id == customer_id).order_by(CustomerBalanceLedger.id)
            ).all()
            return balance, tuple((row.id, row.event_type, row.amount_delta) for row in rows)


if __name__ == "__main__":
    unittest.main()
