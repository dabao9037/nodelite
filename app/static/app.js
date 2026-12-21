const $ = selector => document.querySelector(selector);
const baseUrl = new URL('./', document.baseURI);
const appUrl = path => new URL(String(path).replace(/^\/+/, ''), baseUrl).toString();
let nodes = [];
let telemetryTimer;

const esc = value => String(value).replace(/[&<>"']/g, character => ({
  '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
})[character]);

async function api(path, options = {}) {
  const response = await fetch(appUrl(path), {
    ...options,
    headers: {'Content-Type': 'application/json', ...(options.headers || {})}
  });
  if (response.status === 204) return null;
  const data = await response.json().catch(() => ({detail: '请求失败'}));
  if (!response.ok) throw Error(data.detail || '请求失败');
  return data;
}

function protocolLabel(protocol) {
  if (protocol === 'socks') return 'SOCKS';
  if (protocol === 'shadowsocks') return 'SHADOWSOCKS';
  if (protocol === 'tsubasa') return 'TSUBASA + REALITY';
  return 'VLESS REALITY';
}

function bytes(value, rate = false) {
  const number = Math.max(0, Number(value) || 0);
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let index = 0;
  let current = number;
  while (current >= 1024 && index < units.length - 1) { current /= 1024; index += 1; }
  const precision = current >= 100 || index === 0 ? 0 : current >= 10 ? 1 : 2;
  return `${current.toFixed(precision)} ${units[index]}${rate ? '/s' : ''}`;
}

function expiryText(node) {
  if (!node.expires_at) return '永不过期';
  if (node.expired) return '已到期';
  const seconds = Math.max(0, node.remaining_seconds || 0);
  const days = Math.floor(seconds / 86400);
  const hours = Math.floor((seconds % 86400) / 3600);
  if (days) return `${days}天 ${hours}小时后到期`;
  const minutes = Math.max(1, Math.floor(seconds / 60));
  return `${hours}小时 ${minutes % 60}分钟后到期`;
}

function statusLabel(node) {
  if (node.expired) return 'EXPIRED';
  if (node.traffic_exceeded) return '流量超限';
  return node.enabled ? 'ACTIVE' : 'DISABLED';
}

function trafficLimitText(node) {
  if (!node.traffic_limit_bytes) return '不限流量';
  return `${bytes(node.traffic_used_bytes)} / ${bytes(node.traffic_limit_bytes)}`;
}

// The subscription URL is built from the URL the admin is using right now
// (scheme, host, port and random access path), so it always matches the panel.
const subUrl = node => appUrl(node.sub_path);
// Bump the query whenever the client-facing address changes so the browser
// re-fetches the QR instead of showing a cached image.
const qrStamp = node => `${node.port || ''}-${node.advertised_port || ''}-${node.advertised_host || ''}`;
const subQrUrl = node => `${appUrl(node.sub_qr)}?base=${encodeURIComponent(baseUrl.toString())}&v=${encodeURIComponent(qrStamp(node))}`;
const qrViews = new Map();

function qrPanel(node) {
  const view = qrViews.get(node.id) || 'node';
  const sub = view === 'sub';
  const src = sub ? subQrUrl(node) : `${appUrl(node.qr)}?v=${encodeURIComponent(qrStamp(node))}`;
  const alt = `${node.name} ${sub ? '订阅二维码' : '节点二维码'}`;
  return `
      <div class="qr-box">
        <div class="qr-tabs" role="group" aria-label="${esc(node.name)} 二维码类型">
          <button type="button" data-qr-view="node" data-qr-node="${node.id}" aria-pressed="${!sub}">节点二维码</button>
          <button type="button" data-qr-view="sub" data-qr-node="${node.id}" aria-pressed="${sub}">订阅二维码</button>
        </div>
        <a class="qr-link" href="${esc(src)}" target="_blank" rel="noopener" title="打开原始${sub ? '订阅' : '节点'}二维码"><img class="qr" src="${esc(src)}" alt="${esc(alt)}" loading="lazy"></a>
      </div>`;
}

