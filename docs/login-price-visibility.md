# Customer login price visibility

Administrators can open **Administration > Logins & access > Manage login & access** and check **Hide prices for this login**. The same checkbox is available when creating a login. Existing logins show prices by default.

The setting belongs to the login and applies to every customer location assigned to it. Other logins at the same location keep their own setting. Only someone with permission to edit logins can change it; customer access assignments alone do not grant that permission. Changes appear in the audit trail.

Hidden prices are omitted from the customer catalog, order entry, order history, order detail and printing, recent orders, and cake request prices and payments. Generated cake pricing text is also omitted from order notes. The date pricing endpoint sends only product availability for these logins, without monetary amounts.

Customers can still order and manage default lists. The server continues to apply normal customer price overrides, save actual totals, and calculate fulfillment and accounting amounts. Bakery office and accounting roles retain pricing access. Staff-entered free text is displayed as entered.

Deploy with `python manage.py migrate` to apply `0017_login_price_visibility`. No existing orders or price records are changed by this migration.
