#!/usr/bin/env python3
"""ym-pan 看门狗（跑在 GitHub Actions 里，不依赖任何外部服务/账号）：
每天巡检线上站点与各家接口；能机械修的自己修（只改 parse.js 里 CONFIG 区的
蓝奏镜像域名顺序/存废、123 路线顺序），改完触发部署工作流上线；
其余异常在仓库开/更新一个 watchdog 标签的 Issue 留痕。
探针防抖（2026-12-29）：判死先隔 15 秒复测、两测都死才算死；异常须连续
2 轮巡检都复现才开 Issue（首轮只记状态、不标红）；恢复同样迟滞——已有
Issue 时须连续 2 轮全好才关，中间再坏则恢复计数清零。跨轮计数存仓库
.watchdog/state.json，由看门狗自己提交（状态没变不提交）。
站点地址：优先读 Secrets 里的 SITE_URL，没配就用 https://<仓库名>.pages.dev。
"""
import datetime
import json
import time
import os
import re
import subprocess
import sys
import urllib.request
import urllib.error
import urllib.parse

UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'}
PARSE_JS = 'functions/api/parse.js'

repo_full = os.environ.get('GITHUB_REPOSITORY', '')  # owner/repo
repo_name = repo_full.split('/')[-1] if '/' in repo_full else 'ym-pan'
BASE = (os.environ.get('SITE_URL') or f'https://{repo_name}.pages.dev').rstrip('/')

RETEST_DELAY = 15        # 判死复测间隔（秒）：一次连接级失败多半是抖动
BAD_ROUNDS_TO_OPEN = 2   # 连续几轮异常才开 Issue
GOOD_ROUNDS_TO_CLOSE = 2  # 已有 Issue 时连续几轮全好才关（恢复迟滞）
STATE_FILE = '.watchdog/state.json'

problems = []   # 需要留痕的异常
fixes = []      # 已自动修复的项
notes = []      # 一般信息


def http(url, method='GET', data=None, timeout=20):
    body = None
    headers = dict(UA)
    if data is not None:
        body = json.dumps(data).encode()
        headers['Content-Type'] = 'application/json'
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode('utf-8', 'replace')
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode('utf-8', 'replace')
    except Exception as e:
        return 0, f'ERR:{type(e).__name__}:{e}'


def strict_dead(url):
    """连接级失败（DNS/拒连/超时/5xx）才算死；拿到任何正常 HTTP 响应算活。"""
    st, txt = http(url, timeout=12)
    if st == 0 or st >= 500:
        return True, f'status={st} {txt[:80]}'
    return False, f'status={st}'


def strict_dead_confirmed(url, delay=RETEST_DELAY, sleep=time.sleep, checker=strict_dead):
    """判死复测：首测连接级死 → 隔 delay 秒复测，两测都死才算死。
    首测活不等待；复测活了按抖动处理（活），避免一次抖动就换线/摘镜像。"""
    dead, why = checker(url)
    if not dead:
        return False, why
    sleep(delay)
    dead2, why2 = checker(url)
    if dead2:
        return True, f'两测都死（{why}；复测 {why2}）'
    return False, f'首测死、{delay} 秒复测活（抖动，首测 {why}）'


def probe_site():
    st, html = http(BASE + '/')
    if st != 200 or 'YM 网盘解析' not in html:
        problems.append(f'站点首页异常：HTTP {st}')
    st, txt = http(BASE + '/api/parse?action=health', timeout=60)
    try:
        health = json.loads(txt).get('health', [])
        down = [h['name'] for h in health if not h.get('reachable')]
        if down:
            problems.append('接口不通：' + '、'.join(down))
    except Exception:
        problems.append(f'健康检查接口异常：HTTP {st}')


