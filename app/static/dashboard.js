function addElement(parent, tag, className, text) {
    const element = document.createElement(tag);
    element.className = className;
    element.textContent = text;
    parent.append(element);
    return element;
}

function renderImport(record) {
    const details = record.transaction_details || {};
    const row = document.createElement('article');
    row.className = 'import';

    addElement(row, 'h3', 'strong', details.description || 'Details unavailable for this older import');
    addElement(row, 'span', 'num strong', details.amount == null
        ? 'Amount unknown'
        : `${details.amount} ${details.currency_code || ''}`.trim());
    addElement(row, 'p', 'wide secondary', [record.provider_name, details.type, details.date].filter(Boolean).join(' · '));
    addElement(row, 'p', 'wide', record.error_message || 'Firefly III’s answer was not recorded');

    const more = addElement(row, 'details', 'wide', '');
    addElement(more, 'summary', '', 'Show IDs');
    addElement(more, 'p', '', `Transaction: ${record.external_id}`);
    addElement(more, 'p', '', `TrueLayer account: ${record.account_id}`);
    addElement(more, 'p', '', `Recorded: ${record.created_at ? formatTime(record.created_at + 'Z') : 'Unknown'}`);

    const actions = addElement(row, 'div', 'wide actions', '');
    addElement(actions, 'button', 'btn small', 'Already in Firefly').addEventListener('click', () => resolveImport(record.id, true));
    addElement(actions, 'button', 'btn small', 'Allow retry').addEventListener('click', () => resolveImport(record.id, false));
    return row;
}

async function loadUnresolvedImports() {
    const section = document.getElementById('unresolvedImportsSection');
    const error = document.getElementById('unresolvedImportsError');
    try {
        const records = await request('/api/imported-transactions/unresolved');
        document.getElementById('unresolvedImportCount').textContent = records.length;
        document.getElementById('unresolvedImportsBody').replaceChildren(...records.map(renderImport));
        section.hidden = records.length === 0;
        error.hidden = true;
    } catch (failure) {
        section.hidden = false;
        error.textContent = `Could not load imports to review: ${failure.message}`;
        error.hidden = false;
    }
}

async function resolveImport(id, alreadyImported) {
    const confirmed = alreadyImported
        ? await confirmAction('Is it already in Firefly III?', 'It will be marked as imported and never sent again.', 'Mark as imported')
        : await confirmAction('Is it missing from Firefly III?', 'The next sync may send it again. If it is already there, you could get a duplicate.', 'Allow retry');
    if (!confirmed) return;

    try {
        await (alreadyImported
            ? request(`/api/imported-transactions/${id}/mark-imported`, { method: 'POST' })
            : request(`/api/imported-transactions/${id}`, { method: 'DELETE' }));
        reloadWithToast(alreadyImported ? 'Marked as imported' : 'The next sync will retry it');
    } catch (failure) {
        showToast(failure.message);
    }
}

const providerActions = {
    sync: (id, name, button) => whileBusy(button, 'Syncing…', async () => {
        const { result } = await request(`/api/sync/${id}`, { method: 'POST' });
        reloadWithToast(`${name}: ${result.transactions_synced} new transactions`);
    }),
    toggle: async id => {
        await request(`/api/providers/${id}/toggle`, { method: 'PUT' });
        location.reload();
    },
    reauth: (id, name) => {
        const form = document.getElementById('reauthForm');
        form.reset();
        form.querySelector('.error-text').hidden = true;
        form.dataset.providerId = id;
        document.getElementById('reauthProviderName').textContent = name;
        document.getElementById('reauthDialog').showModal();
    },
    delete: async (id, name) => {
        if (!await confirmAction(`Delete ${name}?`, 'Its saved tokens are removed and it stops syncing. Transactions in Firefly III stay.', 'Delete provider', true)) return;
        await request(`/api/providers/${id}`, { method: 'DELETE' });
        reloadWithToast(`${name} deleted`);
    },
};

document.addEventListener('click', async event => {
    const button = event.target.closest('button');
    if (!button) return;
    if ('close' in button.dataset) return button.closest('dialog').close();

    const { action } = button.dataset;
    if (!action) return;
    try {
        if (action === 'add-provider') {
            document.getElementById('addProviderDialog').showModal();
        } else if (action === 'sync-all') {
            await whileBusy(button, 'Syncing…', async () => {
                await request('/api/sync', { method: 'POST' });
                reloadWithToast('Sync finished');
            });
        } else {
            const { providerId, providerName } = button.closest('tr').dataset;
            await providerActions[action](providerId, providerName, button);
        }
    } catch (failure) {
        // A failed sync is recorded on the server, so reload to show it
        if (action.startsWith('sync')) reloadWithToast(failure.message);
        else showToast(failure.message);
    }
});

onSubmit(document.getElementById('addProviderForm'), 'Adding…', async data => {
    await request('/api/providers', { method: 'POST', body: data });
    reloadWithToast('Provider added');
});

const reauthForm = document.getElementById('reauthForm');
onSubmit(reauthForm, 'Checking…', async data => {
    await request(`/api/providers/${reauthForm.dataset.providerId}/reauth`, { method: 'PUT', body: data });
    reloadWithToast('Token renewed');
});

loadUnresolvedImports();
