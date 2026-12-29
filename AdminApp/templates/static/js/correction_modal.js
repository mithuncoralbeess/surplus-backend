(function() {
    let currentCorrectionTarget = null;
    let correctionModalInstance = null;

    function getCsrfToken() {
        const input = document.querySelector('input[name="csrfmiddlewaretoken"]');
        if (input && input.value) return input.value;
        const cookie = document.cookie.split('; ').find(row => row.startsWith('csrftoken='));
        const navTok = document.getElementById('adminNavbarCsrfToken'); return cookie ? decodeURIComponent(cookie.split('=')[1]) : (navTok ? navTok.value : '');
    }

    function initCorrectionModal() {
        const modalEl = document.getElementById('correctionReasonModal');
        if (!modalEl) return null;
        if (!correctionModalInstance && typeof bootstrap !== 'undefined' && bootstrap.Modal) {
            correctionModalInstance = new bootstrap.Modal(modalEl, { backdrop: 'static', keyboard: true });
        }
        return correctionModalInstance;
    }

    window.openCorrectionModal = function(options) {
        // options: { id, type: 'product'|'lot', title, initialReason, initialSuggestion, onSuccess }
        currentCorrectionTarget = options || {};
        const modalEl = document.getElementById('correctionReasonModal');
        if (!modalEl) return;
        const modal = initCorrectionModal();

        const titleEl = document.getElementById('correctionItemTitle');
        const reasonTextarea = document.getElementById('correctionReasonTextarea');
        const suggTextarea = document.getElementById('correctionSuggestionTextarea');
        const charCount = document.getElementById('correctionCharCount');
        const errorEl = document.getElementById('correctionReasonError');
        const submitBtn = document.getElementById('correctionModalSubmitBtn');

        if (titleEl) {
            const typeLabel = (options.type === 'lot') ? 'Lot' : 'Product';
            titleEl.textContent = `Requesting Correction for ${typeLabel}: ${options.title || '#' + options.id}`;
        }
        if (reasonTextarea) {
            reasonTextarea.value = options.initialReason || '';
            reasonTextarea.classList.remove('is-invalid');
        }
        if (suggTextarea) {
            suggTextarea.value = options.initialSuggestion || '';
        }
        if (charCount) charCount.textContent = `${(reasonTextarea ? reasonTextarea.value.length : 0)} characters`;
        if (errorEl) errorEl.classList.add('d-none');
        if (submitBtn) {
            submitBtn.disabled = false;
            submitBtn.innerHTML = '<i class="bi bi-send-fill"></i><span>Send Correction Request</span>';
        }

        if (modal) {
            modal.show();
            setTimeout(() => { if (reasonTextarea) reasonTextarea.focus(); }, 350);
        }
    };

    document.addEventListener('DOMContentLoaded', function() {
        const modalEl = document.getElementById('correctionReasonModal');
        if (!modalEl) return;

        const reasonTextarea = document.getElementById('correctionReasonTextarea');
        const suggTextarea = document.getElementById('correctionSuggestionTextarea');
        const charCount = document.getElementById('correctionCharCount');
        const errorEl = document.getElementById('correctionReasonError');
        const submitBtn = document.getElementById('correctionModalSubmitBtn');

        if (reasonTextarea && charCount) {
            reasonTextarea.addEventListener('input', function() {
                charCount.textContent = `${reasonTextarea.value.length} characters`;
                if (reasonTextarea.value.trim().length > 0) {
                    reasonTextarea.classList.remove('is-invalid');
                    if (errorEl) errorEl.classList.add('d-none');
                }
            });
        }

        // Quick chip clicks
        document.querySelectorAll('.correction-chip').forEach(chip => {
            chip.addEventListener('click', function(e) {
                e.preventDefault();
                const reasonText = this.dataset.reason || '';
                const suggText = this.dataset.sugg || '';

                if (reasonTextarea && reasonText) {
                    const existing = reasonTextarea.value.trim();
                    if (!existing) {
                        reasonTextarea.value = reasonText;
                    } else if (!existing.includes(reasonText)) {
                        reasonTextarea.value = existing + ' ' + reasonText;
                    }
                    reasonTextarea.dispatchEvent(new Event('input'));
                }

                if (suggTextarea && suggText) {
                    const existingSugg = suggTextarea.value.trim();
                    if (!existingSugg) {
                        suggTextarea.value = suggText;
                    } else if (!existingSugg.includes(suggText)) {
                        suggTextarea.value = existingSugg + ' ' + suggText;
                    }
                }

                if (reasonTextarea) reasonTextarea.focus();
            });
        });

        // Submit action
        if (submitBtn) {
            submitBtn.addEventListener('click', async function(e) {
                e.preventDefault();
                if (!currentCorrectionTarget || !currentCorrectionTarget.id) {
                    alert('No item selected for correction.');
                    return;
                }

                const reason = (reasonTextarea ? reasonTextarea.value.trim() : '');
                const suggestion = (suggTextarea ? suggTextarea.value.trim() : '');

                if (!reason) {
                    if (reasonTextarea) reasonTextarea.classList.add('is-invalid');
                    if (errorEl) errorEl.classList.remove('d-none');
                    if (reasonTextarea) reasonTextarea.focus();
                    return;
                }

                submitBtn.disabled = true;
                submitBtn.innerHTML = '<span class="spinner-border spinner-border-sm me-1.5" role="status"></span><span>Sending Correction Request...</span>';

                const targetType = (currentCorrectionTarget.type === 'lot') ? 'lots' : 'seller';
                const apiUrl = `/admin/api/enquiries/${targetType}/${currentCorrectionTarget.id}/status/`;

                try {
                    const response = await fetch(apiUrl, {
                        method: 'POST',
                        headers: {
                            'Content-Type': 'application/json',
                            'X-CSRFToken': getCsrfToken()
                        },
                        body: JSON.stringify({
                            status: 'correction_needed',
                            reason: reason,
                            correction_reason: reason,
                            suggestion: suggestion,
                            correction_suggestion: suggestion
                        })
                    });

                    const data = await response.json().catch(() => null);

                    if (response.ok && data && data.success) {
                        const modal = initCorrectionModal();
                        if (modal) modal.hide();
                        if (typeof currentCorrectionTarget.onSuccess === 'function') {
                            currentCorrectionTarget.onSuccess(data);
                        } else {
                            window.location.reload();
                        }
                    } else {
                        const errMsg = (data && (data.message || data.error)) || 'Failed to submit correction request. Please try again.';
                        alert(errMsg);
                        submitBtn.disabled = false;
                        submitBtn.innerHTML = '<i class="bi bi-send-fill"></i><span>Send Correction Request</span>';
                    }
                } catch (err) {
                    console.error('Correction submission error:', err);
                    alert('Connection error. Please check your network and try again.');
                    submitBtn.disabled = false;
                    submitBtn.innerHTML = '<i class="bi bi-send-fill"></i><span>Send Correction Request</span>';
                }
            });
        }
    });
})();