def probe_structure():
    # expect 为「可接受报错子串」列表，任一命中即视为口径正常（假分享会穿过识别层直达上游，
    # 上游的结构化报错同样是健康形状；2026-11-07 首跑实测后按线上真实报错校准）。
    cases = [
        ('baidu', {'drive': 'baidu', 'action': 'list', 'url': 'https://pan.baidu.com/s/1AbCdEf', 'cred': {}}, ['BDUSS', '分享不存在或已取消', '触发百度验证码']),
        ('quark', {'drive': 'quark', 'action': 'list', 'url': 'https://pan.quark.cn/s/abc123', 'cred': {}}, ['Cookie']),
        ('guangya', {'drive': 'guangya', 'action': 'list', 'url': 'https://www.guangyapan.com/s/abc_def', 'cred': {}}, ['获取光鸭分享令牌失败', '光鸭列目录失败', '没认出光鸭分享链接']),
        ('pan123', {'drive': 'pan123', 'action': 'list', 'url': 'https://www.123pan.com/s/AbC-123', 'cred': {}}, ['列目录失败', '没认出']),
        ('lanzou', {'drive': 'lanzou', 'action': 'list', 'url': 'https://www.lanzoui.com/iAbCdEf', 'cred': {}}, None),
        ('aliyun', {'drive': 'aliyun', 'action': 'list', 'url': 'https://www.alipan.com/s/abcdef', 'cred': {}}, ['获取分享令牌失败', '没认出阿里云盘分享链接']),
        ('uc', {'drive': 'uc', 'action': 'list', 'url': 'https://drive.uc.cn/s/abcdef', 'cred': {}}, ['Cookie']),
        ('cmcc', {'drive': 'cmcc', 'action': 'list', 'url': 'https://yun.139.com/shareweb/#/w/i/abcdef', 'cred': {}}, ['列目录失败', '没认出移动云盘分享', '移动云盘分享不存在或已取消']),
        ('ctyun', {'drive': 'ctyun', 'action': 'list', 'url': 'https://cloud.189.cn/t/abcdef', 'cred': {}}, ['列目录失败', '没认出天翼分享链接', '天翼分享不存在或已取消']),
        ('feijipan', {'drive': 'feijipan', 'action': 'list', 'url': 'https://share.feijipan.com/s/abcdef', 'cred': {}}, ['列目录失败', '没认出小飞机']),
        ('xunlei', {'drive': 'xunlei', 'action': 'list', 'url': 'https://pan.xunlei.com/s/abcdef', 'cred': {}}, ['验证码令牌', '没认出迅雷分享链接', '迅雷列目录失败']),
    ]
    for name, payload, expects in cases:
        st, txt = http(BASE + '/api/parse', method='POST', data=payload, timeout=60)
        try:
            d = json.loads(txt)
            err = d.get('error', '')
            if st != 200 or d.get('ok') is not False:
                problems.append(f'结构探针 {name} 异常：HTTP {st}，返回 {txt[:120]}')
            elif expects and not any(x in err for x in expects):
                problems.append(f'结构探针 {name} 报错形状变了：{err[:120]}')
        except Exception:
            problems.append(f'结构探针 {name} 返回非 JSON：HTTP {st} {txt[:80]}')


def probe_qrlogin():
    # 扫码登录通道探针（v1.6）：逐家调起始接口，能发码 = 通道活着；
    # 某家改版/下线这里先发现（开 Issue 留痕），访客可退回手填凭证。
    # v1.9.5 加一条内容断言：start 返回的二维码 URL 里带的 token 必须与
    # 同时返回的 params.token（轮询时用的那个）一致——v1.9.4 前夸克的
    # 二维码 URL 里 token 被写成占位符长达十天，本探针只验「能发码」、
    # 从没验过码里装的是什么，一直没发现。不一致 = 码扫了也登不上，
    # 直接判巡检失败留痕。
    for drive in ['baidu', 'aliyun', 'quark', 'uc', 'cmcc', 'ctyun', 'guangya', 'pan123', 'xunlei']:
        st, txt = http(BASE + f'/api/qrlogin?drive={drive}&action=start', timeout=60)
        try:
            d = json.loads(txt)
            if st != 200 or d.get('ok') is not True or not (d.get('qr') or d.get('qrImg')):
                problems.append(f'扫码登录探针 {drive} 异常：HTTP {st}，返回 {txt[:140]}')
                continue
            qr_url = d.get('qr') or ''
            want = (d.get('params') or {}).get('token')
            if want and 'token=' in qr_url:
                got = urllib.parse.parse_qs(urllib.parse.urlparse(qr_url).query).get('token', [''])[0]
                if got != want:
                    problems.append(f'扫码登录探针 {drive} 二维码 token 与轮询 token 不一致（码里={got[:24]}…，轮询={str(want)[:24]}…），扫码必然登不上')
        except Exception:
            problems.append(f'扫码登录探针 {drive} 返回非 JSON：HTTP {st} {txt[:80]}')


