(function () {
  const storageKey = 'examora-theme';
  let theme = 'light';

  try {
    theme = localStorage.getItem(storageKey) === 'dark' ? 'dark' : 'light';
  } catch (error) {
    console.warn('Theme preference could not be loaded.', error);
  }

  function applyTheme(nextTheme) {
    theme = nextTheme;
    document.documentElement.dataset.theme = theme;

    try {
      localStorage.setItem(storageKey, theme);
    } catch (error) {
      console.warn('Theme preference could not be saved.', error);
    }

    const button = document.getElementById('themeToggle');
    if (button) {
      button.textContent = theme === 'dark' ? '☀ Light mode' : '☾ Dark mode';
      button.setAttribute('aria-label', theme === 'dark' ? 'Switch to light mode' : 'Switch to dark mode');
      button.setAttribute('aria-pressed', String(theme === 'dark'));
    }
  }

  applyTheme(theme);

  function addToggle() {
    const button = document.createElement('button');
    button.id = 'themeToggle';
    button.className = 'theme-toggle';
    button.type = 'button';
    button.addEventListener('click', function () {
      applyTheme(theme === 'dark' ? 'light' : 'dark');
    });

    const header = document.querySelector('.topbar') || document.querySelector('body > header');
    const actionArea = header && header.querySelector('.topbar-right, .header-right, .header-links, .user');
    if (actionArea) {
      actionArea.appendChild(button);
    } else if (header) {
      header.appendChild(button);
    } else {
      button.classList.add('theme-toggle-fixed');
      document.body.appendChild(button);
    }

    applyTheme(theme);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', addToggle, { once: true });
  } else {
    addToggle();
  }
})();
