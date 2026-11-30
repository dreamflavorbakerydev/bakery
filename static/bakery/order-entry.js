(() => {
    const form = document.getElementById('order-form');
    if (!form) return;
    const showPrices = form.dataset.showPrices !== 'false';
    const rows = [...form.querySelectorAll('.order-product')];
    rows.forEach(row => {
        const name = row.querySelector('.order-product-name');
        const details = row.querySelector('.order-product-details');
        if (!name || !details) return;
        name.addEventListener('click', () => {
            details.hidden = !details.hidden;
            name.setAttribute('aria-expanded', String(!details.hidden));
        });
    });
    const date = document.getElementById('id_delivery_date');
    const search = document.getElementById('product-search');
    const category = document.getElementById('product-category');
    const selectedOnly = document.getElementById('selected-only');
    const catalogScopes = [...form.querySelectorAll('[name="catalog_scope"]')];
    const defaultButtons = [...form.querySelectorAll('[data-default-product]')];
    const defaultStatus = document.getElementById('default-list-status');
    let savingDefaults = false;
    const review = document.getElementById('review-order');
    const status = document.getElementById('order-status');
    const totalOutput = document.getElementById('order-total');
    const retry = document.getElementById('retry-prices');
    let pricesReady = true;
    let loading = false;
    let revision = 0;
    let controller;

    function money(cents) {
        const dollars = (cents / 100n).toString().replace(/\B(?=(\d{3})+(?!\d))/g, ',');
        return `$${dollars}.${(cents % 100n).toString().padStart(2, '0')}`;
    }

    function filterProducts() {
        const query = search.value.trim().toLocaleLowerCase();
        let visible = 0;
        rows.forEach(row => {
            const selected = Number(row.querySelector('.quantity-input').value) > 0;
            row.hidden = !row.dataset.search.toLocaleLowerCase().includes(query)
                || (category.value && row.dataset.category !== category.value)
                || (!selectedOnly.checked && form.querySelector('[name="catalog_scope"]:checked')?.value === 'default'
                    && row.dataset.default !== 'true')
                || (selectedOnly.checked && !selected);
            if (!row.hidden) visible += 1;
        });
        const defaultView = form.querySelector('[name="catalog_scope"]:checked')?.value === 'default';
        const scopeCount = defaultView ? rows.filter(row => row.dataset.default === 'true').length : rows.length;
        document.getElementById('product-count').textContent = selectedOnly.checked
            ? `Showing ${visible} products in this order`
            : `Showing ${visible} of ${scopeCount} products ${defaultView ? 'in your default list' : 'in the full catalog'}`;
        document.getElementById('product-empty').hidden = visible !== 0;
    }

    function updateOrder() {
        let total = 0n;
        let selected = 0;
        let quantities = 0;
        let invalid = false;
        let missingPrice = false;
        rows.forEach(row => {
            const input = row.querySelector('.quantity-input');
            const quantity = input.value === '' ? 0 : Number(input.value);
            const valid = input.validity.valid && Number.isInteger(quantity) && quantity >= 0 && quantity <= 100000;
            const output = row.querySelector('[data-line-total]');
            if (!valid) {
                invalid = true;
                if (output) output.textContent = '—';
                return;
            }
            if (quantity > 0) {
                selected += 1;
                quantities += quantity;
            }
            if (!showPrices) {
                if (quantity > 0 && row.dataset.orderable !== 'true') missingPrice = true;
                return;
            }
            if (!pricesReady) {
                output.textContent = '—';
            } else if (row.dataset.unitCents === '' && quantity > 0) {
                missingPrice = true;
                output.textContent = 'Price needed';
            } else {
                const lineTotal = BigInt(row.dataset.unitCents || '0') * BigInt(quantity);
                total += lineTotal;
                output.textContent = money(lineTotal);
            }
        });
        const tooLarge = total > 99999999999999n;
        if (totalOutput) totalOutput.textContent = !pricesReady || missingPrice || invalid ? '—' : money(total);
        document.getElementById('selection-count').textContent = `${selected} product${selected === 1 ? '' : 's'} selected · ${quantities} selling units`;
        review.disabled = form.dataset.canOrder !== 'true' || !pricesReady || !selected || invalid || missingPrice || tooLarge;
        if (loading) status.textContent = showPrices ? 'Updating prices for your delivery date…' : 'Checking availability for your delivery date…';
        else if (!pricesReady) status.textContent = showPrices ? 'Prices could not be updated. Retry before reviewing your order.' : 'Availability could not be checked. Retry before reviewing your order.';
        else if (form.dataset.hasDates !== 'true') status.textContent = 'Delivery dates need to be configured before you can order.';
        else if (form.dataset.canOrder !== 'true') status.textContent = 'Your account needs bakery review before you can order.';
        else if (invalid) status.textContent = 'Enter whole quantities from 0 to 100,000.';
        else if (missingPrice) status.textContent = showPrices ? 'A selected product has no price for this date. Set its quantity to 0 or choose another date.' : 'A selected product is unavailable for this date. Set its quantity to 0 or choose another date.';
        else if (tooLarge) status.textContent = 'This order is too large. Reduce the quantities or contact the bakery.';
        else if (!selected) status.textContent = 'Enter quantities to start your order.';
        else status.textContent = showPrices ? 'Your total includes all selected products, including those outside the current list or search.' : 'Your order includes all selected products, including those outside the current list or search.';
        filterProducts();
    }

    async function refreshPrices() {
        if (!date?.value) return;
        const currentRevision = ++revision;
        controller?.abort();
        controller = new AbortController();
        pricesReady = false;
        loading = true;
        retry.hidden = true;
        form.setAttribute('aria-busy', 'true');
        rows.forEach(row => { const price = row.querySelector('[data-price]'); if (price) price.textContent = 'Updating…'; });
        updateOrder();
        try {
            const url = new URL(form.dataset.pricesUrl, window.location.origin);
            url.searchParams.set('location', form.elements.location.value);
            url.searchParams.set('date', date.value);
            const response = await fetch(url, {credentials: 'same-origin', signal: controller.signal,
                headers: {'Accept': 'application/json'}});
            if (!response.ok) throw new Error('Prices unavailable');
            const data = await response.json();
            if (currentRevision !== revision) return;
            rows.forEach(row => {
                if (!showPrices) {
                    row.dataset.orderable = String(data.availability?.[row.dataset.productId] === true);
                    return;
                }
                const cents = data.prices[row.dataset.productId];
                row.dataset.unitCents = cents == null ? '' : cents;
                row.querySelector('[data-price]').textContent = cents == null ? 'Price unavailable' : money(BigInt(cents));
            });
            const pricingDate = document.getElementById('pricing-date');
            if (pricingDate) pricingDate.textContent = new Date(data.date + 'T12:00:00').toLocaleDateString('en-US',
                {month: 'short', day: 'numeric', year: 'numeric'});
            pricesReady = true;
        } catch (error) {
            if (currentRevision !== revision) return;
            rows.forEach(row => { const price = row.querySelector('[data-price]'); if (price) price.textContent = 'Price unavailable'; });
            retry.hidden = false;
        } finally {
            if (currentRevision === revision) {
                loading = false;
                form.removeAttribute('aria-busy');
                updateOrder();
            }
        }
    }

    form.querySelectorAll('[data-step]').forEach(button => button.addEventListener('click', () => {
        const input = button.parentElement.querySelector('.quantity-input');
        input.value = Math.min(100000, Math.max(0, (parseInt(input.value, 10) || 0) + Number(button.dataset.step)));
        input.dispatchEvent(new Event('input', {bubbles: true}));
    }));
    form.querySelectorAll('.quantity-input').forEach(input => input.addEventListener('input', updateOrder));
    search.addEventListener('input', filterProducts);
    category.addEventListener('change', filterProducts);
    selectedOnly.addEventListener('change', filterProducts);
    catalogScopes.forEach(input => input.addEventListener('change', filterProducts));
    defaultButtons.forEach(button => button.addEventListener('click', async () => {
        if (savingDefaults) return;
        savingDefaults = true;
        defaultButtons.forEach(item => item.disabled = true);
        defaultStatus.textContent = 'Saving the default list…';
        const row = button.closest('.order-product');
        const body = new URLSearchParams({
            location: form.elements.location.value,
            product: row.dataset.productId,
            action: row.dataset.default === 'true' ? 'remove' : 'add',
        });
        try {
            const response = await fetch(form.dataset.defaultsUrl, {
                method: 'POST', credentials: 'same-origin', body,
                headers: {'X-CSRFToken': form.querySelector('[name="csrfmiddlewaretoken"]').value, 'Accept': 'application/json'},
                signal: AbortSignal.timeout(15000),
            });
            const data = await response.json();
            if (!response.ok) throw new Error(data.error || 'The default list could not be saved. Refresh and try again.');
            const ids = new Set(data.product_ids.map(String));
            rows.forEach(item => {
                const included = ids.has(item.dataset.productId);
                item.dataset.default = String(included);
                const toggle = item.querySelector('[data-default-product]');
                toggle.setAttribute('aria-pressed', String(included));
                toggle.textContent = included ? 'Remove from default' : 'Add to default';
                toggle.setAttribute('aria-label', `${toggle.textContent}: ${item.querySelector('.order-product-name').textContent}`);
            });
            document.getElementById('default-product-count').textContent = data.count;
            defaultStatus.textContent = 'Default list saved for everyone ordering for this location.';
            filterProducts();
        } catch (error) {
            defaultStatus.textContent = error.message || 'The default list could not be saved. Please try again.';
        } finally {
            savingDefaults = false;
            defaultButtons.forEach(item => item.disabled = false);
        }
    }));
    date?.addEventListener('change', refreshPrices);
    retry.addEventListener('click', refreshPrices);
    form.addEventListener('submit', event => {
        updateOrder();
        if (review.disabled) event.preventDefault();
    });
    updateOrder();
})();
