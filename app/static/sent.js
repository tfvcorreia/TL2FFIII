const compareDialog = document.getElementById('compareDialog');

function compareText({ in_firefly, sent_saved, outcome }) {
    if (in_firefly) {
        return sent_saved
            ? 'Bold values differ from what was sent: Firefly III, your rules or you changed them.'
            : 'What was sent was not saved for this older import.';
    }
    if (outcome === 'deleted_by_rule') return 'One of your Firefly III rules deleted it on arrival.';
    return 'Firefly III does not have this transaction now. A rule or a person may have deleted it.';
}

function compareRow({ name, sent, stored }, highlight) {
    const row = document.createElement('tr');
    for (const value of [name, sent, stored]) row.insertCell().textContent = value || '–';
    if (highlight && stored !== sent) row.lastChild.className = 'strong';
    return row;
}

document.addEventListener('click', event => {
    const button = event.target.closest('button');
    if (!button) return;
    if ('close' in button.dataset) return compareDialog.close();
    if (!button.dataset.compare) return;

    whileBusy(button, 'Checking…', async () => {
        try {
            const result = await request(`/api/imported-transactions/${button.dataset.compare}/compare`);
            document.getElementById('compareText').textContent = compareText(result);
            document.getElementById('compareBody').replaceChildren(...result.fields.map(
                field => compareRow(field, result.in_firefly && result.sent_saved))
            );
            compareDialog.showModal();
        } catch (failure) {
            showToast(failure.message);
        }
    });
});
