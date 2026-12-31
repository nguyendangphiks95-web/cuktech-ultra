// Cài đặt kích thước thanh taskbar và tên máy theo cổng (chỉ có ở cửa sổ chính)
(() => {
  const KEYS = ['c1', 'c2', 'c3', 'a'];
  const card = document.createElement('section');
  card.className = 'card';
  const num = (id, label, min, max) =>
    `<div class="row"><div class="row-label">${label}</div><input id="${id}" type="number" min="${min}" max="${max}" style="width:80px"></div>`;
  card.innerHTML = '<div class="card-head"><h3>Thanh taskbar và tên máy</h3><span class="hint"></span></div>' +
    num('cfgH', 'Chiều cao thanh (28–80)', 28, 80) + num('cfgW', 'Chiều rộng tối thiểu (0 = tự động)', 0, 900) +
    KEYS.map(k => `<div class="row"><div class="row-label">Tên máy cổng ${k.toUpperCase()}</div><input id="cfgN_${k}" maxlength="20" placeholder="vd. iPhone của Phi" style="width:160px"></div>`).join('');
  document.getElementById('pageSettings').prepend(card);
  const el = id => card.querySelector('#' + id);
  let names = {};
  const label = () => KEYS.forEach(k => {
    const badge = document.querySelector(`.port[data-port="${k}"] .pbadge`);
    if (badge) badge.textContent = k.toUpperCase() + (names[k] ? ' · ' + names[k] : '');
  });
  function fill(c) {
    el('cfgH').value = c.ph; el('cfgW').value = c.pw; names = c.names;
    KEYS.forEach(k => { el('cfgN_' + k).value = names[k] || ''; });
    label();
  }
  async function init() {
    const api = window.pywebview && window.pywebview.api;
    if (!api || !api.get_cfg) return setTimeout(init, 500);
    fill(await api.get_cfg());
    card.addEventListener('change', async () => {
      fill(await api.set_cfg(+el('cfgH').value, +el('cfgW').value,
        Object.fromEntries(KEYS.map(k => [k, el('cfgN_' + k).value.trim()]))));
      card.querySelector('.hint').textContent = 'Đã lưu';
    });
    // Kéo trên thanh làm đổi số: đọc lại khi quay về cửa sổ này
    addEventListener('focus', async () => fill(await api.get_cfg()));
  }
  init();
})();
