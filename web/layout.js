// Sắp xếp cửa sổ chính: chức năng chính lên đầu, gập từng mục, chế độ thu gọn
(() => {
  if (!document.documentElement.classList.contains('win')) return;
  const $ = s => document.querySelector(s);
  const load = (k, d) => { try { return JSON.parse(localStorage.getItem(k)) ?? d; } catch (e) { return d; } };
  const save = (k, v) => { try { localStorage.setItem(k, JSON.stringify(v)); } catch (e) {} };

  // Cột trái: tổng công suất, 4 cổng, rồi mới tới biểu đồ
  $('#ports').after($('#liveCard'));

  // Cột phải: Thiết bị và Chế độ sạc đứng riêng, phần còn lại chia theo thẻ
  const page = $('#pageSettings');
  const cardOf = q => $(q) && $(q).closest('.card');
  const pinned = ['#infoModel', '#scenes'].map(cardOf).filter(Boolean);
  const tabs = [
    ['safe', '🛡️ Bảo vệ', ['#swGuard', '#swAutoStop']],
    ['view', '🖥️ Hiển thị', ['#cfgH', '#screenChips']],
    ['system', '⚙️ Hệ thống', ['#swAutoStart']],
  ];
  const bar = document.createElement('div');
  bar.id = 'tabBar';
  const grouped = [];
  tabs.forEach(([id, label, selectors]) => {
    selectors.map(cardOf).filter(Boolean).forEach(card => { card.dataset.tab = id; grouped.push(card); });
    const b = document.createElement('button');
    b.dataset.id = id;
    b.textContent = label;
    b.onclick = () => show(id);
    bar.append(b);
  });
  // mục chưa phân nhóm (cập nhật, mặc định…) vào Hệ thống
  [...page.children].filter(c => c.classList.contains('card') && !pinned.includes(c) && !grouped.includes(c))
    .forEach(card => { card.dataset.tab = 'system'; grouped.push(card); });
  const tail = [...page.children].filter(c => !pinned.includes(c) && !grouped.includes(c));
  page.append(...pinned, bar, ...grouped, ...tail);
  function show(id) {
    bar.querySelectorAll('button').forEach(b => b.classList.toggle('active', b.dataset.id === id));
    grouped.forEach(c => c.classList.toggle('offtab', c.dataset.tab !== id));
    save('tab', id);
  }
  const last = load('tab', 'safe');
  show(tabs.some(t => t[0] === last) ? last : 'safe');

  // Bấm tiêu đề để gập/mở; mặc định mở, nhớ lựa chọn cho lần sau
  const folded = load('folded2', {});
  page.querySelectorAll('.card').forEach(card => {
    const head = card.querySelector('.card-head');
    if (!head) return;
    const key = head.querySelector('h3').textContent;
    card.classList.toggle('fold', !!folded[key]);
    head.addEventListener('click', () => { folded[key] = card.classList.toggle('fold'); save('folded2', folded); });
  });

  const btn = document.createElement('button');
  btn.className = 'btn small';
  btn.id = 'btnCompact';
  $('#topBar').append(btn);
  let compact = load('compact', false);
  function apply(resize) {
    document.documentElement.classList.toggle('compact', compact);
    btn.textContent = compact ? 'Mở rộng' : 'Thu gọn';
    const api = window.pywebview && window.pywebview.api;
    if (resize && api && api.set_compact) api.set_compact(compact);
  }
  btn.onclick = () => { compact = !compact; save('compact', compact); apply(true); };
  apply(false);

  // Kết nối / ngắt kết nối / tự kết nối
  const link = $('#btnLink'), autoLink = $('#swAutoConnect');
  const post = (url, body) => fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body || {}) }).then(r => { if (!r.ok) throw new Error(); });
  setInterval(() => {
    const d = current();
    link.hidden = !d;
    if (d) link.textContent = d.paused || d.phase === 'stopped' ? 'Kết nối' : 'Ngắt kết nối';
  }, 500);
  link.onclick = async () => {
    const d = current();
    if (!d) return;
    const off = d.paused || d.phase === 'stopped';
    if (!off && d.guard && d.guard.enabled && !confirm('Ngắt kết nối? Chống quá áp và tự dừng sẽ ngừng hoạt động.')) return;
    link.disabled = true;
    await post(`/api/devices/${encodeURIComponent(d.id)}/${off ? 'connect' : 'disconnect'}`).catch(() => alert('Không thực hiện được'));
    link.disabled = false;
  };
  fetch('/api/state').then(r => r.json()).then(s => { autoLink.checked = s.ui.auto_connect !== false; }).catch(() => {});
  autoLink.onchange = () => post('/api/ui', { auto_connect: autoLink.checked }).catch(() => { autoLink.checked = !autoLink.checked; });

  // Chữ ký tác giả
  const sign = document.createElement('div');
  sign.textContent = '⚡ © 2026 NGUYỄN PHI';
  sign.style.cssText = 'text-align:center;font:700 11px "Segoe UI";letter-spacing:2px;color:#2dd4ee;flex:none';
  $('#pageDash').append(sign);

  // Công tắc thông báo ngoại tuyến
  const sw = $('#swOfflineNotify');
  fetch('/api/state').then(r => r.json()).then(s => { sw.checked = s.ui.offline_notify !== false; }).catch(() => {});
  sw.onchange = () => fetch('/api/ui', { method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ offline_notify: sw.checked }) })
    .then(r => { if (!r.ok) sw.checked = !sw.checked; }).catch(() => { sw.checked = !sw.checked; });
  if (compact) addEventListener('pywebviewready', () => apply(true));
})();
