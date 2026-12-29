document.addEventListener('DOMContentLoaded', () => {
        // Realtime sidebar menu search filter
        const searchInput = document.getElementById('menuSearchInput');
        if (searchInput) {
            searchInput.addEventListener('input', (e) => {
                const query = e.target.value.toLowerCase().trim();
                const navItems = document.querySelectorAll('.dashboard-sidebar .nav-item');
                navItems.forEach(item => {
                    const text = item.textContent.toLowerCase();
                    if (text.includes(query)) {
                        item.style.display = '';
                    } else {
                        item.style.display = 'none';
                    }
                });
            });
        }

        // Maintenance Toggle API Handler
        const toggleMaintBtn = document.getElementById('sidebarToggleMaintenanceBtn');
        const statusBadge = document.getElementById('sidebarStatusBadge');
        const statusDot = document.getElementById('sidebarStatusDot');
        const statusText = document.getElementById('sidebarStatusText');
        const statusSubtext = document.getElementById('sidebarStatusSubtext');

        if (toggleMaintBtn) {
            toggleMaintBtn.addEventListener('click', async () => {
                toggleMaintBtn.disabled = true;
                try {
                    const res = await fetch('/admin/api/maintenance/toggle/', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' }
                    });
                    const data = await res.json();
                    if (res.ok && data.success) {
                        if (data.is_maintenance_mode) {
                            statusBadge.className = 'status-indicator-pill status-pill-maint';
                            statusDot.className = 'rounded-circle bg-danger d-inline-block';
                            statusText.textContent = 'Maintenance';
                            statusSubtext.textContent = 'Website is under maintenance';
                            toggleMaintBtn.className = 'btn w-100 sidebar-maint-btn btn-maint-live';
                            toggleMaintBtn.textContent = 'Set to Live';
                        } else {
                            statusBadge.className = 'status-indicator-pill status-pill-live';
                            statusDot.className = 'rounded-circle bg-success d-inline-block';
                            statusText.textContent = 'Live';
                            statusSubtext.textContent = 'Visitors can access the website normally';
                            toggleMaintBtn.className = 'btn w-100 sidebar-maint-btn btn-maint-danger';
                            toggleMaintBtn.textContent = 'Set to Maintenance';
                        }
                    } else {
                        alert(data.message || 'Failed to toggle maintenance mode.');
                    }
                } catch (err) {
                    alert('Server error occurred while toggling maintenance mode.');
                } finally {
                    toggleMaintBtn.disabled = false;
                }
            });
        }
    });
