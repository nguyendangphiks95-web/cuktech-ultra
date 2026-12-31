(() => {
  // Chỉ đọc số phiên bản và cảnh báo; không ghi gì vào củ sạc
  const MIN = [2, 1, 2, 79];
  const box = document.createElement('section');
  box.className = 'card';
  box.style.borderColor = '#fbbf24';
  box.hidden = true;
  const vi = window.uiLang !== 'en';
  const fw = document.getElementById('infoFw');
  function check() {
    const m = fw.textContent.match(/(\d+)\.(\d+)\.(\d+)_(\d+)/);
    let old = false;
    if (m) for (let i = 0; i < 4; i++) {
      const d = Number(m[i + 1]) - MIN[i];
      if (d) { old = d < 0; break; }
    }
    box.hidden = !old;
    if (old) box.textContent = vi
      ? `⚠ Firmware ${m[0]} đã cũ. Hãy ngắt kết nối ở đây rồi cập nhật lên 2.1.2_0079 bằng Mi Home.`
      : `⚠ Firmware ${m[0]} is outdated. Disconnect here, then update to 2.1.2_0079 in Mi Home.`;
  }
  document.getElementById('pageDash').prepend(box);
  new MutationObserver(check).observe(fw, { childList: true, characterData: true, subtree: true });
  check();
})();