function render() {
  $('#empty').hidden = nodes.length > 0;
  $('#list').innerHTML = nodes.map(node => `
    <article class="node-card ${node.enabled ? '' : 'disabled'} ${node.expired ? 'expired' : ''} ${node.traffic_exceeded ? 'traffic-exceeded' : ''}" data-node-id="${node.id}">
      <div class="node-head">
        <div><h3>${esc(node.name)}</h3><span class="tag">${protocolLabel(node.protocol)}</span></div>
        <span class="status status-${esc(node.status)}">${statusLabel(node)}</span>
      </div>
      <div class="node-meta">
        <div class="port"><strong>${node.port}</strong><small>PORT</small></div>
        <div><strong data-device-value>${node.active_devices}</strong><small>设备 / ${node.max_devices || '不限'}</small></div>
        <div><strong data-expiry-value>${esc(expiryText(node))}</strong><small>有效期</small></div>
      </div>
      <div class="metrics">
        <div><span>↑ 入站累计</span><strong data-uplink-total>${bytes(node.traffic_uplink)}</strong><small data-uplink-rate>${bytes(node.uplink_rate, true)}</small></div>
        <div><span>↓ 出站累计</span><strong data-downlink-total>${bytes(node.traffic_downlink)}</strong><small data-downlink-rate>${bytes(node.downlink_rate, true)}</small></div>
      </div>
      <div class="traffic-limit">
        <div><span>上传 + 下载流量</span><strong data-traffic-limit-text>${trafficLimitText(node)}</strong><small data-traffic-percent>${node.traffic_limit_bytes ? `${node.traffic_percent.toFixed(2)}%` : '未设置上限'}</small></div>
        <progress class="traffic-progress" data-traffic-progress max="100" value="${Math.min(100, node.traffic_percent || 0)}" ${node.traffic_limit_bytes ? '' : 'hidden'}></progress>
      </div>
      <div class="link"><input readonly aria-label="${esc(node.name)} 分享链接" value="${esc(node.link)}"><button type="button" data-copy="${esc(node.link)}">复制</button></div>
${node.protocol === 'tsubasa' && node.tsubasa ? `
      <details class="advanced">
        <summary>Tsubasa 客户端配置（先连隧道，再用上面的节点链接）</summary>
        <pre class="tsubasa-snippet">${esc(node.tsubasa.yamabiko)}</pre>
        <button type="button" data-copy="${esc(node.tsubasa.yamabiko)}">复制 yamabiko 配置</button>
        <small>隧道地址 ${esc(node.tsubasa.tun_ip)} · 网关 ${esc(node.tsubasa.server)}:${node.tsubasa.listen_port}（UDP 15300-15307）</small>
      </details>` : ''}
      <div class="sub">
        <label class="sub-label" for="sub-${node.id}">订阅链接</label>
        <div class="link"><input id="sub-${node.id}" readonly value="${esc(subUrl(node))}" aria-describedby="sub-hint-${node.id}"><button type="button" data-copy="${esc(subUrl(node))}" aria-label="复制 ${esc(node.name)} 订阅链接">复制</button></div>
        <small id="sub-hint-${node.id}" class="sub-hint">Clash/Mihomo/Stash 用订阅链接；v2rayN/NekoBox/Shadowrocket/Hiddify 两种都能用。${location.protocol === 'https:' ? '' : '<strong>当前为 HTTP，订阅链接等同密码，请勿外泄；泄露后点“重置订阅”。</strong>'}</small>
      </div>
${qrPanel(node)}
      <div class="actions"><button type="button" data-edit="${node.id}">编辑</button><button type="button" data-toggle="${node.id}" ${node.expired || node.traffic_exceeded ? `disabled title="${node.expired ? '请先编辑有效期' : '请先提高/清除上限或重置流量'}"` : ''}>${node.enabled ? '停用' : '启用'}</button><button type="button" data-traffic-reset="${node.id}">重置流量</button><button type="button" data-sub-regenerate="${node.id}" title="生成新订阅链接，旧链接立即失效">重置订阅</button><button type="button" data-delete="${node.id}">删除</button></div>
    </article>
  `).join('');
}

