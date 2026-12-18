// SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
// SPDX-License-Identifier: Apache-2.0
(() => {
    'use strict';
    const panel = document.getElementById('accounts-panel');
    const create = document.getElementById('accounts-create');
    const createFields = document.getElementById('accounts-create-fields');
    const rows = document.getElementById('accounts-rows');
    const error = document.getElementById('accounts-error');
    const status = document.getElementById('accounts-status');
    const {api, actor, csrf, login, dashboard} = panel.dataset;
    let active = true;
    let busy = false;

    function showError(message) {
        error.textContent = message;
        error.hidden = !message;
    }

    function clearAccountData() {
        active = false;
        rows.replaceChildren();
        create.reset();
        status.textContent = '';
        showError('');
        panel.hidden = true;
    }

    function leave(url) {
        clearAccountData();
        window.location.href = url;
    }

    function authorized(response) {
        if (!active) return false;
        if (response.status === 401) leave(login);
        else if (response.status === 403) leave(dashboard);
        else return true;
        return false;
    }

    function node(tag, text = '') {
        const element = document.createElement(tag);
        element.textContent = text;
        return element;
    }

    function action(text, handler) {
        const button = node('button', text);
        button.type = 'button';
        button.className = 'btn';
        button.addEventListener('click', handler);
        return button;
    }

    function field(label, input) {
        const wrapper = node('label', `${label} `);
        wrapper.append(input);
        return wrapper;
    }

    function editForm(account, url) {
        const form = node('form');
        const email = node('input');
        email.name = 'email';
        email.type = 'email';
        email.required = true;
        email.value = account.email;
        const role = node('select');
        role.name = 'role';
        for (const option of create.elements.role.options) {
            if (!option.value) continue;
            const copy = node('option', option.textContent);
            copy.value = option.value;
            role.append(copy);
        }
        role.value = account.role;
        const save = node('button', 'Save changes');
        save.className = 'btn';
        save.type = 'submit';
        form.append(field('Email', email), field('Role', role), save);
        form.addEventListener('submit', event => {
            event.preventDefault();
            const changes = {};
            if (email.value !== account.email) changes.email = email.value;
            if (role.value !== account.role) changes.role = role.value;
            if (Object.keys(changes).length === 0) return;
            return mutate(url, 'PATCH', changes, account.id === actor && changes.role && changes.role !== 'admin');
        });
        return form;
    }

    function accountRow(account) {
        const url = `${api}/${encodeURIComponent(account.id)}`;
        const tools = node('td');
        tools.append(
            editForm(account, url),
            action(account.active ? 'Deactivate' : 'Reactivate',
                () => mutate(url, 'PATCH', {active: !account.active})),
        );
        if (account.id !== actor) {
            tools.append(action('Remove', () => {
                if (!active || busy || !window.confirm(`Permanently remove ${account.username}?`)) return;
                return mutate(url, 'DELETE');
            }));
        }
        const lastLogin = account.last_login_utc
            ? `${account.last_login_utc.replace('T', ' ').replace(/Z$/, '')} UTC`
            : 'Never recorded';
        const row = node('tr');
        row.append(node('th', account.username), node('td', account.email), node('td', account.role),
            node('td', account.active ? 'Active' : 'Inactive'), node('td', lastLogin), tools);
        return row;
    }

    async function loadAccounts() {
        try {
            const response = await fetch(api, {cache: 'no-store'});
            if (!authorized(response)) return;
            if (!response.ok) throw new Error();
            const accounts = await response.json();
            if (!active) return;
            rows.replaceChildren(...accounts.map(accountRow));
            status.textContent = accounts.length ? '' : 'No accounts to display.';
            createFields.disabled = false;
        } catch {
            if (!active) return;
            rows.replaceChildren();
            status.textContent = '';
            createFields.disabled = true;
            showError('Could not load accounts. Reload the page to try again.');
        }
    }

    const failures = {
        404: 'Account no longer exists. Reload the page.',
        409: 'The change conflicts with existing accounts or would leave no active administrator.',
        413: 'The submitted account fields are too large.',
        422: 'Check the account fields and password requirements.',
        429: 'Too many attempts. Wait a minute and try again.',
        503: 'Account service temporarily unavailable. Try again.',
    };

    async function mutate(url, method, data, selfDemotion = false) {
        if (!active || busy) return;
        busy = true;
        showError('');
        try {
            const headers = {'X-CSRF-Token': csrf};
            const options = {method, headers, cache: 'no-store'};
            if (data !== undefined) {
                headers['Content-Type'] = 'application/json';
                options.body = JSON.stringify(data);
            }
            const response = await fetch(url, options);
            if (!authorized(response)) return;
            if (!response.ok) {
                showError(failures[response.status] || 'Account change failed. Try again.');
                return;
            }
            if (selfDemotion) {
                leave(dashboard);
                return;
            }
            if (method === 'POST') create.reset();
            await loadAccounts();
        } catch {
            if (active) showError('Could not confirm the change. Reload the page before trying again.');
        } finally {
            busy = false;
        }
    }

    create.addEventListener('submit', event => {
        event.preventDefault();
        if (!active || busy) return;
        const {username, email, role, password} = create.elements;
        if (!role.value) return;
        const data = {username: username.value, email: email.value, role: role.value, password: password.value};
        password.value = '';
        return mutate(api, 'POST', data);
    });

    window.addEventListener('pagehide', clearAccountData);
    window.addEventListener('pageshow', event => {
        if (event.persisted) window.location.reload();
    });
    loadAccounts();
})();
