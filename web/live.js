(() => {
  const KEYS = ['c1', 'c2', 'c3', 'a'], COLORS = ['#2dd4ee', '#a78bfa', '#fbbf24', '#4ade80'], N = 60;
  const hist = KEYS.map(() => []);
  const add = (parent, id, html) => {
    const c = document.createElement('section');
    c.className = 'card'; c.id = id; c.innerHTML = html; parent.appendChild(c); return c;
  };
  const chart = add(document.getElementById('pageDash'), 'liveCard',
    '<div class="card-head"><h3>Công suất 60 giây qua</h3><span class="hint"></span></div>' +
    '<svg viewBox="0 0 590 150" preserveAspectRatio="none"></svg><div class="lg"></div>');
  const MODES = [
    [1, 'AI thông minh', 'Củ sạc tự nhận biết thiết bị và chia công suất theo nhu cầu. Phù hợp dùng hằng ngày.'],
    [2, 'Hệ sinh thái', 'Ưu tiên thiết bị Apple khi chia công suất.'],
    [3, 'Một cổng', 'Dồn công suất cho một cổng, hợp khi cần sạc laptop nhanh.'],
    [4, 'Cân bằng', 'Chia công suất đều hơn khi cắm nhiều thiết bị.']];
  // Gộp phần giải thích vào ngay trong mục Chế độ sạc
  const modes = document.createElement('details');
  modes.id = 'modeCard';
  document.getElementById('scenes').after(modes);
  modes.innerHTML = '<summary>Chi tiết các chế độ</summary>' +
    MODES.map(m => `<p data-m="${m[0]}"><b>${m[1]}</b><br>${m[2]}</p>`).join('') +
    '<p><b>Tối đa khi chỉ cắm một cổng (theo thông số công bố)</b><br>C1, C2: 100 W · C3: 45 W · A: 18 W. Cắm nhiều cổng thì mỗi cổng nhận ít hơn.</p>';
  async function tick() {
    try {
      const s = await (await fetch('/api/state')).json();
      const d = s.devices.find(x => x.connected);
      if (d) {
        KEYS.forEach((k, i) => { hist[i].push(d.ports[k]?.power || 0); if (hist[i].length > N) hist[i].shift(); });
        const max = Math.max(10, ...hist.flat()) * 1.1;
        chart.querySelector('svg').innerHTML = hist.map((h, i) =>
          `<polyline fill="none" stroke="${COLORS[i]}" stroke-width="2" vector-effect="non-scaling-stroke" points="${h.map((v, j) => `${(N - h.length + j) * 10},${146 - v / max * 140}`).join(' ')}"/>`).join('');
        chart.querySelector('.hint').textContent = 'Đỉnh thang đo ' + max.toFixed(0) + ' W';
        chart.querySelector('.lg').innerHTML = KEYS.map((k, i) =>
          `<span style="color:${COLORS[i]}">● ${k.toUpperCase()} ${hist[i].at(-1).toFixed(1)} W</span>`).join('');
        modes.querySelectorAll('[data-m]').forEach(p => p.classList.toggle('on', +p.dataset.m === d.settings?.scene));
      }
    } catch (e) {}
    setTimeout(tick, 1000);
  }
  tick();
})();
document.getElementById('pageDash').insertBefore(document.getElementById('liveCard'), document.getElementById('ports'));