def probe_video():
    cases = [
        ('douyin', 'https://www.douyin.com/video/1000000000000000000', ['抖音']),
        ('kuaishou', 'https://www.kuaishou.com/short-video/watchdogprobe', ['快手']),
        ('weibo', 'https://weibo.com/1234567890/AbCdEfGh', ['微博', '视频']),
        ('xiaohongshu', 'https://www.xiaohongshu.com/explore/000000000000000000000000', ['小红书']),
        ('acfun', 'https://www.acfun.cn/v/ac999999999', ['AcFun']),
        ('bilibili', 'https://b23.tv/watchdogprobe', ['B 站']),
        ('youtube', 'https://youtu.be/dQw4w9WgXcQ', ['YouTube']),
        ('tiktok', 'https://www.tiktok.com/@x/video/1000000000000000000', None),
        ('jimeng', 'https://jimeng.jianying.com/s/watchdogprobe', None),
    ]
    for name, link, expects in cases:
        st, txt = http(BASE + '/api/video', method='POST', data={'text': link}, timeout=90)
        try:
            d = json.loads(txt)
            err = d.get('error', '')
            if st != 200 or d.get('ok') is not False:
                problems.append(f'视频探针 {name} 异常：HTTP {st}，返回 {txt[:120]}')
            elif expects and not any(x in err for x in expects):
                problems.append(f'视频探针 {name} 报错形状变了：{err[:120]}')
        except Exception:
            problems.append(f'视频探针 {name} 返回非 JSON：HTTP {st} {txt[:80]}')


# ============ 直链可用性探针（站长要求：链签发出来 ≠ 能下载，必须真拉字节） ============
UA_M = 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1'

def fetch_status(url, headers=None, want_text=False):
    """拉一小段字节，返回 (status, content_type, body_bytes_or_text)。"""
    import urllib.error
    h = {'User-Agent': UA_M, 'Range': 'bytes=0-1023'}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            body = r.read(4096)
            return r.status, (r.headers.get('Content-Type') or ''), (body.decode('utf-8', 'ignore') if want_text else body)
    except urllib.error.HTTPError as e:
        return e.code, ((e.headers.get('Content-Type') if e.headers else '') or ''), ('' if want_text else b'')
    except Exception:
        return 0, '', ('' if want_text else b'')


def probe_usability():
    # 无凭证可完整验的链路：视频 4 家（解析→拉字节）+ 阿里列目录链（取链需凭证，验到列表层）
    # 样本口径（2026-11-09 教训）：按「链接形态/路线」覆盖，不能只按平台覆盖——
    # 微博帖子链与专页 fid 链是两条不同路线，此前只有帖子链老样本，专页路线全灭数日
    # 无人发现。故微博双样本各一：帖子链（帖子接口路线）+ 专页链（tv 组件路线）。
    video_samples = [
        ('抖音', 'https://v.douyin.com/N02ol18iCT0/'),
        ('快手', 'https://v.kuaishou.com/5fkjkb'),
        ('微博', 'https://weibo.com/1642591402/J19gv3CXz'),
        ('微博专页', 'https://video.weibo.com/show?fid=1034:5354220358926406'),
        ('AcFun', 'https://www.acfun.cn/v/ac48954407'),
    ]
    for name, link in video_samples:
        st, txt = http(BASE + '/api/video', method='POST', data={'text': link}, timeout=90)
        try:
            d = json.loads(txt)
        except Exception:
            problems.append(f'直链可用性 {name}：解析接口返回非 JSON HTTP {st}')
            continue
        if not d.get('ok'):
            problems.append(f'直链可用性 {name}：样本解析失败（样本可能已失效或口径变了）：{str(d.get("error"))[:100]}')
            continue
        headers = {'Referer': d['needReferer']} if d.get('needReferer') else None
        u = d.get('url') or ''
        if d.get('type') == 'hls' or '.m3u8' in u:
            s2, _ct, manifest = fetch_status(u, headers, want_text=True)
            segs = [ln.strip() for ln in str(manifest).splitlines() if ln.strip() and not ln.startswith('#')]
            if s2 != 200 or '#EXTM3U' not in str(manifest) or not segs:
                problems.append(f'直链可用性 {name}：m3u8 清单拉不到或无分片 HTTP {s2}')
                continue
            seg = segs[0] if segs[0].startswith('http') else urllib.parse.urljoin(u, segs[0])
            s3, ct3, _b = fetch_status(seg, headers)
            if s3 not in (200, 206):
                problems.append(f'直链可用性 {name}：清单可达但分片拉不动 HTTP {s3}（链不可用）')
        else:
            s2, ct2, _b = fetch_status(u, headers)
            if s2 not in (200, 206) or 'text/html' in ct2:
                problems.append(f'直链可用性 {name}：链已签发但拉字节失败 HTTP {s2} {ct2}（链不可用，检查是否缺 Referer 等请求头标注）')
    # 阿里：匿名 token→列目录链（取直链需访客自己的 Authorization，自动监测到列表层为止）
    # 样本 2026-11-11 换新：旧样本 KsbSSdhkSvN 已被分享者取消（ShareLink.Forbidden）；新样本为
    # MediaGo 官方下载分享（https://www.alipan.com/s/SwCbQBN2nZQ，无提取码，顶层 MediaGo 文件夹）。
    st, txt = http(BASE + '/api/parse', method='POST',
                   data={'drive': 'aliyun', 'action': 'list', 'url': 'https://www.alipan.com/s/SwCbQBN2nZQ', 'cred': {}}, timeout=60)
    try:
        d = json.loads(txt)
        if not d.get('ok') or not d.get('files'):
            problems.append(f'直链可用性 阿里：样本分享列目录失败（样本可能被取消或口径变了）：{str(d.get("error"))[:100]}')
    except Exception:
        problems.append(f'直链可用性 阿里：列目录返回非 JSON HTTP {st}')


