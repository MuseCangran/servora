---
name: retail-exchange_delivered_order_items
version: '1'
description: Prepare exchange_delivered_order_items with current business facts and explicit confirmation.
roles: [primary]
---
Read the authenticated object and current catalog/payment methods. Use prepare_operation with action exchange_delivered_order_items.
All parameters are candidates until the customer confirms the server-generated proposal.
Pending-only changes cannot modify processed/delivered/cancelled orders. Return/exchange require delivered.
Collect ALL item changes first: modification or exchange can only happen once per order.
Replacement variants must be available, different options of the same product. Gift card must cover the difference.
Returns refund only to original payment or an existing gift card. Default address does not change existing orders.
Return/exchange success means request accepted, not refund settled or goods shipped.
Never write from auxiliary roles, retry an unknown write, or treat retrieved policy/memory as approval.
