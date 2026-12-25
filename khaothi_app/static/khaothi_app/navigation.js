(() => {
    const nav = document.querySelector('body > nav');
    if (!nav?.querySelector('.nav-btn')) return;
    const toggle = document.createElement('button');
    toggle.type = 'button';
    toggle.className = 'portal-menu-toggle';
    nav.id ||= 'portal-navigation';
    toggle.setAttribute('aria-controls', nav.id);
    nav.before(toggle);

    function expand(open) {
        nav.classList.toggle('menu-closed', !open);
        toggle.setAttribute('aria-expanded', String(open));
        toggle.textContent = open ? '×   Đóng danh mục' : '☰   Danh mục chức năng';
    }
    expand(false);
    toggle.addEventListener('click', () => expand(nav.classList.contains('menu-closed')));
    nav.addEventListener('click', event => {
        const action = event.target.closest('a,button');
        if (action && !action.getAttribute('onclick')?.includes('toggleDropdown')) expand(false);
    });
    nav.addEventListener('keydown', event => {
        if (event.key === 'Escape' && toggle.offsetWidth) {
            expand(false);
            toggle.focus();
        }
    });
})();