async function loadServerIps() {
  const body = await api('api/server-ips');
  const list = $('#egressIpOptions');
  list.replaceChildren(...body.ips.map(ip => {
    const option = document.createElement('option');
    option.value = ip;
    return option;
  }));
}

async function load() {
  nodes = await api('api/nodes');
  render();
}

async function refreshTelemetry() {
  const values = await api('api/nodes/telemetry');
  const byId = new Map(values.map(item => [item.id, item]));
  let structuralChange = false;
  nodes = nodes.map(node => {
    const next = byId.get(node.id);
    if (!next) return node;
    if (node.status !== next.status || node.enabled !== (next.status === 'active') || node.expired !== next.expired || node.traffic_exceeded !== next.traffic_exceeded) structuralChange = true;
    return {...node, ...next, enabled: next.status === 'active'};
  });
  if (structuralChange) { render(); return; }
  nodes.forEach(node => {
    const card = document.querySelector(`[data-node-id="${node.id}"]`);
    if (!card) return;
    card.querySelector('[data-uplink-total]').textContent = bytes(node.traffic_uplink);
    card.querySelector('[data-downlink-total]').textContent = bytes(node.traffic_downlink);
    card.querySelector('[data-uplink-rate]').textContent = bytes(node.uplink_rate, true);
    card.querySelector('[data-downlink-rate]').textContent = bytes(node.downlink_rate, true);
    card.querySelector('[data-device-value]').textContent = node.active_devices;
    card.querySelector('[data-expiry-value]').textContent = expiryText(node);
    card.querySelector('[data-traffic-limit-text]').textContent = trafficLimitText(node);
    card.querySelector('[data-traffic-percent]').textContent = node.traffic_limit_bytes ? `${node.traffic_percent.toFixed(2)}%` : '未设置上限';
    const progress = card.querySelector('[data-traffic-progress]');
    progress.hidden = !node.traffic_limit_bytes;
    progress.value = Math.min(100, node.traffic_percent || 0);
  });
}

async function copyText(value) {
  if (navigator.clipboard && window.isSecureContext) {
    await navigator.clipboard.writeText(value);
    return;
  }
  const input = document.createElement('textarea');
  input.value = value;
  input.setAttribute('readonly', '');
  input.style.position = 'fixed';
  input.style.left = '-9999px';
  input.style.top = '0';
  document.body.appendChild(input);
  input.focus();
  input.select();
  input.setSelectionRange(0, input.value.length);
  const copied = document.execCommand('copy');
  input.remove();
  if (!copied) throw Error('复制失败，请手动复制链接');
}

function showError(error) {
  $('#error').textContent = error.message || String(error);
  $('#error').hidden = false;
}

function bindExpiration(modeSelector, dateField, daysField) {
  const update = () => {
    const mode = $(modeSelector).value;
    $(dateField).hidden = mode !== 'date';
    $(daysField).hidden = mode !== 'days';
  };
  $(modeSelector).addEventListener('change', update);
  update();
}

function expirationPayload(prefix = '') {
  const cap = value => prefix ? value.charAt(0).toUpperCase() + value.slice(1) : value;
  const mode = $(`#${prefix}${cap('expirationMode')}`).value;
  const payload = {expiration_mode: mode};
  if (mode === 'date') {
    const value = $(`#${prefix}${cap('expiresAt')}`).value;
    if (!value) throw Error('请选择到期日期');
    payload.expires_at = new Date(value).toISOString();
  } else if (mode === 'days') {
    payload.expires_in_days = Number($(`#${prefix}${cap('expiresInDays')}`).value);
  }
  return payload;
}

function localDateTime(epoch) {
  if (!epoch) return '';
  const date = new Date(epoch * 1000);
  const shifted = new Date(date.getTime() - date.getTimezoneOffset() * 60000);
  return shifted.toISOString().slice(0, 16);
}

