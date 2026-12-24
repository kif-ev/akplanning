/**
 * Keep unsaved choices of the AK preference poll in the browser (localStorage)
 *
 * Every change of a preference is stored as a draft (per event, participant and category, see
 * AKPreference.views.draft_storage_key), so the choices are not lost when the participant leaves the page without
 * saving, the session expires, or saving fails. When the page is opened again, the draft is restored.
 * After the preferences of a category were saved successfully, the overview page discards its draft.
 *
 * Drafts are keyed by AK id (not by form index), since the order and number of rows can change in the meantime.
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
        if (!draft || typeof draft.choices !== "object" || draft.choices === null) {
            return null;
        }
        if (typeof draft.updated !== "number" || Date.now() - draft.updated > MAX_DRAFT_AGE_MS) {
            s.removeItem(key);
            return null;
        }
        return draft;
    }

    function saveDraft(s, key, choices) {
        try {
            s.setItem(key, JSON.stringify({updated: Date.now(), choices: choices}));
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
     * @param {HTMLFormElement} form preference form with data-draft-key, data-restored-message and data-discard-label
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

        if (s && key) {
            const draft = loadDraft(s, key);
            if (draft) {
                let restored = false;
                rows.forEach(function (row) {
                    const value = draft.choices[row.akId];
                    if (value === undefined || value === checkedValue(row)) {
                        return;
                    }
                    // Values that cannot be selected (anymore) are skipped
                    const radio = row.radios.find(function (r) {
                        return r.value === String(value) && !r.disabled;
                    });
                    if (radio) {
                        radio.checked = true;
                        restored = true;
                    }
                });
                if (restored) {
                    dirty = true;
                    showRestoredNotice(form, function () {
                        rows.forEach(function (row) {
                            const original = renderedValues.get(row.akId);
                            row.radios.forEach(function (r) {
                                r.checked = r.value === original;
                            });
                        });
                        s.removeItem(key);
                        dirty = false;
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
            if (!s || !key) {
                return;
            }
            const choices = {};
            rows.forEach(function (row) {
                const value = checkedValue(row);
                // Only keep choices that differ from what is saved on the server
                if (value !== null && value !== row.savedValue) {
                    choices[row.akId] = value;
                }
            });
            if (Object.keys(choices).length > 0) {
                saveDraft(s, key, choices);
            } else {
                s.removeItem(key);
            }
        });

        // The draft is kept on submit: it is only discarded once saving succeeded (see discardDrafts)
        form.addEventListener("submit", function () {
            dirty = false;
        });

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
        input.addEventListener("focus", function () {
            input.select();
        });
        button.addEventListener("click", function () {
            const showCopied = function () {
                const original = button.innerHTML;
                button.textContent = button.dataset.copiedLabel;
                setTimeout(function () {
                    button.innerHTML = original;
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
