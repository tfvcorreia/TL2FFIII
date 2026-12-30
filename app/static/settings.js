const fireflyForm = document.getElementById('fireflyForm');
const truelayerForm = document.getElementById('truelayerForm');
const appSettingsForm = document.getElementById('appSettingsForm');
const alertsForm = document.getElementById('alertsForm');

async function checkFirefly() {
    const status = document.getElementById('fireflyStatus');
    try {
        const { connected } = await request('/api/firefly/test');
        status.className = connected ? 'status good' : 'status bad';
        status.textContent = connected ? 'Connected' : 'Not connected';
    } catch {
        status.className = 'status bad';
        status.textContent = 'Could not check';
    }
}

async function loadSettings() {
    try {
        const saved = await request('/api/settings');
        fireflyForm.elements.firefly_url.value = saved.firefly_url || '';
        if (saved.firefly_token) {
            document.getElementById('tokenHelp').textContent = 'A token is saved. Leave this empty to keep it, or paste a new one. Changing the address needs the token again.';
        }
        truelayerForm.elements.truelayer_client_id.value = saved.truelayer_client_id || '';
        appSettingsForm.elements.sync_interval.value = saved.sync_interval;
        appSettingsForm.elements.timezone.value = saved.timezone;
        alertsForm.elements.alert_address.value = saved.alert_address || '';
    } catch (failure) {
        showToast(`Could not load settings: ${failure.message}`);
    }
}

onSubmit(fireflyForm, 'Saving…', async data => {
    await sendJson('/api/settings/firefly', Object.fromEntries(data));
    reloadWithToast('Firefly III settings saved');
});

onSubmit(truelayerForm, 'Saving…', async data => {
    await sendJson('/api/settings/truelayer', Object.fromEntries(data));
    showToast('TrueLayer settings saved');
});

onSubmit(appSettingsForm, 'Saving…', async data => {
    await sendJson('/api/settings/app', Object.fromEntries(data));
    showToast('Schedule saved');
});

onSubmit(alertsForm, 'Saving…', async data => {
    await sendJson('/api/settings/alerts', Object.fromEntries(data));
    showToast(data.get('alert_address').trim() ? 'Alerts saved' : 'Alerts turned off');
});

document.getElementById('testAlert').addEventListener('click', event => {
    if (!alertsForm.reportValidity()) return;
    const data = Object.fromEntries(new FormData(alertsForm));
    if (!data.alert_address.trim()) return showToast('Enter an address first');
    whileBusy(event.target, 'Sending…', async () => {
        try {
            await sendJson('/api/settings/test-alert', data);
            showToast('Test alert sent');
        } catch (failure) {
            showToast(failure.message);
        }
    });
});

document.getElementById('testFirefly').addEventListener('click', event => {
    if (!fireflyForm.reportValidity()) return;
    whileBusy(event.target, 'Testing…', async () => {
        try {
            const result = await sendJson('/api/settings/test-firefly', Object.fromEntries(new FormData(fireflyForm)));
            showToast(result.success ? 'Connection works' : `Connection failed: ${result.error}`);
        } catch (failure) {
            showToast(failure.message);
        }
    });
});

loadSettings();
checkFirefly();
