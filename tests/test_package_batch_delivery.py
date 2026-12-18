import unittest

from database import (
    init_db,
    AsyncSessionLocal,
    create_order,
    add_images_to_order,
    create_delivery_batch,
    get_delivery_batch,
    get_order_by_id,
    update_delivery_batch_selection,
    claim_delivery_batch,
    complete_delivery_batch,
    mark_delivery_batch_needs_review,
    cancel_order_for_loader_issue,
)
from models import OrderPackage


class TestPackageBatchWorkflow(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await init_db()

    async def _make_order_with_packages(self):
        order = await create_order(
            email="package-batch-" + self.id().replace(".", "-") + "@example.com",
            client_chat_id=-100123456789,
            package="420 CP + 880 CP",
            category="A",
            package_items=[
                {"package_type": "normal", "package_key": "420", "formatted": "420 CP", "total_cp": 420},
                {"package_type": "normal", "package_key": "880", "formatted": "880 CP", "total_cp": 880},
            ],
        )
        updated, duplicate = await add_images_to_order(order.id, [("batch-image-" + self.id(), "photo")])
        self.assertFalse(duplicate)
        self.assertIsNotNone(updated)
        refreshed = await get_order_by_id(order.id)
        return refreshed, refreshed.packages

    async def test_partial_then_final_package_delivery(self):
        order, packages = await self._make_order_with_packages()
        self.assertEqual(len(packages), 2)

        first = await create_delivery_batch(order.id, [order.images[0].id], -100222333444, 9001)
        confirmed = await update_delivery_batch_selection(first.id, [packages[0].id], "confirmed")
        self.assertIsNotNone(confirmed)
        self.assertTrue(await claim_delivery_batch(first.id))
        self.assertFalse(await claim_delivery_batch(first.id))

        result = await complete_delivery_batch(first.id)
        self.assertIsNotNone(result)
        self.assertFalse(result["all_delivered"])

        refreshed = await get_delivery_batch(first.id)
        statuses = {p.id: p.status for p in refreshed.order.packages}
        self.assertEqual(statuses[packages[0].id], "Delivered")
        self.assertEqual(statuses[packages[1].id], "Pending")
        self.assertEqual(refreshed.order.status, "Pending")

        # A later loader upload can deliver the remaining package.
        second = await create_delivery_batch(order.id, [order.images[0].id], -100222333444, 9002)
        confirmed_second = await update_delivery_batch_selection(second.id, [packages[1].id], "confirmed")
        self.assertIsNotNone(confirmed_second)
        self.assertTrue(await claim_delivery_batch(second.id))
        final = await complete_delivery_batch(second.id)
        self.assertIsNotNone(final)
        self.assertTrue(final["all_delivered"])

        final_batch = await get_delivery_batch(second.id)
        self.assertEqual(final_batch.order.status, "Delivered")
        self.assertTrue(all(p.status == "Delivered" for p in final_batch.order.packages))

    async def test_same_package_cannot_be_reserved_by_two_batches(self):
        order, packages = await self._make_order_with_packages()
        first = await create_delivery_batch(order.id, [order.images[0].id], -100222333444, 9011)
        second = await create_delivery_batch(order.id, [order.images[0].id], -100222333444, 9012)

        self.assertIsNotNone(await update_delivery_batch_selection(first.id, [packages[0].id], "confirmed"))
        self.assertIsNone(await update_delivery_batch_selection(second.id, [packages[0].id], "confirmed"))

    async def test_batch_cannot_be_claimed_before_confirmation(self):
        order, packages = await self._make_order_with_packages()
        batch = await create_delivery_batch(order.id, [order.images[0].id], -100222333444, 9021)
        self.assertFalse(await claim_delivery_batch(batch.id))
        self.assertIsNotNone(await update_delivery_batch_selection(batch.id, [packages[0].id], "confirmed"))
        self.assertTrue(await claim_delivery_batch(batch.id))

    async def test_loader_issue_cancels_order_but_preserves_delivered_package(self):
        order, packages = await self._make_order_with_packages()
        async with AsyncSessionLocal() as session:
            package = await session.get(OrderPackage, packages[0].id)
            package.status = "Delivered"
            await session.commit()

        refreshed, cancelled = await cancel_order_for_loader_issue(order.id)
        self.assertTrue(cancelled)
        self.assertEqual(refreshed.status, "Cancelled")
        self.assertEqual({p.id: p.status for p in refreshed.packages}[packages[0].id], "Delivered")
        self.assertEqual({p.id: p.status for p in refreshed.packages}[packages[1].id], "Cancelled")

    async def test_cancel_helper_cancels_fully_undelivered_order(self):
        order, _ = await self._make_order_with_packages()
        refreshed, cancelled = await cancel_order_for_loader_issue(order.id)
        self.assertTrue(cancelled)
        self.assertEqual(refreshed.status, "Cancelled")

    async def test_loader_issue_cancels_order_and_blocks_open_batches(self):
        order, packages = await self._make_order_with_packages()
        batch = await create_delivery_batch(order.id, [order.images[0].id], -100222333444, 9041)
        confirmed = await update_delivery_batch_selection(batch.id, [packages[0].id], "confirmed")
        self.assertIsNotNone(confirmed)
        cancelled_order, cancelled = await cancel_order_for_loader_issue(order.id)
        self.assertTrue(cancelled)
        self.assertEqual(cancelled_order.status, "Cancelled")
        self.assertFalse(await claim_delivery_batch(batch.id))
        self.assertIsNone(await update_delivery_batch_selection(batch.id, [packages[0].id], "confirmed"))
        refreshed = await get_delivery_batch(batch.id)
        self.assertEqual(refreshed.state, "cancelled")

    async def test_uncertain_delivery_is_locked_for_manual_review(self):
        order, packages = await self._make_order_with_packages()
        batch = await create_delivery_batch(order.id, [order.images[0].id], -100222333444, 9031)
        self.assertIsNotNone(await update_delivery_batch_selection(batch.id, [packages[0].id], "confirmed"))
        self.assertTrue(await claim_delivery_batch(batch.id))
        self.assertTrue(await mark_delivery_batch_needs_review(batch.id))
        self.assertFalse(await claim_delivery_batch(batch.id))
        refreshed = await get_delivery_batch(batch.id)
        self.assertEqual(refreshed.state, "needs_review")


if __name__ == "__main__":
    unittest.main()