def read_config(src):
    m = re.search(r'CONFIG:BEGIN.*?CONFIG:END', src, re.S)
    if not m:
        return None, None, None
    block = m.group(0)
    def lst(key):
        mm = re.search(key + r':\s*\[([^\]]*)\]', block)
        return re.findall(r"'([^']+)'", mm.group(1)) if mm else []
    return lst('lanzouMirrors'), lst('pan123Bases'), m


def write_config(src, span, mirrors, bases):
    block = span.group(0)
    block = re.sub(r"lanzouMirrors:\s*\[[^\]]*\]",
                   'lanzouMirrors: [' + ', '.join(f"'{x}'" for x in mirrors) + ']', block)
    block = re.sub(r"pan123Bases:\s*\[[^\]]*\]",
                   'pan123Bases: [' + ', '.join(f"'{x}'" for x in bases) + ']', block)
    return src[:span.start()] + block + src[span.end():]


def mechanical_fixes():
    try:
        with open(PARSE_JS, encoding='utf-8') as f:
            src = f.read()
    except Exception as e:
        problems.append(f'看门狗读不到 {PARSE_JS}：{e}')
        return
    mirrors, bases, span = read_config(src)
    if span is None:
        problems.append('parse.js 里找不到 CONFIG 区，看门狗无法自动维护')
        return
    new_mirrors, new_bases = list(mirrors), list(bases)
    # 蓝奏镜像：活的排前，连接级死的摘掉（至少保留 2 个）
    alive, dead = [], []
    for d in mirrors:
        is_dead, why = strict_dead_confirmed(f'https://www.{d}/')
        (dead if is_dead else alive).append(d)
        if is_dead:
            notes.append(f'蓝奏镜像 {d} 疑似失效（{why}）')
    if alive and (alive != mirrors or dead):
        # 活的不足 2 个时，按原顺序保留排在前面的死镜像补够 2 个（宁可留一个疑似死的，也别只剩单条路线）
        kept = alive + dead[:max(0, 2 - len(alive))]
        new_mirrors = kept
        if new_mirrors != mirrors:
            fixes.append(f'蓝奏镜像重排：活 {alive}' + (f'，摘掉 {dead}' if len(alive) >= 2 else ''))
    # 123 路线：第一条连接级死、第二条活 → 交换
    if len(bases) >= 2:
        d0, _ = strict_dead_confirmed(bases[0] + '/share/get?limit=1&shareKey=x&ParentFileId=0')
        d1, _ = strict_dead_confirmed(bases[1] + '/share/get?limit=1&shareKey=x&ParentFileId=0')
        if d0 and not d1:
            new_bases = [bases[1], bases[0]] + bases[2:]
            fixes.append('123 路线交换：主接口连接级失败，已把备用接口提为主')
        elif d0 and d1:
            problems.append('123 两条接口路线都连接级失败')
    if new_mirrors != mirrors or new_bases != bases:
        with open(PARSE_JS, 'w', encoding='utf-8') as f:
            f.write(write_config(src, span, new_mirrors, new_bases))


