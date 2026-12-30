(function(){
    function openDialog(dialog) {
        if (!dialog || dialog.open) return;
        for (let parent = dialog.closest('details'); parent; parent = parent.parentElement.closest('details')) {
            parent.open = true;
        }
        dialog.showModal();
        dialog.scrollTop = 0;
    }
    document.addEventListener('click', function(event) {
        if (event.defaultPrevented || !event.target.closest) return;
        const trigger = event.target.closest('button[data-action-open]');
        if (trigger) openDialog(document.getElementById(trigger.getAttribute('aria-controls')));
        const close = event.target.closest('button[data-action-close]');
        if (close) close.closest('dialog').close();
    });
    function openRequested() {
        const dialog = document.querySelector('dialog.action-dialog[data-auto-open]');
        if (!dialog) return;
        dialog.removeAttribute('data-auto-open');
        openDialog(dialog);
    }
    function revealTarget() {
        const hash = window.location && window.location.hash;
        if (!hash) return;
        const item = document.getElementById(hash.slice(1));
        if (item && item.matches('details.compact-item')) item.open = true;
    }
    window.addEventListener('hashchange', revealTarget);
    window.addEventListener('dashboard:content-swapped', revealTarget);
    window.addEventListener('dashboard:content-swapped', openRequested);
    revealTarget();
    openRequested();
})();