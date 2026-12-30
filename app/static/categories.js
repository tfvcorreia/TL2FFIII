document.getElementById('payments').addEventListener('click', event => {
    const button = event.target.closest('[data-save]');
    if (!button) return;
    const row = button.closest('tr');
    const select = row.querySelector('select');
    if (!select.value) {
        showToast('Choose a category first');
        return select.focus();
    }
    whileBusy(button, 'Saving…', async () => {
        try {
            const { budget } = await sendJson('/api/categories', {
                transaction_id: Number(row.dataset.id),
                category: select.value,
            });
            showToast(budget ? `Saved as ${select.value}, budget ${budget}` : `Saved as ${select.value}`);
        } catch (failure) {
            return showToast(failure.message);
        }
        // Removing the row keeps the place in a long list, which a reload would lose
        const next = row.nextElementSibling || row.previousElementSibling;
        const table = row.closest('table');
        row.remove();
        if (next) return next.querySelector('select').focus();
        table.remove();
        const done = document.getElementById('allDone');
        done.hidden = false;
        done.focus();
    });
});

onSubmit(document.getElementById('pastForm'), 'Importing…', async data => {
    const { merchants } = await sendJson('/api/categories/past', { csv: await data.get('file').text() });
    reloadWithToast(`Learned from ${merchants} merchants`);
});
