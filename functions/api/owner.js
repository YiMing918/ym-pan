// 站长保险箱：站长口令 + 凭证保险箱（存站长自己的 Cloudflare KV: PAN_KV）
// 用途：站长把各家凭证存进保险箱一次，之后在任何设备上只输口令即可免填解析（用的仍是站长自己的账号）。
// 安全边界：
//  - 口令只存 PBKDF2-SHA256 哈希（owner_hash，v3 格式 10 万轮），原文不落盘。
//  - 设置/重置口令只能在「设置窗口」内：窗口由巡检口令（PATROL_KEY，仅助理侧持有）开启 30 分钟，防止陌生人抢设。
//  - 重置口令会清空保险箱内全部凭证（防旧口令泄露连带）。
//  - 保险箱读写都要验口令；解析接口（parse.js）在请求带 x-owner-pass 且验过时才用保险箱兜底。
//  - 夸克特殊：未单独存保险箱时，兜底用扫码绑定存下的巡检 Cookie（KV quark_cookie，本就是站长本人的）。

const VAULT_KEYS = {
  baidu: ['bduss', 'stoken'],
  aliyun: ['aliAuth', 'aliRefresh'],
  quark: ['quarkCookie'],
  uc: ['ucCookie'],
  cmcc: ['cmccAuth'],
  ctyun: ['ctCookie'],
  feijipan: ['fjToken'],
  pan123: ['p123Token'],
  xunlei: ['xlAuth', 'xlRefresh', 'xlCaptchaSign', 'xlCaptchaTs', 'xlUserId', 'xlDeviceId'],
  guangya: ['gyToken', 'gyRefresh'],
};

function json(obj, status = 200) {
  return new Response(JSON.stringify(obj), {
    status,
    headers: { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store' },
  });
}
// fail 默认 400（M6）：业务失败不再一律回 200，前端只读 body 的 ok 字段、不看状态码，改码不影响页面。
const fail = (msg, status = 400) => json({ ok: false, error: msg }, status);

export async function sha256hex(s) {
  const b = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(String(s)));
  return [...new Uint8Array(b)].map(x => x.toString(16).padStart(2, '0')).join('');
}

async function setupOpen(kv) {
  const until = Number((await kv.get('owner_setup_until')) || 0);
  return until > Date.now();
}

// 常量时间比对：先对两侧各做 SHA-256 摘要（摘要恒为 32 字节，消除长度差与
// 逐字符短路带来的时序侧信道），再逐字节 XOR 累加比较，全程不提前退出。
// 仅用 Web Crypto（crypto.subtle），兼容 Cloudflare Workers，无 Node 专有 API。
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

// 口令哈希：现行格式 v3$<轮数>$<salt hex>$<PBKDF2-SHA256 hex>。
// 10 万轮是 Cloudflare Workers WebCrypto PBKDF2 的硬顶（与 ym-nav/ym-blog 同口径）；
// 此前 v2 只是加盐单轮 SHA-256，KV 泄露后可被快速离线爆破。旧格式
// v2$<salt>$<sha256(salt+':'+pass)> 与纯 SHA-256（64 位十六进制）保持可验，
// 验过即懒升级到 v3（passOkInfo 返回 upgrade，调用方在成功路径落盘）。
// parse.js 的保险箱兜底验口令与这里完全同口径，改格式必须两处一起改。
const PBKDF2_ITER = 100000;
async function pbkdf2hex(pass, saltHex, iter) {
  const salt = new Uint8Array(saltHex.match(/../g).map(x => parseInt(x, 16)));
  const key = await crypto.subtle.importKey('raw', new TextEncoder().encode(pass), 'PBKDF2', false, ['deriveBits']);
  const bits = await crypto.subtle.deriveBits({ name: 'PBKDF2', hash: 'SHA-256', salt, iterations: iter }, key, 256);
  return [...new Uint8Array(bits)].map(x => x.toString(16).padStart(2, '0')).join('');
}
async function hashPass(pass) {
  const salt = [...crypto.getRandomValues(new Uint8Array(16))].map(x => x.toString(16).padStart(2, '0')).join('');
  return 'v3$' + PBKDF2_ITER + '$' + salt + '$' + (await pbkdf2hex(pass, salt, PBKDF2_ITER));
}
async function passOkInfo(kv, pass) {
  if (!pass) return { ok: false, upgrade: null };
  const h = await kv.get('owner_hash');
  if (!h) return { ok: false, upgrade: null };
  if (h.startsWith('v3$')) {
    const parts = h.split('$');
    // 轮数夹取：存量只由本代码以 PBKDF2_ITER 生成，超出 [10000, 100000]
    // 只可能是坏数据/篡改（>10 万 Workers 直接抛错，超大值等于登录 DoS）。
    const iter = Number(parts[1]);
    if (parts.length !== 4 || !Number.isInteger(iter) || iter < 10000 || iter > PBKDF2_ITER || !/^[0-9a-f]+$/i.test(parts[2] || '') || parts[2].length % 2) {
      return { ok: false, upgrade: null };
    }
    const ok = await timingEq(await pbkdf2hex(pass, parts[2], iter), parts[3] || '');
    return { ok, upgrade: ok && iter < PBKDF2_ITER ? await hashPass(pass) : null };
  }
  if (h.startsWith('v2$')) {
    const salt = h.slice(3, h.indexOf('$', 3));
    const ok = await timingEq(await sha256hex(salt + ':' + pass), h.slice(3 + salt.length + 1));
    return { ok, upgrade: ok ? await hashPass(pass) : null };
  }
  const ok = await timingEq(await sha256hex(pass), h);
  return { ok, upgrade: ok ? await hashPass(pass) : null };
}
async function passOk(kv, pass) { return (await passOkInfo(kv, pass)).ok; }
// 验口令失败限流：同来源 IP 在 KV 里计数，15 分钟内失败 >=10 次锁定 15 分钟（成功一次清零）
async function rlCheck(kv, request) {
  const ip = request.headers.get('cf-connecting-ip') || 'unknown';
  const raw = await kv.get('rl:owner:' + ip);
  if (!raw) return { locked: false, ip };
  try { const r = JSON.parse(raw); if (r.lockUntil && r.lockUntil > Date.now()) return { locked: true, ip }; } catch {}
  return { locked: false, ip };
}
async function rlFail(kv, request, ip) {
  const key = 'rl:owner:' + ip;
  let r = { fails: 0, winStart: 0, lockUntil: 0 };
  try { r = JSON.parse((await kv.get(key)) || '') || r; } catch {}
  const now = Date.now();
  // 已在锁定期内就不再计数、不再写 KV（C-15：计数写只发生在放行/失败计数路径，
  // 被拦期间反复写只会白烧 KV 写额度并顺延锁；调用方在锁定状态本就先拒，这里再兜一层）。
  if (r.lockUntil && r.lockUntil > now) return;
  if (!r.winStart || now - r.winStart > 15 * 60 * 1000) { r.fails = 0; r.winStart = now; r.lockUntil = 0; }
  r.fails++;
  if (r.fails >= 10) r.lockUntil = now + 15 * 60 * 1000;
  await kv.put(key, JSON.stringify(r), { expirationTtl: 2 * 24 * 3600 });
}
async function rlClear(kv, ip) { await kv.delete('rl:owner:' + ip); }

