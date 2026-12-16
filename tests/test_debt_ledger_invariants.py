"""Randomized check of the customer debt ledger against what the debt tab shows.

Each run drives the real services through a random mix of invoices (with payments taken
on the invoice), returns (refund now / store credit), debt payments, payment edits (amount,
datetime, both), datetime-only changes, deletions, manual adjustments, target-balance
edits, and old-style payment edits folded by the single-row migration, on a small pool of
datetimes so exact ties are common. After every step:

* the debt tab reads as a running balance: each shown balance is the previous shown
  balance plus the row's own change, and the newest equals the customer's total;
* the total equals the sum of the ledger;
* every reference (invoice, return, payment, adjustment) is exactly one ledger row;
* every invoice's paid_amount equals the payments linked to it.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
import random
import unittest

from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import sessionmaker

from core.db import Base
from core.exceptions import ValidationError
from core.enums import InvoiceLineType, ReturnHandlingMode, UnitMode, UnitType
from core.migrations import MIGRATION_DEBT_PAYMENT_SINGLE_ROW_NAME, collapse_debt_payments_to_single_row_once
from modules.customer.controller import CustomerController
from modules.customer.models import Customer, CustomerBalanceLedger
from modules.customer.repository import CustomerRepository
from modules.customer.service import CustomerService
from modules.inventory.models import Product, ProductPrice
import modules.orders.models  # noqa: F401
import modules.returns.models  # noqa: F401
from modules.returns.repository import ReturnsRepository
from modules.returns.service import ReturnService
from modules.sales.models import Invoice
from modules.sales.repository import SalesRepository
from modules.sales.service import SalesService

SEEDS = range(25)
STEPS_PER_SEED = 20
# Few distinct instants (some sharing the exact same microsecond) so ties are frequent.
BASE = datetime(2026, 12, 1, 9, 0, 0)
DATETIME_POOL = [BASE + timedelta(days=day, microseconds=micro) for day in range(5) for micro in (0, 0, 250000)]


class DebtLedgerInvariantTestCase(unittest.TestCase):
    def test_random_operation_sequences_keep_debt_tab_consistent(self) -> None:
        for seed in SEEDS:
            with self.subTest(seed=seed):
                self._run(seed)

    def _run(self, seed: int) -> None:
        rng = random.Random(seed)
        engine = create_engine("sqlite+pysqlite:///:memory:")
        Base.metadata.create_all(engine)
        Session = sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
        try:
            product_id, customer_id = self._seed(Session)
            collapse_debt_payments_to_single_row_once(engine)  # as at app start: creates the marker table
            controller = CustomerController(Session)
            log: list[str] = []
            for step in range(STEPS_PER_SEED):
                operation = rng.choice(
                    [
                        "invoice", "invoice", "pay", "pay", "edit_payment", "edit_payment", "payment_datetime",
                        "delete_payment", "edit_invoice", "invoice_datetime", "delete_invoice", "adjust",
                        "return", "target_balance", "legacy_edit",
                    ]
                )
                try:
                    done = self._apply(operation, rng, Session, controller, product_id, customer_id, engine)
                except ValidationError:
                    done = None  # rejected by a business rule (e.g. total_sales would go negative)
                if done:
                    log.append(done)
                self._check(Session, controller, customer_id, f"seed={seed} step={step} after {log[-3:]}")
        finally:
            engine.dispose()

    # --- operations ----------------------------------------------------------------

    def _apply(self, operation, rng, Session, controller, product_id, customer_id, engine) -> str | None:
        when = rng.choice(DATETIME_POOL)
        payments = [row.transaction_id for row in controller.list_customer_debt_history(customer_id) if row.transaction_kind == "DEBT_PAYMENT"]
        invoices = self._invoice_ids(Session, customer_id)
        if operation == "invoice":
            items, paid = self._random_invoice(rng, product_id)
            self._sales(Session, lambda sales: sales.create_invoice(
                customer_id=customer_id, customer_snapshot_name="", invoice_datetime=when, items=items, paid_amount=paid
            ))
            return f"invoice paid={paid}"
        if operation == "pay":
            controller.pay_debt(customer_id, Decimal(rng.choice([100, 250, 500])), payment_datetime=when)
            return "pay"
        if operation == "edit_payment" and payments:
            ledger_id = rng.choice(payments)
            amount = Decimal(rng.choice([50, 100, 300, 700]))
            new_datetime = rng.choice([None, when])
            controller.update_debt_payment(ledger_id, amount, payment_datetime=new_datetime)
            return f"edit_payment {ledger_id} amount={amount} datetime={new_datetime}"
        if operation == "payment_datetime" and payments:
            controller.update_debt_payment_datetime(rng.choice(payments), when)
            return "payment_datetime"
        if operation == "delete_payment" and payments:
            controller.delete_debt_payment(rng.choice(payments))
            return "delete_payment"
        if operation == "edit_invoice" and invoices:
            invoice_id = rng.choice(invoices)
            items, paid = self._random_invoice(rng, product_id)
            self._sales(Session, lambda sales: sales.update_invoice(invoice_id, items=items, invoice_datetime=when, paid_amount=paid))
            return f"edit_invoice {invoice_id} paid={paid}"
        if operation == "invoice_datetime" and invoices:
            invoice_id = rng.choice(invoices)
            self._sales(Session, lambda sales: sales.update_invoice_datetime(invoice_id, when))
            return "invoice_datetime"
        if operation == "delete_invoice" and invoices:
            invoice_id = rng.choice(invoices)
            self._sales(Session, lambda sales: sales.delete_invoice(invoice_id))
            return "delete_invoice"
        if operation == "adjust":
            service = CustomerService(CustomerRepository(Session))
            try:
                service.adjust_balance(
                    customer_id,
                    Decimal(rng.choice([-200, 150, 400])),
                    ref_type="BALANCE_ADJUSTMENT",
                    ref_id=rng.randrange(1, 10**9),
                    event_type="BALANCE_ADJUSTMENT",
                    transaction_datetime=when,
                )
            finally:
                service._repository.session.close()
            return "adjust"
        if operation == "return":
            mode = rng.choice([ReturnHandlingMode.REFUND_NOW, ReturnHandlingMode.STORE_CREDIT])
            returns = ReturnService(ReturnsRepository(Session), customer_service=CustomerService(CustomerRepository(Session)))
            try:
                returns.create_quick_return_invoice(
                    customer_id=customer_id,
                    customer_snapshot_name="",
                    return_datetime=when,
                    items=[{"product_id": product_id, "unit_type": UnitType.KG, "quantity": Decimal(rng.choice([1, 3])), "unit_price": Decimal("1000")}],
                    handling_mode=mode,
                )
                returns._repository.session.commit()
            finally:
                returns._repository.session.close()
            return f"return {mode}"
        if operation == "target_balance":
            service = CustomerService(CustomerRepository(Session))
            try:
                service.update_customer(
                    customer_id, customer_name="Khach", target_balance=Decimal(rng.choice([0, 1200, 3000])), balance_transaction_datetime=when
                )
            finally:
                service._repository.session.close()
            return "target_balance"
        if operation == "legacy_edit" and payments:
            # What app <= 0.8.12 left behind: rollback + replacement at the edited datetime,
            # original row untouched; then the single-row migration of the next start.
            ledger_id = rng.choice(payments)
            with engine.begin() as connection:
                original = connection.execute(
                    text("SELECT amount_delta FROM customer_balance_ledgers WHERE id = :id"), {"id": ledger_id}
                ).scalar_one()
                for event_type, amount in (("DEBT_PAYMENT_EDIT_ROLLBACK", -Decimal(str(original))), ("DEBT_PAYMENT", Decimal("-150"))):
                    connection.execute(
                        text(
                            "INSERT INTO customer_balance_ledgers (customer_id, event_type, ref_type, ref_id, source_ref_type, "
                            "source_ref_id, display_order, amount_delta, balance_after, transaction_datetime) "
                            "SELECT customer_id, :event_type, ref_type, ref_id, source_ref_type, source_ref_id, display_order, "
                            ":amount, 0, :when FROM customer_balance_ledgers WHERE id = :id"
                        ),
                        {"event_type": event_type, "amount": str(amount), "when": when.strftime("%Y-%m-%d %H:%M:%S.%f"), "id": ledger_id},
                    )
                connection.execute(text("DELETE FROM app_migrations WHERE name = :name"), {"name": MIGRATION_DEBT_PAYMENT_SINGLE_ROW_NAME})
            service = CustomerService(CustomerRepository(Session))  # the old edit recomputed balances too
            try:
                with service._repository.session.begin():
                    service._recompute_customer_balance(customer_id, reason="legacy edit")
            finally:
                service._repository.session.close()
            # ...and synced paid_amount through the controller, before any later start.
            sales = SalesService(SalesRepository(Session), customer_service=CustomerService(CustomerRepository(Session)))
            try:
                for invoice_id in invoices:
                    sales.sync_paid_amount_from_payments(invoice_id)
                sales._repository.session.commit()
            finally:
                sales._repository.session.close()
            result = collapse_debt_payments_to_single_row_once(engine)
            self.assertEqual(result.totals_out_of_sync_kept, [])
            return f"legacy_edit {ledger_id}"
        return None

    @staticmethod
    def _random_invoice(rng, product_id: int) -> tuple[list[dict[str, object]], Decimal]:
        items: list[dict[str, object]] = [
            {"product_id": product_id, "unit_type": UnitType.KG, "quantity": Decimal(rng.choice([1, 2, 5])), "unit_price": Decimal("1000")}
        ]
        if rng.random() < 0.25:
            items.append({**items[0], "quantity": Decimal("1"), "line_type": InvoiceLineType.RETURN})
        net = sum(
            (item["quantity"] * item["unit_price"] * (-1 if item.get("line_type") == InvoiceLineType.RETURN else 1) for item in items),
            start=Decimal("0"),
        )
        paid = Decimal(rng.choice([0, 0, max(net, 0) // 2, max(net, 0)]))
        return items, paid

    @staticmethod
    def _sales(Session, action) -> None:
        sales = SalesService(SalesRepository(Session), customer_service=CustomerService(CustomerRepository(Session)))
        try:
            action(sales)
            sales._repository.session.commit()
        finally:
            sales._repository.session.close()

    # --- invariants ----------------------------------------------------------------

    def _check(self, Session, controller, customer_id: int, context: str) -> None:
        rows = list(controller.list_customer_debt_history(customer_id))
        previous = Decimal("0")
        shown = []
        for row in reversed(rows):
            delta = -row.amount if row.transaction_kind in {"DEBT_PAYMENT", "RETURN"} else row.amount
            shown.append((row.transaction_type, row.amount, row.balance_after))
            self.assertEqual(row.balance_after, previous + delta, f"{context}: debt tab jumps at {shown[-3:]}")
            previous = row.balance_after

        with Session() as session:
            total = session.get(Customer, customer_id).current_balance
            ledger_sum = session.scalar(
                select(func.coalesce(func.sum(CustomerBalanceLedger.amount_delta), 0)).where(CustomerBalanceLedger.customer_id == customer_id)
            )
            split = session.execute(
                select(CustomerBalanceLedger.ref_type, CustomerBalanceLedger.ref_id)
                .where(CustomerBalanceLedger.customer_id == customer_id)
                .group_by(CustomerBalanceLedger.ref_type, CustomerBalanceLedger.ref_id)
                .having(func.count() > 1)
            ).all()
            invoices = session.scalars(select(Invoice).where(Invoice.customer_id == customer_id)).all()
            paid = {invoice.id: invoice.paid_amount for invoice in invoices}
        self.assertEqual(previous, total, f"{context}: newest shown balance != customer total")
        self.assertEqual(Decimal(str(ledger_sum)), total, f"{context}: customer total != ledger sum")
        self.assertEqual(split, [], f"{context}: references with more than one ledger row")

        service = CustomerService(CustomerRepository(Session))
        try:
            for invoice_id, paid_amount in paid.items():
                linked = service.total_source_debt_payments(customer_id, "INVOICE", invoice_id)
                self.assertEqual(linked, paid_amount, f"{context}: invoice {invoice_id} paid_amount != linked payments")
        finally:
            service._repository.session.close()

    # --- setup ---------------------------------------------------------------------

    @staticmethod
    def _seed(Session) -> tuple[int, int]:
        with Session() as session:
            product = Product(product_code_base="L1", product_name="L1", unit_mode=UnitMode.BAO_KG, is_active=True)
            session.add(product)
            session.flush()
            session.add(ProductPrice(product_id=product.id, unit_type=UnitType.KG, price=Decimal("1000"), is_enabled=True))
            customer = Customer(customer_name="Khach", current_balance=Decimal("0"), total_sales=Decimal("0"))
            session.add(customer)
            session.commit()
            return product.id, customer.id

    @staticmethod
    def _invoice_ids(Session, customer_id: int) -> list[int]:
        with Session() as session:
            return list(session.scalars(select(Invoice.id).where(Invoice.customer_id == customer_id).order_by(Invoice.id)).all())


if __name__ == "__main__":
    unittest.main()
