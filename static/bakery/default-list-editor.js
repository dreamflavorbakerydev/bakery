(() => {
    const form = document.getElementById('default-list-editor');
    if (!form) return;
    const options = [...form.querySelectorAll('[data-default-option]')];
    const search = document.getElementById('default-list-search');
    const update = () => {
        const query = search.value.trim().toLocaleLowerCase();
        let selected = 0;
        let visible = 0;
        options.forEach(option => {
            option.hidden = !option.dataset.search.toLocaleLowerCase().includes(query);
            if (!option.hidden) visible++;
            if (option.querySelector('input').checked) selected++;
        });
        document.getElementById('default-list-selection').textContent = `${selected} product${selected === 1 ? '' : 's'} selected`;
        document.getElementById('default-list-empty').hidden = visible !== 0;
    };
    search.addEventListener('input', update);
    form.addEventListener('change', update);
    form.querySelectorAll('[data-default-select]').forEach(button => button.addEventListener('click', () => {
        options.filter(option => !option.hidden).forEach(option => {
            option.querySelector('input').checked = button.dataset.defaultSelect === 'true';
        });
        update();
    }));
    update();
})();