const REALITY_PRESETS = new Set([
  'www.debian.org', 'www.postgresql.org',
  'www.skao.int', 'www.sciencemuseum.org.uk',
  'www.4gamer.net', 'www.famitsu.com',
  'www.a-star.edu.sg', 'www.visitsingapore.com',
  'www.fraunhofer.de', 'www.gog.com',
  'www.hkstp.org', 'www.discoverhongkong.com',
  'www.visitdubai.com', 'www.dm.gov.ae'
]);

function updateShadowsocksMethod() {
  const method = $('#ssMethod').value;
  const keyBytes = {
    '2022-blake3-aes-128-gcm': 16,
    '2022-blake3-aes-256-gcm': 32
  }[method];
  if (keyBytes) {
    $('#ssMethodHelp').textContent = `SS-2022 需要 Base64 编码、解码后恰好 ${keyBytes} 字节的密钥。`;
    $('#ssPassword').placeholder = `留空自动生成 ${keyBytes} 字节 Base64 密钥`;
  } else {
    $('#ssMethodHelp').textContent = '传统 AEAD 可使用普通密码；留空时自动生成随机强密码。';
    $('#ssPassword').placeholder = '留空自动生成随机强密码';
  }
}

const REALITY_TARGET_GROUPS = [
  {
    label: "美国 · 开源软件基础设施",
    targets: [
      { name: "Debian", host: "www.debian.org" },
      { name: "PostgreSQL", host: "www.postgresql.org" },
    ]
  },
  {
    label: "英国 · 科研设施 / 高校",
    targets: [
      { name: "SKAO", host: "www.skao.int" },
      { name: "Imperial College London", host: "www.imperial.ac.uk" },
    ]
  },
  {
    label: "日本 · 二次元 / 游戏媒体",
    targets: [
      { name: "4Gamer", host: "www.4gamer.net" },
      { name: "Famitsu", host: "www.famitsu.com" },
    ]
  },
  {
    label: "东南亚 · 科研机构 / 旅游资讯",
    targets: [
      { name: "A*STAR", host: "www.a-star.edu.sg" },
      { name: "Visit Singapore", host: "www.visitsingapore.com" },
    ]
  },
  {
    label: "欧洲 · 科研 / 游戏平台",
    targets: [
      { name: "Fraunhofer", host: "www.fraunhofer.de" },
      { name: "GOG", host: "www.gog.com" },
    ]
  },
  {
    label: "香港 · 科创园区 / 公共服务",
    targets: [
      { name: "HKSTP", host: "www.hkstp.org" },
      { name: "Hong Kong Observatory", host: "www.hko.gov.hk" },
    ]
  },
  {
    label: "迪拜 · 旅游资讯 / 政务服务",
    targets: [
      { name: "Visit Dubai", host: "www.visitdubai.com" },
      { name: "Dubai Municipality", host: "www.dm.gov.ae" },
    ]
  },
];

// 列表内嵌在代码里：不读文件、不调接口，装到哪台都不可能"拉不到"。
// main.py 的 REALITY_TARGET_GROUPS 是同一份数据，改一处必须同步另一处（verify 脚本会比对）。
function renderRealityPresets() {
  const sel = $('#realityPreset');
  if (!sel) return;
  const custom = sel.querySelector('option[value="custom"]');
  sel.querySelectorAll('optgroup').forEach(node => node.remove());
  REALITY_TARGET_GROUPS.forEach(g => {
    const og = document.createElement('optgroup');
    og.label = g.label;
    (g.targets || []).forEach(t => {
      const o = document.createElement('option');
      o.value = t.host;
      o.textContent = t.name + ' · ' + String(g.label).split(' · ')[0];
      og.appendChild(o);
    });
    sel.insertBefore(og, custom);
  });
  const first = sel.querySelector('optgroup option');
  if (first) sel.value = first.value;
  updateRealityPreset();
}

