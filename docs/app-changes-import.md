# App Changes catalog replacement

The product sheet in `App changes 10-24-2026 req 2.xlsx` is authoritative for the standard catalog. `Customer Overrides` is authoritative for customer special prices. `List by Customer` is not imported: existing customer selections remain intact.

Run a comparison first (this rolls back all database writes):

```powershell
.venv/Scripts/python.exe manage.py import_app_changes 'App changes 10-24-2026 req 2.xlsx' --effective-date 2026-11-29 --report artifacts/app-changes-import/preview.json
```

Review the JSON changes, then repeat with `--apply` and a separate report path. Choose the effective date explicitly; the example is the initial replacement date. `--actor-id` optionally attributes audit records to an existing operator. The workbook is input data and must be supplied separately; it is not bundled with the application.

- Product ID plus SKU identifies a product. Blank SKUs are supported without inventing barcodes. Distinct IDs sharing a SKU, and distinct SKUs sharing an ID, stay separate.
- All 16 source columns are retained. Cost is source metadata; wholesale, retail, and return prices populate their respective zone-price fields. Only direct same-row return-price references to zone prices are evaluated; unsupported formulas are rejected.
- Missing tray capacity stays unknown. Products lacking complete zone prices stay inactive. Nothing is interpreted as a free price simply because a source cell is blank.
- The six categories are Cake DFB, Arcania, Fine Pastry, Grocery, Bread, and Cakes. Bespoke cake products use Cakes but remain excluded from the regular ordering catalog by their cake-request relationship.
- Old source-backed products absent from the replacement are deactivated. Bespoke cake products and existing order lines are preserved.
- Customer names are normalized for punctuation, whitespace, case, and accents, and must match one existing account. Conflicting duplicate override prices fail the entire import. Identical duplicate customer/ID prices are consolidated; an override applies to every product sharing that ID.
- Earlier price periods remain available for historical dates; changed prices begin on the specified effective date. A same-date correction is audited. Current overrides absent from the workbook are closed. Future price periods require reconciliation before replacement.
- Existing orders, fulfillment values, saved accounting files, customer assignments, and saved default lists are not rewritten. Every changed master record is audited. Validation errors roll back the entire replacement. Repeating an unchanged import creates no further changes.

The initial dry run identified 251 standard products (250 priced/active), 23 additions, and 105 customer/product overrides from 103 workbook rows. No Nelson-only products were found. Existing matched products differed in 222 categories, 9 tray capacities, and 14 return-price values.
