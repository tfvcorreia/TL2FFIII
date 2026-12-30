const timezone = document.body.dataset.timezone;

function formatTime(iso) {
    const date = new Date(iso);
    const minutes = Math.round((date - Date.now()) / 60000);
    if (Math.abs(minutes) < 60) {
        return new Intl.RelativeTimeFormat('en-GB', { numeric: 'auto' }).format(minutes, 'minute');
    }
    const options = { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit', timeZone: timezone };
    if (date.getFullYear() !== new Date().getFullYear()) options.year = 'numeric';
    return date.toLocaleString('en-GB', options);
}

for (const element of document.querySelectorAll('time')) {
    element.title = element.textContent;
    element.textContent = formatTime(element.dateTime);
}

let toastTimer;
function showToast(message) {
    const toast = document.getElementById('toast');
    toast.textContent = message;
    toast.classList.add('show');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => toast.classList.remove('show'), 6000);
}

function reloadWithToast(message) {
    sessionStorage.setItem('toast', message);
    location.reload();
}

const savedToast = sessionStorage.getItem('toast');
if (savedToast) {
    sessionStorage.removeItem('toast');
    showToast(savedToast);
}

async function request(url, options) {
    const response = await fetch(url, options);
    if (response.status === 401) location.assign('/login');
    const result = await response.json().catch(() => ({}));
    if (!response.ok) {
        const detail = typeof result.detail === 'string' ? result.detail : `Request failed (HTTP ${response.status})`;
        throw new Error(detail);
    }
    return result;
}

function sendJson(url, data) {
    return request(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(data),
    });
}

function confirmAction(title, text, button, danger = false) {
    const dialog = document.getElementById('confirmDialog');
    const confirmButton = document.getElementById('confirmButton');
    document.getElementById('confirmTitle').textContent = title;
    document.getElementById('confirmText').textContent = text;
    confirmButton.textContent = button;
    confirmButton.className = danger ? 'btn danger' : 'btn primary';
    dialog.returnValue = '';
    dialog.showModal();
    return new Promise(resolve => {
        dialog.addEventListener('close', () => resolve(dialog.returnValue === 'confirm'), { once: true });
    });
}

// Disables the button while the work runs, so it cannot be sent twice
async function whileBusy(button, label, work) {
    const original = button.textContent;
    button.disabled = true;
    button.textContent = label;
    try {
        await work();
    } finally {
        button.disabled = false;
        button.textContent = original;
    }
}

function onSubmit(form, label, send) {
    const error = form.querySelector('.error-text');
    form.addEventListener('submit', event => {
        event.preventDefault();
        error.hidden = true;
        whileBusy(form.querySelector('[type=submit]'), label, async () => {
            try {
                await send(new FormData(form));
            } catch (failure) {
                error.textContent = failure.message;
                error.hidden = false;
            }
        });
    });
}
