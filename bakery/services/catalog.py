"""The full active catalog, plus a shared usual-products list per location."""
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Exists, OuterRef

from bakery.models import CakeRequest, CustomerProduct, LocationProductList, Product


def uses_custom_catalog(customer, configured=None):
    """Legacy office settings provide a starter list, never an ordering restriction."""
    if customer.catalog_mode != 'AUTO':
        return customer.catalog_mode == 'CUSTOM'
    return bool(configured) if configured is not None else CustomerProduct.objects.filter(customer=customer).exists()


def product_is_available(customer, product):
    return customer.active and product.active and not hasattr(product, 'cake_request')


def catalog_links(customer):
    if not customer.active:
        return []
    configured = list(CustomerProduct.objects.filter(customer=customer).select_related('product'))
    by_product = {link.product_id: link for link in configured}
    return [by_product.get(product.pk) or CustomerProduct(customer=customer, product=product)
            for product in Product.objects.filter(active=True, cake_request__isnull=True).order_by('product_name', 'pk')]


def default_product_ids(location):
    saved = LocationProductList.objects.filter(location=location).first()
    if saved:
        return set(saved.products.filter(active=True, cake_request__isnull=True).values_list('pk', flat=True))
    # Preserve the current office-configured selection until this location customizes it.
    configured = list(CustomerProduct.objects.filter(customer_id=location.customer_id).select_related('product').annotate(
        is_custom_cake=Exists(CakeRequest.objects.filter(product_id=OuterRef('product_id')))))
    if not uses_custom_catalog(location.customer, configured):
        return set()
    return {link.product_id for link in configured
        if link.active and link.product.active and not link.is_custom_cake}


def default_list_state(location):
    updated_at = LocationProductList.objects.filter(location=location).values_list('updated_at', flat=True).first()
    return {'product_ids': sorted(default_product_ids(location)),
        'updated_at': updated_at.isoformat() if updated_at else None}


@transaction.atomic
def replace_default_products(user, location_id, product_ids, *, expected_state):
    from bakery.services.access import default_list_locations_for
    location = default_list_locations_for(user).filter(pk=location_id, active=True, customer__active=True).select_for_update(
        of=('self',)).select_related('customer').first()
    if location is None:
        raise PermissionDenied
    if default_list_state(location) != expected_state:
        raise ValidationError('This default list changed while you were editing. Reload the page before saving again.')
    selected = set(product_ids)
    allowed = set(Product.objects.filter(pk__in=selected, active=True, cake_request__isnull=True).values_list('pk', flat=True))
    if selected != allowed:
        raise ValidationError('A selected product is no longer available. Reload the page and check your selection.')
    saved, _ = LocationProductList.objects.get_or_create(location=location, defaults={'updated_by': user})
    saved.products.set(selected)
    saved.updated_by = user
    saved.save(update_fields=['updated_by', 'updated_at'])
    return selected


@transaction.atomic
def update_default_product(user, location_id, product_id, action):
    from bakery.services.access import default_list_locations_for
    if action not in ('add', 'remove'):
        raise ValidationError('Choose add or remove for the default list.')
    # Serialize updates per location, including the first creation of a shared list.
    location = default_list_locations_for(user).filter(pk=location_id, active=True, customer__active=True).select_for_update(
        of=('self',)).select_related('customer').first()
    if location is None:
        raise PermissionDenied
    product = Product.objects.filter(pk=product_id, active=True, cake_request__isnull=True).first()
    if product is None:
        raise ValidationError('This product is no longer available. Refresh the catalog.')
    saved = LocationProductList.objects.filter(location=location).first()
    if saved is None:
        initial = default_product_ids(location)
        saved = LocationProductList.objects.create(location=location, updated_by=user)
        saved.products.set(initial)
    if action == 'add':
        saved.products.add(product)
    else:
        saved.products.remove(product)
    saved.updated_by = user
    saved.save(update_fields=['updated_by', 'updated_at'])
    return default_product_ids(location)
