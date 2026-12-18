// SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
// SPDX-License-Identifier: Apache-2.0
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const vm = require("node:vm");
const test = require("node:test");

const source = readFileSync(process.argv[2], "utf8");
const root = "/api/hassio_ingress/disposable";

function harness(status, responseDetail) {
    const calls = [];
    const locations = [];
    const button = { disabled: true };
    const current = { value: "  synthetic current " };
    const next = { value: "  synthetic new password " };
    const confirmation = { value: next.value };
    const error = {
        textContent: "",
        classList: { add() {}, remove() {} },
    };
    const form = {
        action: `${root}/api/admin/auth/password`,
        dataset: { login: `${root}/admin/login`, csrf: "synthetic-csrf" },
        querySelector: () => button,
        addEventListener(_name, listener) { this.submit = listener; },
        reset() { current.value = next.value = confirmation.value = ""; },
    };
    const elements = {
        "change-password-form": form,
        "password-error": error,
        "current-password": current,
        "new-password": next,
        "confirm-password": confirmation,
    };
    vm.runInNewContext(source, {
        document: { getElementById: (id) => elements[id] },
        window: { location: { assign: (location) => locations.push(location) } },
        fetch: async (url, options) => {
            calls.push([url, options]);
            return { status, json: async () => ({detail: responseDetail}) };
        },
    });
    return { calls, locations, current, next, confirmation, error,
        submit: () => form.submit({ preventDefault() {} }) };
}

test("local confirmation is not sent and both credentials are cleared before redirect", async () => {
    const page = harness(204);
    page.confirmation.value = "mistyped";
    await page.submit();
    assert.equal(page.calls.length, 0);
    assert.equal(page.error.textContent, "The new passwords do not match.");
    page.confirmation.value = page.next.value;
    await page.submit();
    const [[url, options]] = page.calls;
    assert.equal(url, `${root}/api/admin/auth/password`);
    assert.equal(options.headers["X-CSRF-Token"], "synthetic-csrf");
    assert.deepEqual(JSON.parse(options.body), {
        current_password: "  synthetic current ",
        new_password: "  synthetic new password ",
    });
    assert.deepEqual([page.current.value, page.next.value, page.confirmation.value], ["", "", ""]);
    assert.deepEqual(page.locations, [`${root}/admin/login`]);
});

test("errors use fixed text, clear fields, and keep the user on the current form", async () => {
    const accepted = harness(422, "Current password is incorrect.");
    await accepted.submit();
    assert.equal(accepted.error.textContent, "Current password is incorrect.");
    assert.deepEqual([accepted.current.value, accepted.next.value, accepted.confirmation.value], ["", "", ""]);
    assert.deepEqual(accepted.locations, []);
    const unsolicited = harness(422, "raw provider detail");
    await unsolicited.submit();
    assert.equal(unsolicited.error.textContent, "Check the submitted fields and try again.");
});
