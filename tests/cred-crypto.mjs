// ym-pan 本机凭证加密测试（v1.9.17）：直接抽 index.html 里发货的那段代码跑，
// 用最小 IndexedDB/localStorage 替身验：设备密钥加密落盘是密文、能解回、
// 口令备份（PBKDF2+AES-GCM）对口令能解、错口令解不开。不连网。
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const html = readFileSync(join(dirname(fileURLToPath(import.meta.url)), '..', 'index.html'), 'utf8');
const core = html.slice(html.indexOf('function credKey'), html.indexOf('async function initCredStore'));
const backupFn = html.slice(html.indexOf('async function backupKey'), html.indexOf('async function exportCredBackup'));
if (!core.includes('encryptLocal') || !backupFn.includes('PBKDF2')) { console.log('FAIL 抽不到发货代码段'); process.exit(1); }

// 最小 IndexedDB 替身：只支持本代码用到的 open/transaction/get/put
const idbData = new Map();
const fakeIndexedDB = {
  open() {
    const req = {};
    queueMicrotask(() => {
      req.result = {
        createObjectStore() {},
        transaction() {
          return { objectStore: () => ({
            get(k) { const r = {}; queueMicrotask(() => { r.result = idbData.get(k); r.onsuccess && r.onsuccess(); }); return r; },
            put(v, k) { const r = {}; queueMicrotask(() => { idbData.set(k, v); r.result = k; r.onsuccess && r.onsuccess(); }); return r; },
          }) };
        },
        close() {},
      };
      if (req.onupgradeneeded) req.onupgradeneeded();
      req.onsuccess && req.onsuccess();
    });
    return req;
  },
};
const lsData = new Map();
const localStorage = {
  getItem: (k) => (lsData.has(k) ? lsData.get(k) : null),
  setItem: (k, v) => lsData.set(k, String(v)),
  removeItem: (k) => lsData.delete(k),
};
const window = { crypto: globalThis.crypto, indexedDB: fakeIndexedDB };
const CREDS = [{ key: 'bduss' }];
const $ = () => null;

const factory = new Function('window', 'indexedDB', 'localStorage', 'CREDS', '$', 'crypto',
  core + '\n' + backupFn + '\nreturn { encryptLocal, decryptLocal, persistLocal, saveCredField, loadCreds, setOwnerPass, getOwnerPass, backupKey, b64enc, b64dec };');
const api = factory(window, fakeIndexedDB, localStorage, CREDS, $, globalThis.crypto);

let pass = 0, failN = 0;
const chk = (name, cond, extra = '') => { if (cond) { pass++; console.log('PASS', name); } else { failN++; console.log('FAIL', name, extra); } };

const SECRET = 'TEST-BDUSS-SECRET-VALUE';
const enc = await api.encryptLocal(SECRET);
chk('设备密钥加密产出 enc:v1: 密文', enc.startsWith('enc:v1:') && !enc.includes(SECRET));
chk('密文能解回原文', (await api.decryptLocal(enc)) === SECRET);
chk('明文旧值直通（迁移前可读）', (await api.decryptLocal('OLDPLAIN')) === 'OLDPLAIN');
api.saveCredField('bduss', SECRET);
await new Promise((r) => setTimeout(r, 50));
const stored = lsData.get('ympan_cred_bduss') || '';
chk('落盘的是密文不是明文', stored.startsWith('enc:v1:') && !stored.includes(SECRET), stored.slice(0, 40));
chk('内存缓存可同步取凭证', api.loadCreds().bduss === SECRET);
api.setOwnerPass('owner-pass-test');
await new Promise((r) => setTimeout(r, 50));
chk('站长口令落盘也是密文', (lsData.get('ympan_owner_pass') || '').startsWith('enc:v1:'));
chk('站长口令内存可取', api.getOwnerPass() === 'owner-pass-test');
chk('设备密钥不可导出', idbData.get('device-key-v1') && idbData.get('device-key-v1').extractable === false);

// 口令备份：对口令解得开、错口令解不开
const salt = crypto.getRandomValues(new Uint8Array(16));
const iv = crypto.getRandomValues(new Uint8Array(12));
const key = await api.backupKey('backup-pass-123', salt);
const ct = await crypto.subtle.encrypt({ name: 'AES-GCM', iv }, key, new TextEncoder().encode(JSON.stringify({ creds: { bduss: SECRET } })));
const key2 = await api.backupKey('backup-pass-123', api.b64dec(api.b64enc(salt.buffer)));
const pt = await crypto.subtle.decrypt({ name: 'AES-GCM', iv: api.b64dec(api.b64enc(iv.buffer)) }, key2, api.b64dec(api.b64enc(ct)));
chk('口令备份对口令可解', JSON.parse(new TextDecoder().decode(pt)).creds.bduss === SECRET);
let wrongFailed = false;
try {
  const badKey = await api.backupKey('wrong-pass-456', salt);
  await crypto.subtle.decrypt({ name: 'AES-GCM', iv }, badKey, ct);
} catch { wrongFailed = true; }
chk('口令备份错口令解不开', wrongFailed);

console.log(`\nTOTAL pass=${pass} fail=${failN}`);
process.exit(failN ? 1 : 0);
