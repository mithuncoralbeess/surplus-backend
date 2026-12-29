document.addEventListener('DOMContentLoaded', () => {
        // Theme Switching Logic
        const themeBtn = document.getElementById('themeSwitchBtn');
        const themeDropdownBtn = document.getElementById('themeDropdownSwitchBtn');
        const themeToggleText = document.getElementById('themeToggleText');
        const themeIcon = document.getElementById('themeIcon');
        const htmlElement = document.documentElement;

        const currentTheme = localStorage.getItem('surplus_theme') || 'light';
        applyTheme(currentTheme);

        function applyTheme(theme) {
            if (theme === 'dark') {
                htmlElement.setAttribute('data-bs-theme', 'dark');
                document.body.classList.remove('bg-light', 'text-dark');
                document.body.classList.add('bg-dark', 'text-light');
                if (themeIcon) themeIcon.className = 'bi bi-sun-fill text-warning';
                if (themeToggleText) themeToggleText.textContent = 'Switch to Light Theme';
                if (themeBtn) themeBtn.setAttribute('title', 'Theme: Dark Mode (Click to switch to Light)');
            } else {
                htmlElement.setAttribute('data-bs-theme', 'light');
                document.body.classList.remove('bg-dark', 'text-light');
                document.body.classList.add('bg-light', 'text-dark');
                if (themeIcon) themeIcon.className = 'bi bi-moon';
                if (themeToggleText) themeToggleText.textContent = 'Switch to Dark Theme';
                if (themeBtn) themeBtn.setAttribute('title', 'Theme: Light Mode (Click to switch to Dark)');
            }
            localStorage.setItem('surplus_theme', theme);
        }

        function toggleCurrentTheme() {
            const current = htmlElement.getAttribute('data-bs-theme') || 'light';
            const nextTheme = current === 'dark' ? 'light' : 'dark';
            applyTheme(nextTheme);
        }

        if (themeBtn) themeBtn.addEventListener('click', toggleCurrentTheme);
        if (themeDropdownBtn) {
            themeDropdownBtn.addEventListener('click', (e) => {
                e.preventDefault();
                toggleCurrentTheme();
            });
        }

        // Fullscreen Toggle Handler
        const fsBtn = document.getElementById('fullscreenToggleBtn');
        const fsIcon = document.getElementById('fullscreenIcon');
        if (fsBtn && fsIcon) {
            fsBtn.addEventListener('click', () => {
                if (!document.fullscreenElement) {
                    document.documentElement.requestFullscreen().then(() => {
                        fsIcon.className = 'bi bi-fullscreen-exit';
                    }).catch(err => console.log(err));
                } else {
                    document.exitFullscreen().then(() => {
                        fsIcon.className = 'bi bi-fullscreen';
                    }).catch(err => console.log(err));
                }
            });
        }

        // -------------------------------------------------------------
        // Enterprise Real-Time Admin Notification Engine
        // -------------------------------------------------------------
        class AdminNotificationManager {
            constructor() {
                this.notifications = [];
                this.unreadCount = 0;
                this.currentFilter = 'all';
                this.pollInterval = null;
                this.soundEnabled = localStorage.getItem('surplus_admin_sound_muted') !== 'true';
                this.seenIds = new Set();
                this.isFirstLoad = true;

                this.dom = {
                    bellBtn: document.getElementById('adminNotificationBellBtn'),
                    bellIcon: document.getElementById('navbarBellIcon'),
                    badge: document.getElementById('navbarNotifBadge'),
                    list: document.getElementById('navbarNotifList'),
                    countAll: document.getElementById('countFilterAll'),
                    countUnread: document.getElementById('countFilterUnread'),
                    tabAll: document.getElementById('tabFilterAll'),
                    tabUnread: document.getElementById('tabFilterUnread'),
                    markAllBtn: document.getElementById('markAllReadNavbarBtn'),
                    markAllTextBtn: document.getElementById('markAllReadTextBtn'),
                    refreshBtn: document.getElementById('notifRefreshBtn'),
                    refreshIcon: document.getElementById('notifRefreshIcon'),
                    soundBtn: document.getElementById('notifSoundToggleBtn'),
                    soundIcon: document.getElementById('notifSoundIcon'),
                    lastSyncedText: document.getElementById('notifLastSyncedText'),
                    toastContainer: document.getElementById('adminToastContainer'),
                    dropdownWrapper: document.getElementById('adminNotificationDropdownWrapper')
                };

                this.init();
            }

            init() {
                this.updateSoundIcon();
                if (this.dom.list) {
                    this.dom.list.querySelectorAll('.notif-item-card[data-id]').forEach(el => {
                        const nid = parseInt(el.dataset.id, 10);
                        if (nid) this.seenIds.add(nid);
                    });
                }
                const initUnread = parseInt(this.dom.countUnread?.textContent || '0', 10);
                if (!isNaN(initUnread)) this.unreadCount = initUnread;
                this.isFirstLoad = false;
                if (this.dom.lastSyncedText) {
                    this.dom.lastSyncedText.textContent = 'Synced on page load';
                }
                this.bindEvents();
                // Network-aware background polling (prevents wasting bandwidth on 2G/3G/Save-Data)
                const conn = navigator.connection || navigator.mozConnection || navigator.webkitConnection;
                const getPollDelay = () => {
                    if (conn?.saveData || conn?.effectiveType === 'slow-2g' || conn?.effectiveType === '2g') return 300000;
                    if (conn?.effectiveType === '3g') return 120000;
                    return 45000;
                };
                const schedulePoll = () => {
                    if (this.pollInterval) clearTimeout(this.pollInterval);
                    this.pollInterval = setTimeout(() => {
                        if (!document.hidden) {
                            this.fetchData(false).finally(schedulePoll);
                        } else {
                            schedulePoll();
                        }
                    }, getPollDelay());
                };
                schedulePoll();
            }

            updateSoundIcon() {
                if (!this.dom.soundIcon) return;
                if (this.soundEnabled) {
                    this.dom.soundIcon.className = 'bi bi-volume-up-fill text-primary';
                    this.dom.soundBtn.setAttribute('title', 'Sound alerts enabled (Click to mute)');
                } else {
                    this.dom.soundIcon.className = 'bi bi-volume-mute-fill text-muted';
                    this.dom.soundBtn.setAttribute('title', 'Sound alerts muted (Click to enable)');
                }
            }

            bindEvents() {
                // Sound toggle
                if (this.dom.soundBtn) {
                    this.dom.soundBtn.addEventListener('click', (e) => {
                        e.stopPropagation();
                        this.soundEnabled = !this.soundEnabled;
                        localStorage.setItem('surplus_admin_sound_muted', (!this.soundEnabled).toString());
                        this.updateSoundIcon();
                        if (this.soundEnabled) this.playAudioChime();
                    });
                }

                // Manual refresh
                if (this.dom.refreshBtn) {
                    this.dom.refreshBtn.addEventListener('click', (e) => {
                        e.stopPropagation();
                        if (this.dom.refreshIcon) this.dom.refreshIcon.classList.add('spin-animation');
                        this.fetchData(true).finally(() => {
                            if (this.dom.refreshIcon) setTimeout(() => this.dom.refreshIcon.classList.remove('spin-animation'), 600);
                        });
                    });
                }

                // Filter tabs
                if (this.dom.tabAll) {
                    this.dom.tabAll.addEventListener('click', (e) => {
                        e.stopPropagation();
                        this.setFilter('all');
                    });
                }
                if (this.dom.tabUnread) {
                    this.dom.tabUnread.addEventListener('click', (e) => {
                        e.stopPropagation();
                        this.setFilter('unread');
                    });
                }

                // Mark all read
                const handleMarkAll = async (e) => {
                    e.preventDefault();
                    e.stopPropagation();
                    await this.markAllAsRead();
                };
                if (this.dom.markAllBtn) this.dom.markAllBtn.addEventListener('click', handleMarkAll);
                if (this.dom.markAllTextBtn) this.dom.markAllTextBtn.addEventListener('click', handleMarkAll);

                // Re-sync on dropdown open
                if (this.dom.bellBtn) {
                    this.dom.bellBtn.addEventListener('show.bs.dropdown', () => {
                        this.fetchData(true);
                    });
                }

                // Delegated click handling for notification feed items and action buttons
                if (this.dom.list) {
                    this.dom.list.addEventListener('click', (e) => {
                        const deleteBtn = e.target.closest('.notif-action-delete');
                        if (deleteBtn) {
                            e.stopPropagation();
                            e.preventDefault();
                            const card = deleteBtn.closest('.notif-item-card');
                            const id = parseInt(card?.dataset?.id, 10);
                            if (id) this.deleteNotif(id, e);
                            return;
                        }

                        const toggleBtn = e.target.closest('.notif-action-toggle-read');
                        if (toggleBtn) {
                            e.stopPropagation();
                            e.preventDefault();
                            const card = toggleBtn.closest('.notif-item-card');
                            const id = parseInt(card?.dataset?.id, 10);
                            const isRead = card?.dataset?.isRead === 'true' || !card?.classList.contains('is-unread');
                            if (id) this.toggleRead(id, !isRead, e);
                            return;
                        }

                        const card = e.target.closest('.notif-item-card');
                        if (card) {
                            const id = parseInt(card.dataset.id, 10);
                            const actionUrl = card.dataset.actionUrl || '/admin/notifications/';
                            if (id) {
                                this.handleClickItem(id, actionUrl);
                            } else {
                                window.location.href = actionUrl;
                            }
                        }
                    });
                }
            }

            setFilter(filterName) {
                this.currentFilter = filterName;
                if (this.dom.tabAll) this.dom.tabAll.classList.toggle('active', filterName === 'all');
                if (this.dom.tabUnread) this.dom.tabUnread.classList.toggle('active', filterName === 'unread');
                this.render();
            }

            async fetchData(forceSpinner = false) {
                try {
                    const res = await fetch('/admin/api/notifications/', {
                        headers: { 'Accept': 'application/json' }
                    });
                    if (!res.ok) return;
                    const data = await res.json();
                    if (!data.success) return;

                    const newNotifications = data.notifications || [];
                    const newUnreadCount = data.unread_count || 0;

                    // Detect brand new notifications arriving live
                    if (!this.isFirstLoad && newUnreadCount > this.unreadCount) {
                        const brandNewOnes = newNotifications.filter(n => !this.seenIds.has(n.id) && !n.is_read);
                        if (brandNewOnes.length > 0) {
                            this.triggerNewNotificationAlert(brandNewOnes[0]);
                        }
                    }

                    // Update tracked seen IDs
                    newNotifications.forEach(n => this.seenIds.add(n.id));

                    this.notifications = newNotifications;
                    this.unreadCount = newUnreadCount;
                    this.isFirstLoad = false;

                    this.updateBadges();
                    this.render();

                    if (this.dom.lastSyncedText) {
                        const now = new Date();
                        const timeStr = now.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
                        this.dom.lastSyncedText.innerHTML = `<i class="bi bi-check2 me-1 text-success"></i>Synced ${timeStr}`;
                    }
                } catch (err) {
                    console.error('[AdminNotificationManager] Sync error:', err);
                }
            }

            triggerNewNotificationAlert(latestNotif) {
                // 1. Shake the bell icon
                if (this.dom.bellIcon) {
                    this.dom.bellIcon.classList.remove('bell-ringing');
                    void this.dom.bellIcon.offsetWidth; // force reflow
                    this.dom.bellIcon.classList.add('bell-ringing');
                }

                // 2. Play sound chime
                if (this.soundEnabled) {
                    this.playAudioChime();
                }

                // 3. Show floating toast
                this.showToast(latestNotif);

                // 4. Native Browser notification if permission granted
                this.triggerBrowserNotification(latestNotif);
            }

            playAudioChime() {
                try {
                    const AudioContext = window.AudioContext || window.webkitAudioContext;
                    if (!AudioContext) return;
                    const ctx = new AudioContext();
                    if (ctx.state === 'suspended') ctx.resume();

                    const osc = ctx.createOscillator();
                    const gain = ctx.createGain();

                    osc.type = 'sine';
                    osc.frequency.setValueAtTime(880, ctx.currentTime);
                    osc.frequency.exponentialRampToValueAtTime(1320, ctx.currentTime + 0.08);

                    gain.gain.setValueAtTime(0.15, ctx.currentTime);
                    gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.35);

                    osc.connect(gain);
                    gain.connect(ctx.destination);

                    osc.start(ctx.currentTime);
                    osc.stop(ctx.currentTime + 0.35);
                } catch (e) { }
            }

            triggerBrowserNotification(notif) {
                try {
                    if ('Notification' in window && Notification.permission === 'granted') {
                        new Notification(notif.title, {
                            body: notif.message,
                            icon: '/static/images/favicon.ico'
                        });
                    }
                } catch (e) { }
            }

            showToast(notif) {
                if (!this.dom.toastContainer) return;

                const toast = document.createElement('div');
                toast.className = 'admin-live-toast';

                const iconMeta = this.getCategoryMeta(notif.notification_type, notif.title);

                toast.innerHTML = `
                    <div class="notif-avatar ${iconMeta.avatarClass}" style="width: 38px; height: 38px;">
                        <i class="bi ${iconMeta.icon}"></i>
                    </div>
                    <div class="flex-grow-1 overflow-hidden">
                        <div class="d-flex align-items-center justify-content-between mb-1">
                            <span class="badge bg-primary-subtle text-primary border border-primary-subtle font-monospace" style="font-size: 0.65rem;">${iconMeta.label}</span>
                            <span class="text-muted" style="font-size: 0.70rem;">Just now</span>
                        </div>
                        <h6 class="fw-bold mb-1 text-dark text-truncate" style="font-size: 0.85rem;">${this.escapeHtml(notif.title)}</h6>
                        <p class="text-secondary small mb-2 text-truncate" style="font-size: 0.78rem; line-height: 1.3;">${this.escapeHtml(notif.message)}</p>
                        <div class="d-flex align-items-center gap-2">
                            <span class="btn btn-sm btn-primary py-0.5 px-2.5 rounded-pill" style="font-size: 0.72rem;">View Details</span>
                            <span class="text-muted small" style="font-size: 0.72rem;">Click to open</span>
                        </div>
                    </div>
                    <button type="button" class="btn-close ms-1" style="font-size: 0.65rem;" aria-label="Close"></button>
                `;

                const closeToast = (e) => {
                    if (e) e.stopPropagation();
                    toast.classList.add('toast-hiding');
                    setTimeout(() => toast.remove(), 260);
                };

                toast.querySelector('.btn-close').addEventListener('click', closeToast);

                toast.addEventListener('click', () => {
                    this.markAsRead(notif.id, true);
                    if (notif.action_url) {
                        window.location.href = notif.action_url;
                    }
                });

                this.dom.toastContainer.appendChild(toast);

                setTimeout(() => {
                    if (toast.parentElement) closeToast();
                }, 6500);
            }

            updateBadges() {
                const count = this.unreadCount;
                if (this.dom.badge) {
                    if (count > 0) {
                        this.dom.badge.textContent = '';
                        this.dom.badge.setAttribute('title', `${count} unread notifications`);
                        this.dom.badge.classList.remove('d-none');
                        if (this.dom.bellBtn) this.dom.bellBtn.classList.add('has-unread');
                    } else {
                        this.dom.badge.textContent = '';
                        this.dom.badge.classList.add('d-none');
                        if (this.dom.bellBtn) this.dom.bellBtn.classList.remove('has-unread');
                    }
                }
                if (this.dom.countAll) this.dom.countAll.textContent = this.notifications.length;
                if (this.dom.countUnread) this.dom.countUnread.textContent = count;
            }

            render() {
                if (!this.dom.list) return;

                const filtered = this.currentFilter === 'unread'
                    ? this.notifications.filter(n => !n.is_read)
                    : this.notifications;

                if (filtered.length === 0) {
                    const isUnreadTab = this.currentFilter === 'unread';
                    this.dom.list.innerHTML = `
                        <div class="p-4 text-center text-muted">
                            <div class="rounded-circle d-inline-flex align-items-center justify-content-center mb-2 bg-light text-secondary" style="width: 52px; height: 52px;">
                                <i class="bi ${isUnreadTab ? 'bi-check2-circle text-success' : 'bi-bell-slash text-secondary'} fs-3"></i>
                            </div>
                            <h6 class="fw-bold text-dark mb-1" style="font-size: 0.90rem;">
                                ${isUnreadTab ? 'All Caught Up!' : 'No Notifications'}
                            </h6>
                            <p class="small text-secondary mb-0" style="font-size: 0.78rem;">
                                ${isUnreadTab ? 'No unread alerts requiring your attention.' : 'New activity and submissions will stream in live.'}
                            </p>
                        </div>
                    `;
                    return;
                }

                let html = '';
                filtered.forEach(n => {
                    const meta = this.getCategoryMeta(n.notification_type, n.title);
                    const unreadClass = n.is_read ? '' : 'is-unread';
                    const timeAgo = n.time_ago || (n.created_at_formatted ? n.created_at_formatted.split(' ')[0] : 'Recently');

                    html += `
                        <div class="notif-item-card ${unreadClass}" id="notifRow-${n.id}" data-id="${n.id}" data-action-url="${this.escapeHtml(n.action_url || '/admin/notifications/')}" data-is-read="${n.is_read ? 'true' : 'false'}">
                            <div class="notif-avatar ${meta.avatarClass}">
                                <i class="bi ${meta.icon}"></i>
                            </div>

                            <div class="notif-body">
                                <div class="d-flex align-items-start justify-content-between gap-2 mb-1">
                                    <div class="notif-title">${this.escapeHtml(n.title)}</div>
                                    <span class="notif-time">${this.escapeHtml(timeAgo)}</span>
                                </div>

                                <div class="notif-desc">${this.escapeHtml(n.message)}</div>

                                <div class="d-flex align-items-center justify-content-between mt-2 pt-0.5">
                                    <div class="d-flex align-items-center gap-2 flex-wrap">
                                        <span class="notif-category-pill ${meta.tagClass}">${meta.label}</span>
                                        ${!n.is_read ? '<span class="notif-badge-new">NEW</span>' : ''}
                                    </div>

                                    <div class="notif-hover-actions">
                                        <button type="button" class="notif-action-btn notif-action-toggle-read" title="${n.is_read ? 'Mark as unread' : 'Mark as read'}">
                                            <i class="bi ${n.is_read ? 'bi-envelope' : 'bi-check2'}"></i>
                                        </button>
                                        <button type="button" class="notif-action-btn notif-action-delete" title="Dismiss">
                                            <i class="bi bi-x-lg"></i>
                                        </button>
                                    </div>
                                </div>
                            </div>
                        </div>
                    `;
                });

                this.dom.list.innerHTML = html;
            }

            getCategoryMeta(type, title) {
                const t = (type || 'SYSTEM').toUpperCase();
                const titleStr = (title || '').toUpperCase();

                if (t === 'LISTING' || titleStr.includes('LOT')) {
                    return {
                        icon: 'bi-boxes',
                        avatarClass: 'notif-avatar-listing',
                        tagClass: 'notif-tag-listing',
                        label: 'Lot Listing'
                    };
                }
                if (t === 'RFQ' || titleStr.includes('RFQ')) {
                    return {
                        icon: 'bi-file-earmark-text-fill',
                        avatarClass: 'notif-avatar-rfq',
                        tagClass: 'notif-tag-rfq',
                        label: 'Buyer RFQ'
                    };
                }
                if (t === 'USER_REGISTRATION' || t === 'USER' || titleStr.includes('USER') || titleStr.includes('VENDOR')) {
                    return {
                        icon: 'bi-person-plus-fill',
                        avatarClass: 'notif-avatar-admin',
                        tagClass: 'notif-tag-admin',
                        label: 'New User'
                    };
                }
                if (t === 'ADMIN_REGISTRATION') {
                    return {
                        icon: 'bi-shield-check',
                        avatarClass: 'notif-avatar-admin',
                        tagClass: 'notif-tag-admin',
                        label: 'Admin Staff'
                    };
                }
                if (t === 'APPROVAL') {
                    return {
                        icon: 'bi-check2-circle',
                        avatarClass: 'notif-avatar-approval',
                        tagClass: 'notif-tag-approval',
                        label: 'Approval'
                    };
                }
                if (t === 'ENQUIRY' || titleStr.includes('PRODUCT') || titleStr.includes('ENQUIRY')) {
                    return {
                        icon: 'bi-tag-fill',
                        avatarClass: 'notif-avatar-enquiry',
                        tagClass: 'notif-tag-enquiry',
                        label: 'Product Enquiry'
                    };
                }
                return {
                    icon: 'bi-bell-fill',
                    avatarClass: 'notif-avatar-system',
                    tagClass: 'notif-tag-system',
                    label: 'System'
                };
            }

            async handleClickItem(notifId, targetUrl) {
                await this.markAsRead(notifId, true);
                if (targetUrl) {
                    window.location.href = targetUrl;
                }
            }

            async toggleRead(notifId, makeRead, event) {
                if (event) {
                    event.stopPropagation();
                    event.preventDefault();
                }
                await this.markAsRead(notifId, makeRead);
            }

            async markAsRead(notifId, isRead) {
                // Optimistic UI update
                const target = this.notifications.find(n => n.id === notifId);
                if (target) {
                    target.is_read = isRead;
                    this.unreadCount = this.notifications.filter(n => !n.is_read).length;
                    this.updateBadges();
                    this.render();
                } else {
                    const row = document.getElementById(`notifRow-${notifId}`);
                    if (row) {
                        row.dataset.isRead = isRead ? 'true' : 'false';
                        if (isRead) {
                            row.classList.remove('is-unread');
                            const badge = row.querySelector('.notif-badge-new');
                            if (badge) badge.remove();
                            const icon = row.querySelector('.notif-action-toggle-read i');
                            if (icon) icon.className = 'bi bi-envelope';
                        } else {
                            row.classList.add('is-unread');
                            const icon = row.querySelector('.notif-action-toggle-read i');
                            if (icon) icon.className = 'bi bi-check2';
                        }
                    }
                }

                try {
                    await fetch(`/admin/api/notifications/${notifId}/read/`, {
                        method: 'POST',
                        headers: {
                            'Content-Type': 'application/json',
                            'X-CSRFToken': this.getCsrfToken()
                        },
                        body: JSON.stringify({ is_read: isRead })
                    });
                } catch (e) {
                    console.error('[AdminNotificationManager] Mark read error:', e);
                }
            }

            async deleteNotif(notifId, event) {
                if (event) {
                    event.stopPropagation();
                    event.preventDefault();
                }

                // Optimistic UI slide out
                const row = document.getElementById(`notifRow-${notifId}`);
                if (row) {
                    row.style.transition = 'all 0.25s ease';
                    row.style.opacity = '0';
                    row.style.transform = 'translateX(30px)';
                }

                setTimeout(() => {
                    this.notifications = this.notifications.filter(n => n.id !== notifId);
                    this.unreadCount = this.notifications.filter(n => !n.is_read).length;
                    this.updateBadges();
                    if (this.notifications.length > 0) {
                        this.render();
                    } else if (row) {
                        row.remove();
                    }
                }, 250);

                try {
                    await fetch(`/admin/api/notifications/${notifId}/delete/`, {
                        method: 'DELETE',
                        headers: {
                            'Content-Type': 'application/json',
                            'X-CSRFToken': this.getCsrfToken()
                        }
                    });
                } catch (e) {
                    console.error('[AdminNotificationManager] Delete error:', e);
                }
            }

            async markAllAsRead() {
                // Optimistic UI update
                this.notifications.forEach(n => n.is_read = true);
                this.unreadCount = 0;
                this.updateBadges();
                this.render();

                try {
                    await fetch('/admin/api/notifications/read-all/', {
                        method: 'POST',
                        headers: {
                            'Content-Type': 'application/json',
                            'X-CSRFToken': this.getCsrfToken()
                        }
                    });
                } catch (e) {
                    console.error('[AdminNotificationManager] Mark all read error:', e);
                }
            }

            getCsrfToken() {
                const hiddenEl = document.getElementById('adminNavbarCsrfToken');
                if (hiddenEl && hiddenEl.value) return hiddenEl.value;
                const cookies = document.cookie.split(';');
                for (let c of cookies) {
                    const [name, val] = c.trim().split('=');
                    if (name === 'csrftoken') return val;
                }
                return '';
            }

            escapeHtml(str) {
                if (!str) return '';
                return String(str)
                    .replace(/&/g, '&amp;')
                    .replace(/</g, '&lt;')
                    .replace(/>/g, '&gt;')
                    .replace(/"/g, '&quot;')
                    .replace(/'/g, '&#039;');
            }
        }

        window.adminNotifEngine = new AdminNotificationManager();
    });
