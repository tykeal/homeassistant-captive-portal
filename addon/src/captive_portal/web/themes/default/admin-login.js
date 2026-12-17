// SPDX-FileCopyrightText: 2025 Andrew Grimberg
// SPDX-License-Identifier: Apache-2.0

const rootPath = document.querySelector('meta[name="root-path"]').content;
const loginForm = document.getElementById('login-form');
const setupForm = document.getElementById('setup-form');
const cardTitle = document.getElementById('card-title');
const errorDiv = document.getElementById('login-error');

function showError(msg) {
    errorDiv.textContent = msg;
    errorDiv.classList.remove('hidden');
}

function hideError() {
    errorDiv.classList.add('hidden');
}

function credentialError(status, fallback) {
    if (status === 429) return 'Too many attempts. Wait a minute and try again.';
    if (status === 503) return 'Sign-in service temporarily unavailable. Try again.';
    if (status === 413) return 'The submitted credentials are too long.';
    return fallback;
}

async function checkAuthStatus() {
    try {
        const resp = await fetch(rootPath + '/api/admin/auth/status');
        const data = await resp.json();
        if (data.needs_setup) {
            cardTitle.textContent = 'Create Admin Account';
            loginForm.classList.add('hidden');
            setupForm.classList.remove('hidden');
            document.getElementById('setup-username').focus();
        }
    } catch (_) {
        // Fall through to login form on error
    }
}

// Login form handler
loginForm.addEventListener('submit', async function(e) {
    e.preventDefault();
    hideError();

    const username = document.getElementById('username').value;
    const field = document.getElementById('password');
    const password = field.value;

    try {
        const resp = await fetch(rootPath + '/api/admin/auth/login', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({username, password}),
        });

        if (resp.ok) {
            window.location.href = rootPath + '/admin/portal-settings/';
        } else {
            showError(credentialError(resp.status, 'Invalid username or password.'));
        }
    } catch (err) {
        showError('Unable to connect. Please try again.');
    } finally {
        field.value = '';
    }
});

setupForm.addEventListener('submit', async function(e) {
    e.preventDefault();
    hideError();

    const username = document.getElementById('setup-username').value;
    const email = document.getElementById('setup-email').value;
    const field = document.getElementById('setup-password');
    const confirmation = document.getElementById('setup-confirm');
    const password = field.value;

    if (password !== confirmation.value) {
        showError('Passwords do not match.');
        return;
    }

    try {
        // Bootstrap the admin account
        const bootstrapResp = await fetch(rootPath + '/api/admin/auth/bootstrap', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({username, password, email}),
        });

        if (!bootstrapResp.ok) {
            if (bootstrapResp.status === 409) {
                window.location.reload();
                return;
            }
            showError(credentialError(bootstrapResp.status,
                'Check the account fields and password requirements, then try again.'));
            return;
        }

        // Auto-login with the new credentials
        const loginResp = await fetch(rootPath + '/api/admin/auth/login', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({username, password}),
        });

        if (loginResp.ok) {
            window.location.href = rootPath + '/admin/portal-settings/';
        } else {
            // Bootstrap succeeded but login failed — redirect to login form
            window.location.reload();
        }
    } catch (err) {
        showError('Unable to connect. Please try again.');
    } finally {
        field.value = '';
        confirmation.value = '';
    }
});

checkAuthStatus();
