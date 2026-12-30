document.addEventListener('click', async event => {
    const button = event.target.closest('button');
    if (!button) return;

    const send = (label, work, message) => whileBusy(button, label, async () => {
        try {
            await work();
            reloadWithToast(message);
        } catch (failure) {
            showToast(failure.message);
        }
    });

    if ('restore' in button.dataset) {
        return send('Restoring…', () => request('/api/transfers/dismissed', { method: 'DELETE' }), 'Hidden suggestions are back');
    }
    if (!('join' in button.dataset || 'dismiss' in button.dataset)) return;

    const { withdrawal, deposit, from, to, amount } = button.closest('tr').dataset;
    const pair = { withdrawal_id: withdrawal, deposit_id: deposit };
    if ('dismiss' in button.dataset) {
        return send('Hiding…', () => sendJson('/api/transfers/dismiss', pair), 'Hidden from suggestions');
    }
    const confirmed = await confirmAction(
        'Join into one transfer?',
        `${amount} from ${from} to ${to}. The money out (${withdrawal}) becomes the transfer. ` +
            `The money in (${deposit}) is deleted from Firefly III, which cannot be undone.`,
        'Join and delete',
    );
    if (confirmed) send('Joining…', () => sendJson('/api/transfers', pair), 'Joined into one transfer');
});
