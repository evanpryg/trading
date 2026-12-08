// STARLIGHT login: posts the token as JSON; the server answers with an HttpOnly session cookie.
(() => {
  'use strict';
  const form = document.getElementById('login-form');
  const err = document.getElementById('login-error');
  const btn = document.getElementById('login-btn');
  if (new URLSearchParams(location.search).has('gagal')) err.textContent = 'Token salah.';
  form.addEventListener('submit', async (ev) => {
    ev.preventDefault();
    err.textContent = '';
    btn.disabled = true;
    try {
      const res = await fetch('/api/login', {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ token: form.token.value }),
      });
      if (res.ok) {
        form.token.value = '';
        location.replace('/');
        return;
      }
      const body = await res.json().catch(() => ({}));
      err.textContent = res.status === 429 ? 'Terlalu banyak percobaan. Tunggu 1 menit.' : (body.detail || 'Token salah.');
    } catch (e) {
      err.textContent = 'Server dashboard tidak bisa dihubungi.';
    } finally {
      btn.disabled = false;
    }
  });
})();
