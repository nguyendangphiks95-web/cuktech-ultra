(() => {
  let en = false; try { en = localStorage.getItem('uiLang') === 'en'; } catch (e) {}
  const L = (vi, e) => en ? e : vi;
  const card = document.createElement('section');
  card.className = 'card';
  card.innerHTML = '<div class="card-head"><h3>' + L('Cập nhật phần mềm', 'Software update') + '</h3><span class="hint" id="upHint"></span></div>' +
    '<div class="btn-row"><button class="btn" id="upCheck">' + L('Kiểm tra cập nhật', 'Check for updates') + '</button>' +
    '<button class="btn primary" id="upOpen" hidden>' + L('Mở trang tải', 'Open download page') + '</button></div>';
  document.getElementById('pageSettings').appendChild(card);
  const hint = card.querySelector('#upHint'), open = card.querySelector('#upOpen'), btn = card.querySelector('#upCheck');
  async function check() {
    btn.disabled = true; hint.textContent = L('Đang kiểm tra…', 'Checking…');
    try {
      const d = await (await fetch('/api/update')).json();
      open.hidden = !d.newer;
      hint.textContent = !d.ok ? L('Không kiểm tra được', 'Check failed') : d.newer ? L('Có bản mới ', 'New version ') + d.latest : L('Đang dùng bản mới nhất', 'Up to date') + ` (${d.current})`;
      document.querySelector('#tabs [data-tab="settings"]').classList.toggle('has-update', !!d.newer);
    } catch (e) { hint.textContent = L('Không kiểm tra được', 'Check failed'); }
    btn.disabled = false;
  }
  btn.onclick = check;
  open.onclick = () => fetch('/api/update/open', { method: 'POST' });
  check();
})();
(() => {
  const card = document.createElement('section');
  card.className = 'card';
  card.innerHTML = '<div class="card-head"><h3>Cài đặt mặc định</h3><span class="hint"></span></div>' +
    '<div class="btn-row"><button class="btn">Khôi phục cài đặt mặc định</button></div>';
  document.getElementById('pageSettings').appendChild(card);
  const btn = card.querySelector('button'), hint = card.querySelector('.hint'), label = btn.textContent;
  let timer = null;
  const post = async (url, body) => {
    const r = await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    if (!r.ok) throw new Error((await r.json()).error || r.status);
  };
  btn.onclick = async () => {
    if (!timer) {
      btn.textContent = 'Bấm lần nữa để xác nhận';
      timer = setTimeout(() => { timer = null; btn.textContent = label; }, 4000);
      return;
    }
    clearTimeout(timer); timer = null; btn.disabled = true; btn.textContent = label;
    try {
      const s = await (await fetch('/api/state')).json();
      const ui = { always_on_top: true, background: 'clear', dock_ball: true, ball_pos: null };
      if (!s.demo) ui.auto_start = false;
      await post('/api/ui', ui);
      for (const d of s.devices) {
        const base = '/api/devices/' + encodeURIComponent(d.id);
        await post(base + '/guard', { enabled: true, strict: false, ports: ['c1', 'c2'], voltage: 15, current: 0.2, hold: 1 });
        await post(base + '/auto_stop', { enabled: true, minutes: 10, voltage: 15, ports: ['c1', 'c2', 'c3', 'a'] });
      }
      hint.textContent = 'Đã khôi phục';
    } catch (e) { hint.textContent = 'Lỗi: ' + e.message; }
    btn.disabled = false;
  };
})();