function genRecovery() {
  const abc = 'ABCDEFGHJKMNPQRSTUVWXYZ23456789';
  const buf = new Uint8Array(16);
  crypto.getRandomValues(buf);
  const chars = [...buf].map(b => abc[b % abc.length]).join('');
  return chars.replace(/(.{4})(?=.)/g, '$1-');
}

export async function onRequest(context) {
  const { request, env } = context;
  const kv = env.PAN_KV;
  if (!kv) return fail('KV 未绑定（PAN_KV）', 500);
  let body = {};
  if (request.method === 'POST') {
    try { body = await request.json(); } catch { return fail('请求体不是 JSON'); }
  }
  const action = body.action || new URL(request.url).searchParams.get('action') || 'status';

  if (action === 'open-setup') {
    if (!env.PATROL_KEY || !(await timingEq(request.headers.get('x-patrol-key') || '', env.PATROL_KEY))) return fail('无权开启设置窗口', 403);
    const until = Date.now() + 30 * 60 * 1000;
    await kv.put('owner_setup_until', String(until));
    return json({ ok: true, setupUntil: new Date(until).toISOString() });
  }

  // 保险箱清单（验口令成功后才回，C-41）：哪些家存了凭证、夸克巡检是否绑定，
  // 未解锁时都是不该免鉴权外泄的信息，status 不再带。
  async function vaultInfo() {
    const vaulted = [];
    for (const d of Object.keys(VAULT_KEYS)) {
      if (await kv.get('vault_' + d)) vaulted.push(d);
    }
    return {
      hasRecovery: !!(await kv.get('owner_recovery_hash')),
      vaulted,
      quarkBound: !!(await kv.get('quark_cookie')),
    };
  }

  if (action === 'status') {
    // 免鉴权状态只回开机必需的最小集：有没有口令、设置窗口开没开。
    return json({
      ok: true,
      hasPass: !!(await kv.get('owner_hash')),
      setupOpen: await setupOpen(kv),
    });
  }

  if (action === 'setpass') {
    // 授权路径：① 30 分钟设置窗口（巡检口令开启）② 有效的恢复码
    // ③ 从未设过口令（首次认领，含在 Cloudflare 后台删键后的终极重置）——
    // v1.9.2 起加门：部署配了 PATROL_KEY 时，首次认领必须带对 x-patrol-key
    // （与 open-setup 同一把钥匙，部署者/助理侧持有），陌生人再也不能抢先认领；
    // 未配 PATROL_KEY 的零配置部署无钥匙可验，维持先到先得（属部署选择，文档已注明）。
    // 另外 setpass 与其它验口令动作共用同一套失败限流（此前 setpass 分支无限流，
    // 恢复码可被无限试）。
    const rl0 = await rlCheck(kv, request);
    if (rl0.locked) return fail('尝试过于频繁，请 15 分钟后再试', 429);
    const had = !!(await kv.get('owner_hash'));
    const recHash = await kv.get('owner_recovery_hash');
    const recOk = !!(body.recovery && recHash && (await timingEq(await sha256hex(String(body.recovery).replace(/[\s-]/g, '').toUpperCase()), recHash)));
    const winOpen = await setupOpen(kv);
    let firstClaimOk = true;
    if (!had && !recOk && !winOpen && env.PATROL_KEY) {
      firstClaimOk = await timingEq(request.headers.get('x-patrol-key') || '', env.PATROL_KEY);
    }
    if (!winOpen && !recOk && (!firstClaimOk || had)) {
      await rlFail(kv, request, rl0.ip);
      if (!had && !firstClaimOk) return fail('首次认领需要巡检口令（请求头 x-patrol-key），防止陌生人抢设。部署者可用巡检口令认领，或先开启设置窗口。');
      return fail('设置窗口未开启，且恢复码不正确。可用恢复码重置，或让助理开启 30 分钟设置窗口。');
    }
    const p = String(body.pass || '');
    if (p.length < 6) return fail('口令至少 6 位');
    await rlClear(kv, rl0.ip);
    await kv.put('owner_hash', await hashPass(p));
    await kv.delete('owner_setup_until');
    if (had) { // 重置口令：清空保险箱凭证，防旧口令泄露连带
      for (const d of Object.keys(VAULT_KEYS)) await kv.delete('vault_' + d);
    }
    // 每次设/重置口令都签发一串新恢复码，只在本次响应里明文出现一次
    const recovery = genRecovery();
    await kv.put('owner_recovery_hash', await sha256hex(recovery.replace(/-/g, '')));
    return json({ ok: true, reset: had, recovery });
  }

  // 未知动作在验口令之前就拒：此前任何垃圾 action 也会触发整套口令校验
  // （含限流 KV 读写），等于给探测者白送校验预言机 + 白烧 KV 写配额。
  if (!['verify', 'regen-recovery', 'changepass', 'vault', 'unvault'].includes(action)) {
    return fail('未知动作');
  }

  // 以下动作都要验口令（带失败限流；验过后把旧哈希无感升级为 v3 PBKDF2 格式）
  const pass = String(body.pass || request.headers.get('x-owner-pass') || '');
  const rl = await rlCheck(kv, request);
  if (rl.locked) return fail('口令尝试过于频繁，请 15 分钟后再试', 429);
  const chk = await passOkInfo(kv, pass);
  if (!chk.ok) { await rlFail(kv, request, rl.ip); return fail('口令不正确', 403); }
  await rlClear(kv, rl.ip);
  if (chk.upgrade) await kv.put('owner_hash', chk.upgrade);

  if (action === 'verify') return json({ ok: true, ...(await vaultInfo()) });

  if (action === 'regen-recovery') {
    const recovery = genRecovery();
    await kv.put('owner_recovery_hash', await sha256hex(recovery.replace(/-/g, '')));
    return json({ ok: true, recovery });
  }

  if (action === 'changepass') {
    const np = String(body.newPass || '');
    if (np.length < 6) return fail('新口令至少 6 位');
    await kv.put('owner_hash', await hashPass(np));
    // 改口令一并轮换恢复码（与 setpass 同口径）：若口令与旧恢复码曾一并泄露，
    // 只改口令挡不住对方用旧恢复码走 setpass 再改密。新码只在本次响应里明文出现一次。
    const recovery = genRecovery();
    await kv.put('owner_recovery_hash', await sha256hex(recovery.replace(/-/g, '')));
    return json({ ok: true, recovery });
  }

  if (action === 'vault') {
    const drive = String(body.drive || '');
    const keys = VAULT_KEYS[drive];
    if (!keys) return fail('这家不支持存保险箱');
    const inc = {};
    for (const k of keys) {
      const v = body.cred && body.cred[k];
      if (typeof v === 'string' && v.trim()) inc[k] = v.trim();
    }
    if (!Object.keys(inc).length) return fail('没有可存的凭证（先填好再存）');
    // 合并写入（v1.9.2）：先读旧值再覆盖本次带来的字段，未带的老字段保留。
    // 此前是整份覆盖——前端逐字段分开发时，阿里/迅雷/光鸭一次续期回两个字段，
    // 第二次单键写入会把第一个字段静默冲掉。现在单键写也只更新那一个键。
    let old = {};
    try { old = JSON.parse((await kv.get('vault_' + drive)) || '{}') || {}; } catch { old = {}; }
    const cred = {};
    for (const k of keys) {
      if (typeof old[k] === 'string' && old[k]) cred[k] = old[k];
    }
    Object.assign(cred, inc);
    await kv.put('vault_' + drive, JSON.stringify(cred));
    return json({ ok: true });
  }

  if (action === 'unvault') {
    const drive = String(body.drive || '');
    if (!VAULT_KEYS[drive]) return fail('这家不支持存保险箱');
    await kv.delete('vault_' + drive);
    return json({ ok: true });
  }

  return fail('未知动作');
}
