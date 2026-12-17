// 夸克扫码登录 → 巡检凭证存入 KV（绑定名 PAN_KV，键 quark_cookie）
// 供「真解析自检」使用：巡检用部署者自己的夸克账号定期真解析一个固定测试分享。
// 普通访客解析不读这个 Cookie；未绑 KV / 未配 PATROL_KEY 的部署上本接口直接报未启用。
// 安全口径：首次绑定与重绑同门——必须带 x-patrol-key，或在站长设置窗口
// （owner_setup_until，巡检口令开启的 30 分钟）内操作。此前首次绑定无校验，
// 部署后站长自己绑定前有被陌生人抢绑巡检凭证的窗口。

const UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36';
const CLIENT_ID = '532';

// 常量时间比对（与 owner.js/patrol.js 同款 timingEq）：两侧先 SHA-256 摘要再逐字节 XOR 累加。
async function timingEq(a, b) {
  if (typeof a !== 'string' || typeof b !== 'string') return false;
  const enc = new TextEncoder();
  const [da, db] = await Promise.all([
    crypto.subtle.digest('SHA-256', enc.encode(a)),
    crypto.subtle.digest('SHA-256', enc.encode(b)),
  ]);
  const va = new Uint8Array(da);
  const vb = new Uint8Array(db);
  let d = 0;
  for (let i = 0; i < va.length; i++) d |= va[i] ^ vb[i];
  return d === 0;
}

// start 限流（照 video.js 口径，C-16）：同 IP 10 分钟最多 30 次发码；先读判超限，
// 超限直接拒、绝不写 KV；计数写只在放行路径发生。poll/status 不计数（poll 是高频轮询）。
const QR_RL_MAX = 30;
const QR_RL_WIN = 10 * 60 * 1000;
async function qrRlOver(kv, request) {
  const ip = request.headers.get('cf-connecting-ip') || 'unknown';
  const key = 'rl:qr:' + ip;
  let r = { n: 0, winStart: 0 };
  try { r = JSON.parse((await kv.get(key)) || '') || r; } catch {}
  const now = Date.now();
  if (!r.winStart || now - r.winStart > QR_RL_WIN) { r.n = 0; r.winStart = now; }
  if (r.n >= QR_RL_MAX) return true;
  r.n++;
  try { await kv.put(key, JSON.stringify(r), { expirationTtl: 24 * 3600 }); } catch {}
  return false;
}

// 带超时的 fetch（H4，与 qrlogin.js fetchT 同口径 25 秒）：上游挂起时掐断，避免巡检绑定请求无限等待。
async function fetchT(url, opts = {}, ms = 25000) {
  const c = new AbortController(); const t = setTimeout(() => c.abort(), ms);
  try { return await fetch(url, { ...opts, signal: c.signal }); } finally { clearTimeout(t); }
}

function json(data, status = 200) {
  return new Response(JSON.stringify(data), {
    status, headers: { 'content-type': 'application/json; charset=utf-8', 'cache-control': 'no-store' },
  });
}

class Jar {
  constructor() { this.map = new Map(); }
  absorb(resp) {
    let list = [];
    try { list = resp.headers.getSetCookie ? resp.headers.getSetCookie() : []; } catch (e) {}
    if (!list.length) {
      const sc = resp.headers.get('set-cookie');
      if (sc) list = sc.split(/,(?=[^;,= ]+=)/);
    }
    for (const s of list) {
      const main = s.split(';')[0];
      const i = main.indexOf('=');
      if (i > 0) this.map.set(main.slice(0, i).trim(), main.slice(i + 1).trim());
    }
  }
  str() { return [...this.map].map(([k, v]) => `${k}=${v}`).join('; '); }
}

async function enabled(env) {
  if (!env.PAN_KV || !env.PATROL_KEY) return null;
  return env.PAN_KV;
}

async function start(request, env) {
  const kv = await enabled(env);
  if (!kv) return json({ ok: false, error: '巡检未启用：需要先给项目绑定 KV（PAN_KV）并配置 PATROL_KEY 环境变量' });
  if (await qrRlOver(kv, request)) return json({ ok: false, error: '发码太频繁了，请 10 分钟后再试' }, 429);
  const existing = await kv.get('quark_cookie');
  const patrolOk = await timingEq(request.headers.get('x-patrol-key') || '', env.PATROL_KEY);
  if (existing && !patrolOk) {
    return json({ ok: false, error: '巡检凭证已绑定。如需重绑，请管理员带巡检口令操作' });
  }
  if (!existing && !patrolOk) {
    const until = Number((await kv.get('owner_setup_until')) || 0);
    if (!(until > Date.now())) {
      return json({ ok: false, error: '首次绑定需要先开启站长设置窗口（用巡检口令开 30 分钟，方法见 README「认领站长」），或带巡检口令操作，防止陌生人抢绑' }, 403);
    }
  }
  const requestId = crypto.randomUUID();
  const r = await fetchT(`https://uop.quark.cn/cas/ajax/getTokenForQrcodeLogin?client_id=${CLIENT_ID}&v=1.2&request_id=${encodeURIComponent(requestId)}`, {
    method: 'POST', headers: { 'User-Agent': UA, Referer: 'https://pan.quark.cn/' },
  });
  const data = await r.json().catch(() => null);
  const token = data && data.data && data.data.members && data.data.members.token;
  if (!token) return json({ ok: false, error: '夸克二维码令牌获取失败，上游可能改版' });
  // 会话按随机 session id 分槽（C-16）：并发/多标签页发码互不覆盖，poll 必须带 id 来查自己那槽。
  const id = crypto.randomUUID();
  await kv.put('qr_pending:' + id, JSON.stringify({ token, requestId }), { expirationTtl: 300 });
  return json({
    ok: true, id, token,
    // 二维码内容格式照 xiaoya-alist 久经验证的实现：ssb 必须为 weblogin 且要带 uc_biz_str，
    // 否则夸克 App 扫码后会直接报「登录请求已过期」（2026-11-07 站长实测踩坑）。
    qr: `https://su.quark.cn/4_eMHBJ?token=${encodeURIComponent(token)}&client_id=${CLIENT_ID}&ssb=weblogin&uc_param_str=&uc_biz_str=S%3Acustom%7COPT%3ASAREA%400%7COPT%3AIMMERSIVE%401%7COPT%3ABACK_BTN_STYLE%400`,
  });
}