def sh(*args, **kw):
    return subprocess.run(args, capture_output=True, text=True, **kw)


def commit_and_deploy():
    if sh('git', 'diff', '--quiet').returncode == 0:
        return
    sh('git', 'config', 'user.name', 'ym-pan-watchdog')
    sh('git', 'config', 'user.email', 'watchdog@localhost')
    sh('git', 'add', PARSE_JS)
    msg = 'watchdog: ' + '；'.join(fixes) if fixes else 'watchdog: CONFIG 自动维护'
    r = sh('git', 'commit', '-m', msg)
    if r.returncode != 0:
        problems.append('看门狗提交失败：' + r.stderr[:200])
        return
    r = sh('git', 'push')
    if r.returncode != 0:
        problems.append('看门狗推送失败：' + r.stderr[:200])
        return
    # GITHUB_TOKEN 的 push 不会触发其他工作流，用 workflow_dispatch 显式触发部署（该事件不受此限制）
    r = sh('gh', 'workflow', 'run', 'deploy.yml', '--ref', 'main')
    notes.append('已触发部署工作流' if r.returncode == 0 else '触发部署失败：' + r.stderr[:150])


def load_state():
    """跨轮防抖计数。文件缺失/损坏按全新状态处理，不让状态文件拖垮巡检。"""
    try:
        with open(STATE_FILE, encoding='utf-8') as f:
            d = json.load(f)
        return {'consecutive_bad': int(d.get('consecutive_bad', 0)),
                'consecutive_good': int(d.get('consecutive_good', 0)),
                'last_problem_keys': list(d.get('last_problem_keys', []))}
    except Exception:
        return {'consecutive_bad': 0, 'consecutive_good': 0, 'last_problem_keys': []}


def decide_issue(state, abnormal, has_open_issue, problem_keys=()):
    """防抖裁决（纯函数，可单测）。返回 (动作, 新状态)。
    动作：open_or_comment=开/更新 Issue；hold_bad=首轮异常只记状态不开帖；
    hold_good=恢复观察中暂不关帖；close=连续全好够轮数关帖；none=无事。
    计数封顶到阈值：状态稳定后不再变化，避免每轮空提交。"""
    bad = int(state.get('consecutive_bad', 0))
    good = int(state.get('consecutive_good', 0))
    if abnormal:
        bad = min(bad + 1, BAD_ROUNDS_TO_OPEN)
        new = {'consecutive_bad': bad, 'consecutive_good': 0,
               'last_problem_keys': sorted(problem_keys)}
        if has_open_issue or bad >= BAD_ROUNDS_TO_OPEN:
            return 'open_or_comment', new
        return 'hold_bad', new
    if not has_open_issue:
        return 'none', {'consecutive_bad': 0, 'consecutive_good': 0, 'last_problem_keys': []}
    good = min(good + 1, GOOD_ROUNDS_TO_CLOSE)
    if good >= GOOD_ROUNDS_TO_CLOSE:
        return 'close', {'consecutive_bad': 0, 'consecutive_good': 0, 'last_problem_keys': []}
    return 'hold_good', {'consecutive_bad': 0, 'consecutive_good': good,
                         'last_problem_keys': list(state.get('last_problem_keys', []))}


def persist_state(new_state):
    """状态有变化才写文件并提交推送。返回 True=正常（含无变化跳过）。"""
    text = json.dumps(new_state, ensure_ascii=False, indent=1, sort_keys=True) + '\n'
    try:
        with open(STATE_FILE, encoding='utf-8') as f:
            if f.read() == text:
                return True
    except Exception:
        pass
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE, 'w', encoding='utf-8') as f:
        f.write(text)
    for args in (('config', 'user.name', 'ym-pan-watchdog'),
                 ('config', 'user.email', 'watchdog@localhost'),
                 ('add', STATE_FILE)):
        r = sh('git', *args)
        if r.returncode != 0:
            notes.append(f"防抖状态保存失败：git {' '.join(args)} 出错：" + (r.stderr or '').strip()[:200])
            return False
    if sh('git', 'diff', '--cached', '--quiet').returncode == 0:
        return True
    r = sh('git', 'commit', '-m', 'watchdog: 防抖状态更新（连续异常 '
           f"{new_state['consecutive_bad']} 轮 / 连续全好 {new_state['consecutive_good']} 轮）")
    if r.returncode != 0:
        notes.append('防抖状态保存失败：git commit 出错：' + ((r.stderr or r.stdout) or '').strip()[:200])
        return False
    r = sh('git', 'push')
    if r.returncode != 0:
        notes.append('防抖状态保存失败：git push 出错：' + (r.stderr or '').strip()[:200])
        return False
    return True


