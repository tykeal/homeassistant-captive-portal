// SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
// SPDX-License-Identifier: Apache-2.0

(() => {
    const form = document.getElementById("change-password-form");
    const error = document.getElementById("password-error");
    const current = document.getElementById("current-password");
    const next = document.getElementById("new-password");
    const confirmation = document.getElementById("confirm-password");
    const submit = form.querySelector('button[type="submit"]');

    const allowedValidationDetails = new Set([
        "Current password is incorrect.",
        "Choose a password different from your current password.",
        "Choose a password that meets the new-password requirements.",
    ]);
    const statusMessages = {
        403: "Reload this page and try again.",
        409: "Account state changed. Reload this page and try again.",
        413: "Credential request is too large.",
        422: "Check the submitted fields and try again.",
        429: "Too many credential attempts. Wait a minute before trying again.",
        503: "Password change is temporarily unavailable. Try again.",
    };

    function showError(message) {
        error.textContent = message;
        error.classList.remove("hidden");
    }

    async function failureMessage(response) {
        if (response.status === 422) {
            const body = await response.json().catch(() => null);
            if (allowedValidationDetails.has(body?.detail)) {
                return body.detail;
            }
        }
        return statusMessages[response.status] || "Password change did not complete. Try again.";
    }

    form.addEventListener("submit", async (event) => {
        event.preventDefault();
        if (submit.disabled) return;
        error.classList.add("hidden");
        if (next.value !== confirmation.value) {
            showError("The new passwords do not match.");
            return;
        }
        submit.disabled = true;
        let signIn = false;
        try {
            const response = await fetch(form.action, {
                method: "POST",
                credentials: "same-origin",
                headers: {
                    "Content-Type": "application/json",
                    "X-CSRF-Token": form.dataset.csrf,
                },
                body: JSON.stringify({current_password: current.value, new_password: next.value}),
            });
            signIn = response.status === 204 || response.status === 401;
            if (!signIn) showError(await failureMessage(response));
        } catch {
            showError("Could not reach the server. Try again.");
        } finally {
            form.reset();
            submit.disabled = signIn;
        }
        if (signIn) window.location.assign(form.dataset.login);
    });

    submit.disabled = false;
})();
