/**
 * Keep unsaved choices of the AK preference poll in the browser (localStorage)
 *
 * Every change of a preference is stored as a draft (per event, participant and category, see
 * AKPreference.views.draft_storage_key), so the choices are not lost when the participant leaves the page without
 * saving, the session expires, or saving fails. When the page is opened again, the draft is restored.
 * After the preferences of a category were saved successfully, the overview page discards its draft.
 *
 * Drafts are keyed by AK id (not by form index), since the order and number of rows can change in the meantime.
 * Each choice is stored together with the saved preference it was based on: if the saved preference changed in the
 * meantime (e.g., because the participant saved on another device), the choice is outdated and not restored.
 */
const pollAutosave = (function () {
    // Drafts older than this are ignored and removed
    const MAX_DRAFT_AGE_MS = 30 * 24 * 60 * 60 * 1000;

    function storage() {
        // Accessing localStorage throws in some browsers if storage is blocked
        try {
            const s = window.localStorage;
            const probe = "akplanning_poll_probe";
            s.setItem(probe, probe);
            s.removeItem(probe);
            return s;
        } catch (e) {
            return null;
        }
    }

    function loadDraft(s, key) {
        let draft;
        try {
            draft = JSON.parse(s.getItem(key));
        } catch (e) {
            draft = null;
        }
        if (!draft || typeof draft.choices !== "object" || draft.choices === null
            || typeof draft.bases !== "object" || draft.bases === null) {
            return null;
        }
        if (typeof draft.updated !== "number" || Date.now() - draft.updated > MAX_DRAFT_AGE_MS) {
            s.removeItem(key);
            return null;
        }
        return draft;
    }

    function saveDraft(s, key, choices, bases) {
        try {
            s.setItem(key, JSON.stringify({updated: Date.now(), choices: choices, bases: bases}));
        } catch (e) {
            // Storage full or blocked: nothing we can do, the form still works without drafts
        }
    }

    /**
     * Find all rows of the formset: AK id, saved preference and preference radio buttons of each row
     *
     * The saved preference is rendered by the server separately, since the checked radio button shows the submitted
     * (unsaved) value if the form is displayed again after validation errors
     */
    function findRows(form) {
        const rows = [];
        form.querySelectorAll("[data-poll-ak]").forEach(function (rowElement) {
            const radios = rowElement.querySelectorAll("input[type=radio]");
            if (!rowElement.dataset.pollAk || radios.length === 0) {
                return;
            }
            const saved = rowElement.dataset.savedPreference;
            rows.push({
                akId: rowElement.dataset.pollAk,
                savedValue: saved === undefined || saved === "" ? null : saved,
                radios: Array.from(radios),
            });
        });
        return rows;
    }

    function checkedValue(row) {
        const checked = row.radios.find(function (r) {
            return r.checked;
        });
        return checked ? checked.value : null;
    }

    function showRestoredNotice(form, onDiscard) {
        const notice = document.createElement("div");
        notice.className = "alert alert-info d-flex justify-content-between align-items-center flex-wrap gap-2";
        notice.setAttribute("role", "status");

        const text = document.createElement("span");
        text.textContent = form.dataset.restoredMessage;
        notice.appendChild(text);

        const discard = document.createElement("button");
        discard.type = "button";
        discard.className = "btn btn-sm btn-outline-secondary";
        discard.textContent = form.dataset.discardLabel;
        discard.addEventListener("click", function () {
            onDiscard();
            notice.remove();
        });
        notice.appendChild(discard);

        form.insertBefore(notice, form.firstChild);
    }

    /**
     * Restore the draft into the form and store every further change
     *
     * Leaving the page with unsaved choices asks for confirmation, except when switching the language
     * (the choices are kept in the draft and restored after reloading). Cancelling discards the unsaved choices
     * after confirmation.
     *
     * @param {HTMLFormElement} form preference form with data-draft-key, data-restored-message, data-discard-label
     *     and data-cancel-confirm, containing a cancel link with data-poll-cancel
     */
    function initPreferenceForm(form) {
        if (!form) {
            return;
        }
        const s = storage();
        const key = form.dataset.draftKey;
        const rows = findRows(form);
        // Values as rendered by the server: saved preferences, or submitted values if the form has errors.
        // Used to undo restoring a draft
        const renderedValues = new Map(rows.map(function (row) {
            return [row.akId, checkedValue(row)];
        }));
        let dirty = false;
        // Values set by restoring the draft (by AK id)
        const restoredValues = new Map();

        // Store the current choices that differ from what is saved on the server as draft.
        // Returns whether there are such choices
        const storeDraft = function () {
            const choices = {};
            const bases = {};
            rows.forEach(function (row) {
                const value = checkedValue(row);
                if (value !== null && value !== row.savedValue) {
                    choices[row.akId] = value;
                    bases[row.akId] = row.savedValue;
                }
            });
            const hasChoices = Object.keys(choices).length > 0;
            if (s && key) {
                if (hasChoices) {
                    saveDraft(s, key, choices, bases);
                } else {
                    s.removeItem(key);
                }
            }
            return hasChoices;
        };

        if (s && key) {
            const draft = loadDraft(s, key);
            if (draft) {
                let restored = false;
                rows.forEach(function (row) {
                    const value = draft.choices[row.akId];
                    if (value === undefined || value === checkedValue(row)) {
                        return;
                    }
                    // The saved preference changed since the choice was made (e.g., saved on another device):
                    // the choice is outdated and must not override the newer saved preference
                    if (!Object.prototype.hasOwnProperty.call(draft.bases, row.akId)
                        || draft.bases[row.akId] !== row.savedValue) {
                        return;
                    }
                    // Values that cannot be selected (anymore) are skipped
                    const radio = row.radios.find(function (r) {
                        return r.value === String(value) && !r.disabled;
                    });
                    if (radio) {
                        radio.checked = true;
                        restoredValues.set(row.akId, radio.value);
                        restored = true;
                    }
                });
                if (restored) {
                    dirty = true;
                    showRestoredNotice(form, function () {
                        // Only undo restored choices that were not changed by hand afterwards,
                        // other changes are kept (also in the draft)
                        rows.forEach(function (row) {
                            if (!restoredValues.has(row.akId) || checkedValue(row) !== restoredValues.get(row.akId)) {
                                return;
                            }
                            const original = renderedValues.get(row.akId);
                            row.radios.forEach(function (r) {
                                r.checked = r.value === original;
                            });
                        });
                        restoredValues.clear();
                        dirty = storeDraft();
                    });
                }
            }
        }

        form.addEventListener("change", function (event) {
            const target = event.target;
            if (target.type !== "radio") {
                return;
            }
            dirty = true;
            storeDraft();
        });

        // The draft is kept on submit: it is only discarded once saving succeeded (see discardDrafts)
        form.addEventListener("submit", function () {
            dirty = false;
        });

        // Cancelling discards the unsaved choices (after confirmation), they are not restored on the next visit
        const cancel = form.querySelector("[data-poll-cancel]");
        if (cancel) {
            cancel.addEventListener("click", function (event) {
                if (dirty && !window.confirm(form.dataset.cancelConfirm)) {
                    event.preventDefault();
                    return;
                }
                if (s && key) {
                    s.removeItem(key);
                }
                dirty = false;
            });
        }

        // Switching the language reloads the page: the choices are kept in the draft and restored afterwards,
        // so there is no need to ask for confirmation
        const languageSwitcher = document.getElementById("language-switcher");
        if (languageSwitcher) {
            languageSwitcher.addEventListener("submit", function () {
                dirty = false;
            });
        }

        window.addEventListener("beforeunload", function (event) {
            if (dirty) {
                event.preventDefault();
                // Required by some browsers to show the confirmation dialog
                event.returnValue = "";
            }
        });
    }

    /**
     * Discard the drafts with the given keys
     *
     * @param {string[]} keys storage keys
     */
    function discardDrafts(keys) {
        const s = storage();
        if (!s || !Array.isArray(keys)) {
            return;
        }
        keys.forEach(function (key) {
            s.removeItem(key);
        });
    }

    /**
     * Discard all drafts whose key starts with the given prefix (e.g., all drafts of an event)
     *
     * @param {string} prefix storage key prefix
     */
    function discardDraftsWithPrefix(prefix) {
        const s = storage();
        if (!s || !prefix) {
            return;
        }
        const keys = [];
        for (let i = 0; i < s.length; i++) {
            const key = s.key(i);
            if (key && key.startsWith(prefix)) {
                keys.push(key);
            }
        }
        discardDrafts(keys);
    }

    /**
     * Copy the value of a text input to the clipboard when clicking a button
     *
     * @param {string} inputId id of the input containing the text
     * @param {string} buttonId id of the button, its data-copied-label is shown after copying
     */
    function initCopyButton(inputId, buttonId) {
        const input = document.getElementById(inputId);
        const button = document.getElementById(buttonId);
        if (!input || !button) {
            return;
        }
        // Captured once: while "copied" is shown, the button content is not the original one
        const original = button.innerHTML;
        let resetTimeout = null;
        input.addEventListener("focus", function () {
            input.select();
        });
        button.addEventListener("click", function () {
            const showCopied = function () {
                button.textContent = button.dataset.copiedLabel;
                clearTimeout(resetTimeout);
                resetTimeout = setTimeout(function () {
                    button.innerHTML = original;
                    resetTimeout = null;
                }, 2000);
            };
            if (navigator.clipboard && window.isSecureContext) {
                navigator.clipboard.writeText(input.value).then(showCopied, function () {
                    input.select();
                });
            } else {
                // Fallback for insecure contexts: select the text so it can be copied manually
                input.select();
                try {
                    if (document.execCommand("copy")) {
                        showCopied();
                    }
                } catch (e) {
                    // Text stays selected for manual copying
                }
            }
        });
    }

    return {
        initPreferenceForm: initPreferenceForm,
        discardDrafts: discardDrafts,
        discardDraftsWithPrefix: discardDraftsWithPrefix,
        initCopyButton: initCopyButton,
    };
})();
