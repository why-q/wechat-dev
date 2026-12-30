document.getElementById('staff-roster')?.querySelector('[role="alert"]')?.closest('dialog').showModal();
const userSearch = document.getElementById('user-search');
if (userSearch) {
    const rows = Array.from(document.querySelectorAll('.user-row'), row => [row, row.textContent.toLowerCase()]);
    userSearch.addEventListener('input', function() {
        const term = userSearch.value.trim().toLowerCase();
        let matches = 0;
        for (const [row, text] of rows) {
            row.hidden = !text.includes(term);
            if (!row.hidden) matches++;
        }
        document.getElementById('user-count').textContent = `共 ${matches} 个账号`;
    });
}
document.addEventListener('click', function(event) {
    const trigger = event.target.closest('.user-row, .user-list-head button');
    if (trigger) {
        const dialog = document.getElementById(trigger.getAttribute('aria-controls'));
        dialog.showModal();
        dialog.scrollTop = 0;
        dialog.addEventListener('close', function() {
            dialog.querySelectorAll('form').forEach(form => form.reset());
            dialog.querySelectorAll('details').forEach(section => section.open = false);
        }, {once: true});
    } else if (event.target.closest('[data-user-close]')) {
        event.target.closest('dialog').close();
    }
});