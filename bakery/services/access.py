from django.core.exceptions import PermissionDenied
from django.db.models import F
from bakery.models import Customer, CustomerAccess, CustomerLocation, LoginPreferences, Order, OrderStatus
from bakery.services.catalog import catalog_links


def is_office(user):
    return user.is_authenticated and user.is_active and user.has_perm('bakery.office_access')


def is_production(user):
    return user.is_authenticated and user.is_active and user.has_perm('bakery.production_access')


def production_read_only(user):
    # Office roles also have production access.
    return is_production(user) and not is_office(user)


def is_accounting(user):
    return is_office(user) or (user.is_authenticated and user.is_active and user.has_perm('bakery.accounting_access'))


def can_view_prices(user):
    if not user.is_authenticated or not user.is_active or production_read_only(user):
        return False
    if is_accounting(user):
        return True
    return not LoginPreferences.objects.filter(user=user, hide_prices=True).exists()


def assignments(user):
    if not user.is_authenticated or not user.is_active:
        return CustomerAccess.objects.none()
    return CustomerAccess.objects.filter(user=user, active=True, customer__active=True,
        location__active=True, location__customer_id=F('customer_id'))


def customers_for(user):
    if is_office(user):
        return Customer.objects.all()
    return Customer.objects.filter(pk__in=assignments(user).values('customer_id'))


def locations_for(user):
    if is_office(user):
        return CustomerLocation.objects.all()
    return assigned_locations(user)


def assigned_locations(user):
    return CustomerLocation.objects.filter(pk__in=assignments(user).values('location_id'))


def ordering_locations_for(user):
    """Standard orders require an active assignment, including for office users."""
    if production_read_only(user):
        return CustomerLocation.objects.none()
    return assigned_locations(user)


def default_list_locations_for(user):
    if production_read_only(user):
        return CustomerLocation.objects.none()
    return locations_for(user)


def products_for(user, customer):
    if not customers_for(user).filter(pk=customer.pk).exists():
        raise PermissionDenied('This account is not assigned to your login.')
    return catalog_links(customer)


def orders_for(user):
    if is_office(user):
        return Order.objects.all()
    if is_production(user):
        return Order.objects.exclude(status__in=[OrderStatus.DRAFT, OrderStatus.CANCELLED])
    return Order.objects.filter(customer_location__in=locations_for(user), customer_id__in=customers_for(user).values('pk'))