async function poll(request, env) {
  const kv = await enabled(env);
  if (!kv) return json({ ok: false, error: '巡检未启用' });
  // poll 必须带 start 回的 session id（C-16）：没带 id 不再读任何全局槽，直接明确报错让前端重新发码。
  const id = new URL(request.url).searchParams.get('id') || '';
  if (!id) return json({ ok: false, state: 'error', error: '缺少会话 id，请重新生成二维码' });
  const pendingKey = 'qr_pending:' + id;
  const pendingRaw = await kv.get(pendingKey);
  if (!pendingRaw) return json({ ok: true, state: 'expired' });
  let token, requestId;
  try { ({ token, requestId } = JSON.parse(pendingRaw)); } catch { return json({ ok: true, state: 'expired' }); }
  if (!token) return json({ ok: true, state: 'expired' });
  const r = await fetchT(`https://uop.quark.cn/cas/ajax/getServiceTicketByQrcodeToken?client_id=${CLIENT_ID}&v=1.2&token=${encodeURIComponent(token)}&request_id=${encodeURIComponent(requestId)}`, {
    headers: { 'User-Agent': UA, Referer: 'https://pan.quark.cn/' },
  });
  const data = await r.json().catch(() => null);
  const text = JSON.stringify(data || {});
  const ticketM = text.match(/"service_ticket"\s*:\s*"([^"]+)"/);
  if (!ticketM) {
    // 上游状态码（xiaoya-alist 实现注）：50004001 等待扫码、50004002 无效或已过期
    if (/"status"\s*:\s*50004002/.test(text)) return json({ ok: true, state: 'expired' });
    const scanned = /"status"\s*:\s*(20000|50000|50004003)/.test(text) || /scan/i.test(text);
    return json({ ok: true, state: scanned ? 'scanned' : 'waiting' });
  }
  // 拿到 service ticket → 换登录 Cookie
  const jar = new Jar();
  const info = await fetchT(`https://pan.quark.cn/account/info?st=${encodeURIComponent(ticketM[1])}`, {
    headers: { 'User-Agent': UA }, redirect: 'follow',
  });
  jar.absorb(info);
  // 再访问一次网盘页补齐业务 Cookie
  const home = await fetchT('https://pan.quark.cn/', {
    headers: { 'User-Agent': UA, Cookie: jar.str() }, redirect: 'follow',
  });
  jar.absorb(home);
  const cookie = jar.str();
  if (!/__puus=/.test(cookie) && !/__pus=/.test(cookie)) {
    return json({ ok: false, state: 'error', error: '已扫码但没换到有效 Cookie（缺 __puus），请重试一次' });
  }
  // 验证 Cookie 能调业务接口
  const cfg = await fetchT('https://drive-pc.quark.cn/1/clouddrive/config?pr=ucpro&fr=pc', {
    headers: { 'User-Agent': UA, Cookie: cookie, Referer: 'https://pan.quark.cn/' },
  });
  const cfgData = await cfg.json().catch(() => null);
  if (!cfgData || cfgData.status !== 200) {
    return json({ ok: false, state: 'error', error: 'Cookie 验证未通过（config 接口未返回 200）' });
  }
  await kv.put('quark_cookie', cookie);
  await kv.delete(pendingKey);
  return json({ ok: true, state: 'done' });
}

export async function onRequest(context) {
  const { request, env } = context;
  const url = new URL(request.url);
  try {
    if (url.searchParams.get('action') === 'poll') return poll(request, env);
    if (url.searchParams.get('action') === 'status') {
      const kv = await enabled(env);
      if (!kv) return json({ ok: true, enabled: false });
      return json({ ok: true, enabled: true, bound: !!(await kv.get('quark_cookie')) });
    }
    return start(request, env);
  } catch (e) {
    return json({ ok: false, error: e.message || String(e) });
  }
}