def report_issue():
    """按防抖裁决开/更新/关 Issue 并保存跨轮状态。
    返回 (动作, 状态保存是否正常)。首轮异常（hold_bad）不开帖、不标红，
    只把计数记进状态文件；已有 Issue 时异常照常更新、恢复须连续全好才关。"""
    body_lines = []
    if fixes:
        body_lines.append('**已自动修复并上线：**')
        body_lines += [f'- {x}' for x in fixes]
    if problems:
        body_lines.append('**待处理异常：**')
        body_lines += [f'- {x}' for x in problems]
    if notes:
        body_lines.append('**备注：**')
        body_lines += [f'- {x}' for x in notes]
    body = '\n'.join(body_lines) or '无异常'
    sh('gh', 'label', 'create', 'watchdog', '--force')
    r = sh('gh', 'issue', 'list', '--label', 'watchdog', '--state', 'open', '--json', 'number', '--jq', '.[0].number')
    open_no = r.stdout.strip()
    has_open = bool(open_no and open_no != 'null')
    keys = set()
    for prob in problems:
        keys.update(_problem_keys(prob))
    action, new_state = decide_issue(load_state(), bool(problems), has_open, keys)
    body += (f"\n\n防抖计数：连续异常 {new_state['consecutive_bad']}/{BAD_ROUNDS_TO_OPEN} 轮、"
             f"连续全好 {new_state['consecutive_good']}/{GOOD_ROUNDS_TO_CLOSE} 轮。")
    ok = True
    def gh_issue(*args):
        nonlocal ok
        r = sh('gh', 'issue', *args)
        if r.returncode != 0:
            ok = False
            notes.append('Issue 操作失败：gh issue ' + ' '.join(args[:2]) + '：' + (r.stderr or '').strip()[:200])
    if action == 'open_or_comment':
        if has_open:
            gh_issue('comment', open_no, '--body', body)
        else:
            gh_issue('create', '--title', '看门狗巡检报告', '--label', 'watchdog', '--body', body)
    elif action == 'hold_bad':
        notes.append(f'防抖：本轮异常为连续第 {new_state["consecutive_bad"]} 轮，未满 '
                     f'{BAD_ROUNDS_TO_OPEN} 轮不开 Issue、不标红；下轮仍异常才开帖。明细：'
                     + '；'.join(problems)[:300])
    elif action == 'hold_good':
        gh_issue('comment', open_no, '--body',
                 '本轮巡检全部正常。恢复迟滞：须连续 '
                 f"{GOOD_ROUNDS_TO_CLOSE} 轮全好才自动关闭，本轮为第 "
                 f"{new_state['consecutive_good']} 轮，先观察一轮防反复。")
    elif action == 'close':
        gh_issue('comment', open_no, '--body',
                 f'已连续 {GOOD_ROUNDS_TO_CLOSE} 轮巡检全部正常，自动关闭。')
        gh_issue('close', open_no)
    if fixes and has_open and action in ('none', 'hold_good'):
        gh_issue('comment', open_no, '--body', body)
    state_ok = persist_state(new_state)
    return action, ok and state_ok


