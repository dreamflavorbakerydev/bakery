(() => {
  const form = document.querySelector('#accounting-export-form');
  if (!form) return;
  const boxes = Array.from(form.querySelectorAll('[data-order-selection]'));
  const all = form.querySelector('#accounting-select-all');
  const count = form.querySelector('#accounting-selection-count');
  const amount = form.querySelector('#accounting-selection-total');
  const update = () => {
    const selected = boxes.filter(box => box.checked).length;
    count.textContent = `(${selected})`;
    const cents = boxes.filter(box => box.checked).reduce((total, box) => total + Number(box.dataset.totalCents), 0);
    amount.textContent = new Intl.NumberFormat('en-US', {style: 'currency', currency: 'USD'}).format(cents / 100);
    all.checked = boxes.length > 0 && selected === boxes.length;
    all.indeterminate = selected > 0 && selected < boxes.length;
  };
  all.addEventListener('change', () => { boxes.forEach(box => { box.checked = all.checked; }); update(); });
  boxes.forEach(box => box.addEventListener('change', update));
  form.addEventListener('submit', event => {
    if (form.querySelector('[name=selection_scope]:checked').value === 'selected' && !boxes.some(box => box.checked)) {
      event.preventDefault();
      count.textContent = '(select an order or choose all matching orders)';
      all.focus();
    }
  });
  update();
})();
