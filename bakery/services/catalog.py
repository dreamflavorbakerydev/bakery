"""Customer catalogs: the complete active catalog unless a custom list is configured."""
from django.db.models import Exists, OuterRef

from bakery.models import CakeRequest, CustomerProduct, Product


def uses_custom_catalog(customer, configured=None):
    if customer.catalog_mode != 'AUTO':
        return customer.catalog_mode == 'CUSTOM'
    return bool(configured) if configured is not None else CustomerProduct.objects.filter(customer=customer).exists()


def product_is_available(customer, product):
    """Use the same default/full-catalog and custom-list rules as ordering."""
    if not customer.active or not product.active or hasattr(product, 'cake_request'):
        return False
    return not uses_custom_catalog(customer) or CustomerProduct.objects.filter(
        customer=customer, product=product, active=True).exists()


def catalog_links(customer):
    if not customer.active:
        return []
    configured = list(CustomerProduct.objects.filter(customer=customer).select_related('product').annotate(
        is_custom_cake=Exists(CakeRequest.objects.filter(product_id=OuterRef('product_id')))))
    if uses_custom_catalog(customer, configured):
        # Inactive rows still mean this customer has an explicitly configured list.
        return [link for link in configured if link.active and link.product.active and not link.is_custom_cake]
    by_product = {link.product_id: link for link in configured}
    return [by_product.get(product.pk) or CustomerProduct(customer=customer, product=product)
            for product in Product.objects.filter(active=True, cake_request__isnull=True).order_by('product_name', 'pk')]