def heartbeat():
    """心跳保活：GitHub 会停掉 60 天无活动的公开仓库的定时任务。若距上次提交超过 25 天且本轮没有修复提交，留一个时间戳提交保持活跃（不触发部署，代码没变）。
    git 操作逐步检查返回值（照 ym-cfip 工作流的心跳写法）：先配身份 → 显式 add →
    提交前先查暂存区有无变更 → commit/push 任一步失败都记进 problems 并返回 False
    （main 随之以非零码退出，工作流如实标红）；无变更时正常跳过、不算失败。
    返回 True=正常（含无需心跳/无变更跳过），False=失败。"""
    r = sh('git', 'log', '-1', '--format=%ct')
    if r.returncode != 0:
        problems.append('心跳保活失败：git log 读不到最近提交：' + (r.stderr or '').strip()[:200])
        return False
    try:
        ts = int(r.stdout.strip() or 0)
    except Exception:
        ts = 0
    import time
    if not ts or time.time() - ts <= 25 * 86400:
        return True
    os.makedirs('.watchdog', exist_ok=True)
    with open('.watchdog/last-run.txt', 'w') as f:
        f.write(datetime.date.today().isoformat() + '\n')
    # 先配 git 身份再提交（与 commit_and_deploy 同一身份口径）；此前心跳分支从不配身份，commit 必然失败且被吞
    for args in (('config', 'user.name', 'ym-pan-watchdog'),
                 ('config', 'user.email', 'watchdog@localhost'),
                 ('add', '.watchdog/last-run.txt')):
        r = sh('git', *args)
        if r.returncode != 0:
            problems.append(f"心跳保活失败：git {' '.join(args)} 出错：" + (r.stderr or '').strip()[:200])
            return False
    if sh('git', 'diff', '--cached', '--quiet').returncode == 0:
        notes.append('心跳保活：.watchdog/last-run.txt 无变更，跳过提交')
        return True
    r = sh('git', 'commit', '-m', 'watchdog: 心跳保活')
    if r.returncode != 0:
        problems.append('心跳保活失败：git commit 出错：' + ((r.stderr or r.stdout) or '').strip()[:200])
        return False
    r = sh('git', 'push')
    if r.returncode != 0:
        problems.append('心跳保活失败：git push 出错：' + (r.stderr or '').strip()[:200])
        return False
    notes.append('已留心跳保活提交')
    return True


def _problem_keys(p):
    # 把一条异常拆成可跨轮对账的键：接口不通按网盘逐个拆，其余取「类别 + 对象」。
    m = re.match(r'接口不通：(.+)', p)
    if m:
        return ['接口不通：' + x.strip() for x in re.split(r'[、,，]', m.group(1)) if x.strip()]
    m = re.match(r'(结构探针|扫码登录探针|视频探针|直链可用性)\s+(\S+)', p)
    if m:
        return [m.group(1) + ' ' + m.group(2)]
    return [p.split('：')[0]]


def _confirm_problems(first):
    # 复查确认（2026-11-26 加）：首轮有异常时隔 90 秒整轮复查一遍，只保留
    # 两轮都出现的异常。国内网盘接口经海外节点访问，超时/抖动是常事，
    # 一轮定罪会天天红、天天发失败邮件，真故障反而被淹没；真故障
    # （如小飞机把假分享当真）每轮必现，复查不会放过。只在一轮出现的
    # 异常降为备注留痕，不静默吞掉。
    time.sleep(90)
    first_keys = set()
    for p in first:
        first_keys.update(_problem_keys(p))
    problems.clear()
    probe_site()
    probe_structure()
    probe_qrlogin()
    probe_video()
    probe_usability()
    kept = []
    for p in list(problems):
        if p.startswith('接口不通：'):
            stay = [k.split('：', 1)[1] for k in _problem_keys(p) if k in first_keys]
            if stay:
                kept.append('接口不通：' + '、'.join(stay))
        elif any(k in first_keys for k in _problem_keys(p)):
            kept.append(p)
    problems[:] = kept
    notes.append(f'复查确认：首轮异常 {len(first)} 条，复查后仍复现 {len(kept)} 条；'
                 f'未复现的按偶发抖动处理。首轮明细：' + '；'.join(first)[:400])


def main():
    probe_site()
    probe_structure()
    probe_qrlogin()
    probe_video()
    probe_usability()
    if problems:
        _confirm_problems(list(problems))
    mechanical_fixes()
    if fixes:
        commit_and_deploy()
    action, report_ok = report_issue()
    # 心跳在状态提交之后判：防抖状态提交本身也是仓库活动，不必再留心跳提交
    hb_ok = True if fixes else heartbeat()
    print(json.dumps({'problems': problems, 'fixes': fixes, 'notes': notes,
                      'issue_action': action}, ensure_ascii=False, indent=1))
    # 防抖口径：首轮异常（hold_bad）不标红；连续满轮开帖（open_or_comment）才标红
    return 0 if (hb_ok and report_ok and action != 'open_or_comment') else 1


if __name__ == '__main__':
    sys.exit(main())
