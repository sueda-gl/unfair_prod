import state from './state.js';

// On-screen tool to recolour the tiles live (hue / saturation / brightness),
// driving state.tileFilter which renderer.drawTileSprite applies via ctx.filter.
// No regeneration — pure canvas filter, so you can try colours instantly.

export function initTileColorTool() {
  if (!state.tileFilter) state.tileFilter = { hue: 0, sat: 100, bright: 100 };
  const f = state.tileFilter;

  const wrap = document.createElement('div');
  wrap.id = 'tile-color-tool';
  wrap.style.cssText = `position:fixed; top:12px; left:50%; transform:translateX(-50%);
    z-index:9999; background:rgba(10,12,22,0.93); border:1px solid #2a3550; border-radius:9px;
    padding:9px 14px; font-family:'Courier New',monospace; color:#9fb6c9; font-size:11px;
    display:flex; gap:16px; align-items:center; box-shadow:0 6px 22px rgba(0,0,0,0.55);`;

  const title = document.createElement('div');
  title.textContent = 'TILE COLOR';
  title.style.cssText = 'color:#ffce6b; letter-spacing:1px; font-weight:bold;';
  wrap.appendChild(title);

  const mk = (label, min, max, key) => {
    const c = document.createElement('div');
    c.style.cssText = 'display:flex; flex-direction:column; gap:3px; width:128px;';
    const row = document.createElement('div');
    row.style.cssText = 'display:flex; justify-content:space-between;';
    const name = document.createElement('span'); name.textContent = label; name.style.color = '#7fd6c0';
    const val = document.createElement('span'); val.textContent = f[key]; val.style.color = '#cfe';
    row.appendChild(name); row.appendChild(val);
    const inp = document.createElement('input');
    inp.type = 'range'; inp.min = min; inp.max = max; inp.value = f[key];
    inp.style.cssText = 'width:100%; accent-color:#7fd6c0; cursor:pointer;';
    inp.oninput = () => { f[key] = +inp.value; val.textContent = inp.value; };
    inp.dataset.key = key;
    c.appendChild(row); c.appendChild(inp);
    return c;
  };

  wrap.appendChild(mk('Hue', -180, 180, 'hue'));
  wrap.appendChild(mk('Sat %', 0, 300, 'sat'));
  wrap.appendChild(mk('Bright %', 40, 200, 'bright'));

  const reset = document.createElement('button');
  reset.textContent = 'Reset';
  reset.style.cssText = `background:#1a2540; color:#9fb6c9; border:1px solid #2a3550; border-radius:5px;
    padding:6px 12px; cursor:pointer; font-family:inherit; font-size:11px;`;
  reset.onclick = () => {
    f.hue = 0; f.sat = 100; f.bright = 100;
    wrap.querySelectorAll('input').forEach((i) => {
      i.value = f[i.dataset.key];
      i.parentElement.querySelector('span:last-child').textContent = i.value;
    });
  };
  wrap.appendChild(reset);

  document.body.appendChild(wrap);
}
