(() => {
    const contactData = document.getElementById('cake-location-contacts');
    if (contactData) {
        const contacts = JSON.parse(contactData.textContent);
        const location = document.querySelector('.cake-form [name="location"]');
        if (location) {
            let previous = contacts[location.value] || Object.fromEntries(['phone', 'email'].map(name => [
                name, document.querySelector(`.cake-form [name="${name}"]`)?.value || '',
            ]));
            location.addEventListener('change', () => {
                const next = contacts[location.value] || {};
                for (const name of ['phone', 'email']) {
                    const input = document.querySelector(`.cake-form [name="${name}"]`);
                    if (input && (!input.value || input.value === (previous[name] || ''))) {
                        input.value = next[name] || '';
                    }
                }
                previous = next;
            });
        }
    }
    document.querySelectorAll('.cake-field-grid').forEach(grid => {
        const fulfillment = grid.querySelector('[name="fulfillment"]');
        const address = grid.querySelector('[name="delivery_address"]');
        const deliveryFee = grid.querySelector('[name="delivery_fee"]');
        if (fulfillment && address) {
            const updateAddress = () => {
                const delivery = fulfillment.value === 'delivery';
                address.closest('.form-field').hidden = !delivery;
                address.required = delivery;
                // Retain text when switching back, but submit an address only for delivery.
                address.disabled = !delivery;
                if (deliveryFee) {
                    deliveryFee.closest('.form-field').hidden = !delivery;
                    deliveryFee.disabled = !delivery;
                    deliveryFee.required = delivery;
                    if (!delivery) deliveryFee.value = '0.00';
                }
            };
            fulfillment.addEventListener('change', updateAddress);
            updateAddress();
        }
        grid.querySelectorAll('select').forEach(select => {
            const other = grid.querySelector(`[name="${select.name}_other"]`);
            if (!other) return;
            const field = other.closest('.form-field');
            const update = () => {
                // Keep existing text and validation errors visible when reviewing a saved design.
                field.hidden = !['Other', 'Custom'].includes(select.value) && !other.value && !field.querySelector('.errorlist');
            };
            select.addEventListener('change', update);
            update();
        });
    });
})();
