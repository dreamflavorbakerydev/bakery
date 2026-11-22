from bakery.services.access import is_office, is_production, is_accounting
from bakery.services.notifications import has_new_orders, has_new_cake_requests

def navigation(request):
    return {'office_user': is_office(request.user), 'production_user': is_production(request.user),
        'accounting_user': is_accounting(request.user),
        'accounting_only': is_accounting(request.user) and not is_office(request.user) and not is_production(request.user),
        'has_new_orders': has_new_orders(request.user), 'has_new_cake_requests': has_new_cake_requests(request.user)}
