(function() {
    let currentRejectTarget = null;
    let rejectionModalInstance = null;

    function getCsrfToken() {
        const input = document.querySelector('input[name="csrfmiddlewaretoken"]');
        if (input && input.value) return input.value;
        const cookie = document.cookie.split('; ').find(row => row.startsWith('csrftoken='));
        const navTok = document.getElementById('adminNavbarCsrfToken'); return cookie ? decodeURIComponent(cookie.split('=')[1]) : (navTok ? navTok.value : '');
    }

    function initRejectionModal() {
        const modalEl = document.getElementById('rejectionReasonModal');
        if (!modalEl) return null;
        if (!rejectionModalInstance && typeof bootstrap !== 'undefined' && bootstrap.Modal) {
            rejectionModalInstance = new bootstrap.Modal(modalEl, { backdrop: 'static', keyboard: true });
        }
        return rejectionModalInstance;
    }

    window.openRejectionModal = function(options) {
        // options: { id, type: 'product'|'lot'|'seller', title, onSuccess }
        currentRejectTarget = options || {};
        const modalEl = document.getElementById('rejectionReasonModal');
        if (!modalEl) return;
        const modal = initRejectionModal();

        const titleEl = document.getElementById('rejectionItemTitle');
        const textarea = document.getElementById('rejectionReasonTextarea');
        const charCount = document.getElementById('rejectionCharCount');
        const errorEl = document.getElementById('rejectionReasonError');
        const submitBtn = document.getElementById('rejectionModalSubmitBtn');

        if (titleEl) {
            const typeLabel = (options.type === 'lot') ? 'Lot' : 'Product';
            titleEl.textContent = `Rejecting ${typeLabel}: ${options.title || '#' + options.id}`;
        }
        if (textarea) {
            textarea.value = options.initialReason || '';
            textarea.classList.remove('is-invalid');
        }
        if (charCount) charCount.textContent = `${(textarea ? textarea.value.length : 0)} characters`;
        if (errorEl) errorEl.classList.add('d-none');
        if (submitBtn) {
            submitBtn.disabled = false;
            submitBtn.innerHTML = '<i class="bi bi-x-circle-fill"></i><span>Confirm & Send Rejection</span>';
        }

        if (modal) {
            modal.show();
            setTimeout(() => { if (textarea) textarea.focus(); }, 350);
        }
    };

    document.addEventListener('DOMContentLoaded', function() {
        const modalEl = document.getElementById('rejectionReasonModal');
        if (!modalEl) return;

        const textarea = document.getElementById('rejectionReasonTextarea');
        const charCount = document.getElementById('rejectionCharCount');
        const errorEl = document.getElementById('rejectionReasonError');
        const submitBtn = document.getElementById('rejectionModalSubmitBtn');

        if (textarea && charCount) {
            textarea.addEventListener('input', function() {
                charCount.textContent = `${textarea.value.length} characters`;
                if (textarea.value.trim().length > 0) {
                    textarea.classList.remove('is-invalid');
                    if (errorEl) errorEl.classList.add('d-none');
                }
            });
        }

        // Quick chip clicks
        document.querySelectorAll('.rejection-chip').forEach(chip => {
            chip.addEventListener('click', function(e) {
                e.preventDefault();
                const reasonText = this.dataset.reason || '';
                if (!textarea) return;
                const existing = textarea.value.trim();
                if (!existing) {
                    textarea.value = reasonText;
                } else if (!existing.includes(reasonText)) {
                    textarea.value = existing + ' ' + reasonText;
                }
                textarea.dispatchEvent(new Event('input'));
                textarea.focus();
            });
        });

        // Submit action
        if (submitBtn) {
            submitBtn.addEventListener('click', async function(e) {
                e.preventDefault();
                if (!currentRejectTarget || !currentRejectTarget.id) {
                    alert('No item selected for rejection.');
                    return;
                }

                const reason = (textarea ? textarea.value.trim() : '');
                if (!reason) {
                    if (textarea) textarea.classList.add('is-invalid');
                    if (errorEl) errorEl.classList.remove('d-none');
                    if (textarea) textarea.focus();
                    return;
                }

                submitBtn.disabled = true;
                submitBtn.innerHTML = '<span class="spinner-border spinner-border-sm me-1.5" role="status"></span><span>Rejecting & Sending Email...</span>';

                const targetType = (currentRejectTarget.type === 'lot') ? 'lots' : 'seller';
                const apiUrl = `/admin/api/enquiries/${targetType}/${currentRejectTarget.id}/status/`;

                try {
                    const response = await fetch(apiUrl, {
                        method: 'POST',
                        headers: {
                            'Content-Type': 'application/json',
                            'X-CSRFToken': getCsrfToken()
                        },
                        body: JSON.stringify({
                            status: 'declined',
                            reason: reason,
                            rejection_reason: reason
                        })
                    });

                    const data = await response.json().catch(() => null);

                    if (response.ok && data && data.success) {
                        const modal = initRejectionModal();
                        if (modal) modal.hide();
                        if (typeof currentRejectTarget.onSuccess === 'function') {
                            currentRejectTarget.onSuccess(data);
                        } else {
                            window.location.reload();
                        }
                    } else {
                        const errMsg = (data && (data.message || data.error)) || 'Failed to reject listing. Please try again.';
                        alert(errMsg);
                        submitBtn.disabled = false;
                        submitBtn.innerHTML = '<i class="bi bi-x-circle-fill"></i><span>Confirm & Send Rejection</span>';
                    }
                } catch (err) {
                    console.error('Rejection submission error:', err);
                    alert('Connection error. Please check your network and try again.');
                    submitBtn.disabled = false;
                    submitBtn.innerHTML = '<i class="bi bi-x-circle-fill"></i><span>Confirm & Send Rejection</span>';
                }
            });
        }
    });
})();
