# Accounting / Billing

Accounting / Billing is available to bakery office staff, administrators, and logins assigned the ACCOUNTING role. Accounting-only logins open this tab after sign-in and do not receive customer, production, order-editing, or master-data permissions.

## Selecting complete orders

Only Delivered orders are eligible. Filter by delivery date range, customer, order number, and export status. The default is All delivered orders, so exporting an order keeps it visible with an Exported label. Choose Not exported when preparing a batch containing only orders that have never been exported. Select one or more complete orders on the current page, or choose All matching orders to export the whole filtered result across every page. The matching order count and fulfilled total describe the full result, not just the visible page. Every selected order includes all of its saved line items.

The app rejects an export if the previewed order selection changed or another person exported those orders before the request was processed. Refresh and review the current selection. No successful export changes delivery status or marks an order invoiced or paid.

## CSV and Excel

- **Accounting CSV:** one row per order line, repeating order/customer/delivery-location references. Contains ordered quantity, fulfilled quantity, shortage quantity, unit and pack size, saved unit price, original amount, and fulfilled amount. Zero-fulfilled lines remain in this file.
- **Excel workbook:** Orders and Line items sheets with the same saved data. Identifiers and ZIP codes retain leading zeros, dates are sortable dates, and monetary values are numeric. Large batches use the entire selection; Excel's native worksheet row limit still applies. Accounting CSV is available for larger files, and large download responses are streamed in chunks.

Location is the full delivery address of the order's selected customer location, including city, state, and ZIP. Store name, location ID, store code, store number, street address, city, state, and ZIP are also separate columns. The exporter never substitutes a different location or the customer's corporate address. If no delivery address is recorded, the location's name is retained as a fallback. Older snapshots without address fields cannot reconstruct an address that was never saved in that export.

The files contain bakery data for accounting to review and import into its own accounting system. There is no separate NetSuite CSV option, setup screen, A/R account requirement, or NetSuite customer/item column. Existing integration fields remain in the database for compatibility, but new exports do not read or depend on them. Old setup bookmarks redirect to Accounting / Billing.

## ExternalID

ExternalID is the permanent bakery order key, in the form `DFB-ORDER-<order ID>`. Every line of the same order shares this value, and later exports of that order keep it. It lets accounting group the rows into one invoice and match the same order on later imports. It is not a customer/location identifier or a confirmation that an invoice exists in NetSuite. Order line ID identifies a specific bakery order line. The EXP reference identifies a particular saved export batch, which may contain many orders.

## History and changes

Each successful new export stores an immutable snapshot of its orders, full line items, selected delivery address, fulfillment revision, and total. Every successful file request, including another download of that same export or a different format, records the requesting user, time, format, and export reference. Files are generated before an event is committed; generation failures create no export/history records. The event confirms a file was generated and served, not that the browser saved it or that an accounting system imported it.

Download history lists individual requests. Open an export to inspect its saved orders and lines and download that original version again. Order details also link to their accounting export history. Repeat requests for a previously generated format return the original file bytes. Original historical files, including previously downloaded legacy CSV files, remain available unchanged; new legacy-format exports cannot be generated. Create a new export from Delivered orders to obtain the current columns and delivery address.

Changing fulfillment increments the order's fulfillment revision. If it differs from the most recent export, Accounting / Billing flags Changed since export. A new export captures the latest fulfilled values and returns the order to Exported; earlier exports retain their original values. Restoring a quantity to its original ordered amount is also a fulfillment change. Merely downloading an old export again does not clear the flag.

The live order/invoice always continues to show the latest saved fulfillment quantities and totals. Accounting snapshots do not freeze it. There is no manual downloaded/imported checkbox and no NetSuite API connection or automatic imported/paid status. Accounting handles import mapping and any subsequent invoice adjustments in its own system.
