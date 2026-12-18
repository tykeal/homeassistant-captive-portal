// SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
// SPDX-License-Identifier: Apache-2.0
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

class Element {
    constructor(tag = '') {
        this.tagName = tag;
        this.children = [];
        this.listeners = {};
        this.dataset = {};
        this.value = '';
        this.textContent = '';
    }

    addEventListener(name, callback) { this.listeners[name] = callback; }
    append(...children) { this.children.push(...children); }
    replaceChildren(...children) { this.children = children; }
    set innerHTML(_) { throw new Error('Account data must never be rendered as markup'); }
    set elements(fields) { this.fields = fields; }
    get elements() {
        if (this.fields) return this.fields;
        const fields = {};
        const scan = node => { if (node.name) fields[node.name] = node; node.children.forEach(scan); };
        this.children.forEach(scan);
        return fields;
    }
    reset() { for (const field of Object.values(this.elements)) field.value = ''; }
}

const root = '/api/hassio_ingress/disposable';
const api = root + '/api/admin/accounts';
const ids = Object.fromEntries(
    ['accounts-panel', 'accounts-create', 'accounts-create-fields', 'accounts-rows', 'accounts-error', 'accounts-status']
        .map(id => [id, new Element()])
);
const panel = ids['accounts-panel'];
panel.dataset = {api, login: root + '/admin/login', dashboard: root + '/admin/dashboard/', actor: 'self-id', csrf: 'test-token'};
const form = ids['accounts-create'];
form.elements = Object.fromEntries(['username', 'email', 'role', 'password'].map(key => [key, new Element()]));
form.elements.role.options = ['viewer', 'operator', 'auditor', 'admin'].map(value => ({value, textContent: value}));
const rows = ids['accounts-rows'];
const location = {href: ''};
let confirm = false;
let records = [
    {id: 'self-id', username: 'admin', email: 'admin@example.com', role: 'admin', active: true, last_login_utc: '2026-01-02T03:04:05Z'},
    {id: 'other-id', username: '<em>synthetic</em>', email: 'other@example.com', role: 'viewer', active: true, last_login_utc: null},
];
let nextStatus;
const requests = [];
const tick = () => new Promise(resolve => setImmediate(resolve));
const find = (element, predicate) => predicate(element) ? element :
    element.children.map(child => find(child, predicate)).find(Boolean);
const button = (row, label) => find(row, element => element.tagName === 'button' && element.textContent === label);
const event = {preventDefault() {}};

async function fetch(url, init = {}) {
    const method = init.method || 'GET';
    const body = init.body ? JSON.parse(init.body) : undefined;
    requests.push({url, method, body, headers: init.headers});
    const status = nextStatus || (method === 'POST' ? 201 : method === 'DELETE' ? 204 : 200);
    nextStatus = undefined;
    if (method === 'PATCH' && status === 200) {
        records = records.map(record => url.endsWith('/' + record.id) ? {...record, ...body} : record);
    }
    return {ok: status >= 200 && status < 300, status, json: async () => method === 'GET' ? records : {}};
}

function loadScript() {
    vm.runInNewContext(fs.readFileSync(process.argv[2], 'utf8'), {
        document: {getElementById: id => ids[id], createElement: tag => new Element(tag)},
        fetch, window: {confirm: () => confirm, location, addEventListener() {}},
    });
}

async function run() {
    loadScript();
    await tick();
    assert.equal(requests[0].url, api);
    assert.ok(find(rows, el => el.textContent === '<em>synthetic</em>'));
    assert.ok(find(rows, el => el.textContent === 'Never recorded'));
    assert.ok(find(rows, el => el.textContent.includes('2026-01-02') && el.textContent.includes('UTC')));
    const peer = rows.children[1];
    assert.equal(button(rows.children[0], 'Remove'), undefined);
    await button(peer, 'Remove').listeners.click();
    assert.equal(requests.length, 1);
    confirm = true;
    await button(peer, 'Remove').listeners.click();
    assert.equal(requests[1].method, 'DELETE');
    assert.equal(requests[1].url, api + '/other-id');
    assert.equal(requests[1].body, undefined);
    assert.equal(requests[1].headers['X-CSRF-Token'], 'test-token');
    await button(rows.children[1], 'Deactivate').listeners.click();
    assert.deepEqual(requests.find(request => request.method === 'PATCH').body, {active: false});
    assert.ok(button(rows.children[1], 'Reactivate'));
    form.elements.username.value = 'new-user';
    form.elements.email.value = 'new-user@example.com';
    form.elements.role.value = 'auditor';
    form.elements.password.value = 'synthetic browser credential';
    await form.listeners.submit(event);
    const create = requests.find(request => request.method === 'POST');
    assert.equal(create.url, api);
    assert.deepEqual(create.body, {username: 'new-user', email: 'new-user@example.com', role: 'auditor', password: 'synthetic browser credential'});
    assert.equal(form.elements.password.value, '');
    const ownRow = rows.children[0];
    const edit = find(ownRow, el => el.tagName === 'form');
    edit.elements.role.value = 'viewer';
    await edit.listeners.submit(event);
    assert.equal(rows.children.length, 0);
    assert.ok(panel.hidden);
    assert.equal(location.href, panel.dataset.dashboard);

    for (const [status, target] of [[401, panel.dataset.login], [403, panel.dataset.dashboard]]) {
        panel.hidden = false;
        loadScript();
        await tick();
        assert.ok(rows.children.length > 0);
        nextStatus = status;
        await button(rows.children[1], 'Reactivate').listeners.click();
        assert.equal(rows.children.length, 0);
        assert.ok(panel.hidden);
        assert.equal(location.href, target);
    }
}

run().catch(error => { console.error(error); process.exitCode = 1; });