function loadRealityTargets() {
  renderRealityPresets();
}

function updateRealityPreset() {
  const value = $('#realityPreset').value;
  const custom = value === 'custom';
  document.querySelectorAll('.reality-custom-field').forEach(item => {
    item.dataset.customVisible = custom ? '1' : '0';
    item.hidden = !custom || !['vless', 'tsubasa'].includes($('#protocol').value);
  });
  if (!custom) {
    $('#serverName').value = value;
    $('#destination').value = `${value}:443`;
  }
}

document.querySelectorAll('.protocol').forEach(button => {
  button.addEventListener('click', () => {
    document.querySelectorAll('.protocol').forEach(item => item.classList.remove('active'));
    button.classList.add('active');
    const protocol = button.dataset.proto;
    $('#protocol').value = protocol;
    document.querySelectorAll('.socks-field').forEach(item => item.hidden = protocol !== 'socks');
    document.querySelectorAll('.ss-field').forEach(item => item.hidden = protocol !== 'shadowsocks');
    document.querySelectorAll('.tsubasa-field').forEach(item => item.hidden = protocol !== 'tsubasa');
    document.querySelectorAll('.vless-field').forEach(item => item.hidden = protocol !== 'vless' && protocol !== 'tsubasa');
    if (protocol === 'vless' || protocol === 'tsubasa') updateRealityPreset();
    else document.querySelectorAll('.reality-custom-field').forEach(item => item.hidden = true);
  });
});

$('#ssMethod').addEventListener('change', updateShadowsocksMethod);
$('#realityPreset').addEventListener('change', updateRealityPreset);
$('#serverName').addEventListener('input', () => {
  if ($('#realityPreset').value === 'custom' && !$('#destination').dataset.touched) {
    $('#destination').value = $('#serverName').value ? `${$('#serverName').value}:443` : '';
  }
});
$('#destination').addEventListener('input', () => { $('#destination').dataset.touched = '1'; });

bindExpiration('#expirationMode', '#expirationDateField', '#expirationDaysField');
bindExpiration('#editExpirationMode', '#editExpirationDateField', '#editExpirationDaysField');
updateShadowsocksMethod();
updateRealityPreset();
loadRealityTargets();

$('#createForm').addEventListener('submit', async event => {
  event.preventDefault();
  $('#error').hidden = true;
  try {
    const protocol = $('#protocol').value;
    const body = {
      name: $('#name').value, protocol,
      port: $('#port').value ? Number($('#port').value) : null,
      advertised_host: $('#advertisedHost').value.trim() || null,
      max_devices: $('#maxDevices').value ? Number($('#maxDevices').value) : null,
      traffic_limit_mb: $('#trafficLimitMb').value ? Number($('#trafficLimitMb').value) : null,
      ...expirationPayload()
    };
    if (protocol === 'socks') {
      body.username = $('#username').value || null;
      body.password = $('#password').value || null;
    } else if (protocol === 'shadowsocks') {
      body.method = $('#ssMethod').value;
      body.password = $('#ssPassword').value || null;
    } else if (protocol === 'tsubasa') {
      body.password = $('#tsubasaPassword').value || null;
      body.server_name = $('#serverName').value;
      body.destination = $('#destination').value;
    } else {
      body.server_name = $('#serverName').value;
      body.destination = $('#destination').value;
    }
    await api('api/nodes', {method: 'POST', body: JSON.stringify(body)});
    event.target.reset();
    delete $('#destination').dataset.touched;
    $('#protocol').value = protocol;
    $('#expirationMode').dispatchEvent(new Event('change'));
    updateShadowsocksMethod();
    updateRealityPreset();
    await load();
  } catch (error) { showError(error); }
});

$('#list').addEventListener('click', async event => {
  const copy = event.target.closest('[data-copy]');
  const edit = event.target.closest('[data-edit]');
  const toggle = event.target.closest('[data-toggle]');
  const reset = event.target.closest('[data-traffic-reset]');
  const remove = event.target.closest('[data-delete]');
  const qrView = event.target.closest('[data-qr-view]');
  const regenerate = event.target.closest('[data-sub-regenerate]');
  try {
    if (qrView) {
      const id = Number(qrView.dataset.qrNode);
      const node = nodes.find(item => item.id === id);
      const card = qrView.closest('[data-node-id]');
      qrViews.set(id, qrView.dataset.qrView);
      card.querySelector('.qr-box').outerHTML = qrPanel(node);
      card.querySelector(`[data-qr-view="${qrView.dataset.qrView}"]`).focus();
    } else if (regenerate && confirm('确定重置订阅链接吗？旧订阅链接会立即失效，已导入旧链接的客户端需要重新导入。')) {
      const id = regenerate.dataset.subRegenerate;
      await api(`api/nodes/${id}/sub/regenerate`, {method: 'POST'});
      await load();
      document.querySelector(`[data-sub-regenerate="${id}"]`)?.focus();
    } else if (copy) {
      await copyText(copy.dataset.copy);
      copy.textContent = '已复制';
      setTimeout(() => copy.textContent = '复制', 1000);
    } else if (edit) {
      const node = nodes.find(item => item.id === Number(edit.dataset.edit));
      $('#editId').value = node.id;
      $('#editName').value = node.name;
      $('#editAdvertisedHost').value = node.advertised_host || '';
      $('#editEgressIp').value = node.egress_ip || '';
      $('#editAdvertisedPort').value = node.advertised_port || '';
      $('#editMaxDevices').value = node.max_devices || '';
      $('#editTrafficLimitMb').value = node.traffic_limit_mb || '';
      $('#editExpirationMode').value = node.expires_at ? 'date' : 'never';
      $('#editExpiresAt').value = localDateTime(node.expires_at);
      $('#editExpirationMode').dispatchEvent(new Event('change'));
      $('#editDialog').showModal();
    } else if (toggle) {
      await api(`api/nodes/${toggle.dataset.toggle}/toggle`, {method: 'POST'});
      await load();
    } else if (reset && confirm('确定将该节点已用流量归零吗？节点未到期时会自动启用并立即应用配置。')) {
      await api(`api/nodes/${reset.dataset.trafficReset}/traffic/reset`, {method: 'POST'});
      await load();
    } else if (remove && confirm('确定删除这个节点吗？')) {
      await api(`api/nodes/${remove.dataset.delete}`, {method: 'DELETE'});
      await load();
    }
  } catch (error) { showError(error); }
});

$('#editCancel').addEventListener('click', () => $('#editDialog').close());
$('#editForm').addEventListener('submit', async event => {
  event.preventDefault();
  try {
    const body = {
      name: $('#editName').value,
      advertised_host: $('#editAdvertisedHost').value.trim() || null,
      egress_ip: $('#editEgressIp').value.trim() || null,
      advertised_port: $('#editAdvertisedPort').value ? Number($('#editAdvertisedPort').value) : null,
      max_devices: $('#editMaxDevices').value ? Number($('#editMaxDevices').value) : null,
      traffic_limit_mb: $('#editTrafficLimitMb').value ? Number($('#editTrafficLimitMb').value) : null,
      ...expirationPayload('edit')
    };
    await api(`api/nodes/${$('#editId').value}`, {method: 'PUT', body: JSON.stringify(body)});
    $('#editDialog').close();
    await load();
  } catch (error) { showError(error); }
});

$('#refresh').addEventListener('click', () => load().catch(showError));
async function loadMeta() {
  try {
    const meta = await api('api/meta');
    if (meta && meta.version) $('#version').textContent = meta.version;
  } catch (error) { /* version is decorative; keep the panel usable */ }
}
loadMeta().catch(() => {});
loadServerIps().catch(() => {});
load().then(() => {
  telemetryTimer = setInterval(() => refreshTelemetry().catch(showError), 2000);
}).catch(showError);
window.addEventListener('beforeunload', () => clearInterval(telemetryTimer));
