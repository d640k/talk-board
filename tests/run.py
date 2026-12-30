#!/usr/bin/env python3
"""B/Chat test suite.

Setup (once):  pip install playwright pillow && python3 -m playwright install chromium
               cd tests && npm install          # local copies of Sortable and Cropper.js
Run:           python3 tests/run.py             # from the repo root
               python3 tests/run.py -k drive    # only tests whose name contains "drive"
               python3 tests/run.py --shots     # also save screenshots to tests/out/

Starts its own static server, runs headless Chromium, prints PASS/FAIL per test,
exits non-zero on any failure. Nothing reaches the internet: Google sign-in is blocked,
Google Drive is a fake kept in memory (FakeDrive), and the symbol search and CDN
libraries are served from local copies.
"""
import asyncio, functools, http.server, io, json, math, os, re, struct, sys, threading, time, traceback, wave, zlib
from urllib.parse import urlparse, parse_qs
from playwright.async_api import async_playwright

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, 'out')
MODS = os.path.join(HERE, 'node_modules')
SHOTS = '--shots' in sys.argv
ONLY = sys.argv[sys.argv.index('-k') + 1] if '-k' in sys.argv else None
SHARD = tuple(map(int, sys.argv[sys.argv.index('--shard') + 1].split('/'))) if '--shard' in sys.argv else None

PHONE = dict(viewport=dict(width=390, height=780), has_touch=True, is_mobile=True, device_scale_factor=2)
LAPTOP = dict(viewport=dict(width=1100, height=800))

TESTS = []
def test(fn): TESTS.append(fn); return fn
def ok(cond, msg):
    if not cond: raise AssertionError(msg)
async def ev(pg, js, arg=None): return await pg.evaluate(js, arg)

def serve():
    class Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *a): pass
    srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), functools.partial(Quiet, directory=ROOT))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv

def png(w=64, h=64, rgb=(77, 171, 247)):
    """A small solid PNG, made without any image library."""
    raw = b''.join(b'\x00' + bytes(rgb) * w for _ in range(h))
    chunk = lambda t, d: struct.pack('>I', len(d)) + t + d + struct.pack('>I', zlib.crc32(t + d) & 0xffffffff)
    return b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, 2, 0, 0, 0)) + chunk(b'IDAT', zlib.compress(raw)) + chunk(b'IEND', b'')

def tone_wav(path, parts, sr=48000):
    """parts: list of (seconds, amplitude). Writes a mono 16-bit WAV of quiet noise with tone bursts."""
    frames = bytearray()
    for secs, amp in parts:
        for i in range(int(secs * sr)):
            v = amp * math.sin(2 * math.pi * 300 * i / sr) + 0.002 * math.sin(i * 7.3)
            frames += struct.pack('<h', int(max(-1, min(1, v)) * 32767))
    with wave.open(path, 'wb') as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(sr); w.writeframes(bytes(frames))

# ---------------- fake Google Drive ----------------

class FakeDrive:
    """Enough of the Drive v3 REST API for B/Chat: create, update, read, list by appProperties, delete, share.
    One instance is one person's Drive; give two phones the same instance to act as the same Google account,
    or share a file between instances with share_to()."""
    def __init__(s, name='me'):
        s.name, s.files, s.perms, s.notified = name, {}, [], []
        s.n = 0
    def share_to(s, other, fid, can_edit=True):
        other.files[fid] = s.files[fid]; s.files[fid].setdefault('editors', {})[other.name] = can_edit
    def can_edit(s, f): return f.get('editors', {}).get(s.name, True)
    def new_id(s, prefix): s.n += 1; return f'{prefix}{s.name}{s.n}'
    def voice_files(s): return [f for f in s.files.values() if f['meta'].get('appProperties', {}).get('talkboard') == 'voice']
    def board_files(s): return [f for f in s.files.values() if f['meta'].get('mimeType') == 'application/json' and not f.get('trashed')]

    @staticmethod
    def multipart(req):
        body = req.post_data_buffer
        bd = req.headers['content-type'].split('boundary=')[1].encode()
        parts = body.split(b'--' + bd)
        meta = json.loads(parts[1].split(b'\r\n\r\n', 1)[1].strip())
        data = parts[2].split(b'\r\n\r\n', 1)[1]
        if data.endswith(b'\r\n'): data = data[:-2]
        return meta, data

    async def handle(s, route):
        req = route.request; u = urlparse(req.url); q = parse_qs(u.query); m = req.method
        mid = re.search(r'/files/([^/?]+)', u.path); fid = mid and mid.group(1)
        j = lambda obj, status=200: route.fulfill(status=status, content_type='application/json', body=json.dumps(obj))
        if u.path.endswith('/about'):
            s.about_calls = getattr(s, 'about_calls', 0) + 1
            return await j({'user': {'emailAddress': s.name + '@example.com'}})
        if '/permissions' in u.path:
            f = s.files.get(fid)
            if not f: return await j({}, 404)
            if m == 'GET':
                owner = {'type': 'user', 'role': 'owner', 'emailAddress': f.get('owner', s.name) + '@example.com'}
                return await j({'permissions': [owner] + f.get('perms', [])})
            body = json.loads(req.post_data)
            s.perms.append(body); f.setdefault('perms', []).append(body)
            if q.get('sendNotificationEmail') == ['true']: s.notified.append((fid, q.get('emailMessage', [''])[0]))
            return await j({'id': 'perm'})
        if m == 'DELETE':
            s.files.pop(fid, None); return await route.fulfill(status=204, body='')
        if m == 'GET' and not fid:
            want = re.search(r"value='([^']+)'", q['q'][0]).group(1)
            hits = [{'id': k, 'appProperties': f['meta'].get('appProperties')} for k, f in s.files.items()
                    if f['meta'].get('appProperties', {}).get('talkboard') == want and not f.get('trashed')]
            return await j({'files': hits})
        if m == 'GET':
            f = s.files.get(fid)
            if not f: return await j({}, 404)
            if q.get('alt') == ['media']: return await route.fulfill(status=200, body=f['body'])
            return await j({'version': str(f['version']), 'trashed': f.get('trashed', False), 'ownedByMe': f.get('owner') == s.name,
                            'mimeType': f['meta'].get('mimeType'),
                            'appProperties': f['meta'].get('appProperties', {}), 'capabilities': {'canEdit': s.can_edit(f)}})
        if '/upload/' in u.path:
            meta, data = s.multipart(req)
            if m == 'POST':
                fid = s.new_id('f'); s.files[fid] = {'meta': meta, 'body': data, 'version': 1, 'owner': s.name}
            else:
                f = s.files[fid]; f['meta'] = {**f['meta'], **meta}; f['body'] = data; f['version'] += 1
            return await j({'id': fid, 'version': str(s.files[fid]['version'])})
        if m == 'POST':  # metadata-only create (the recordings folder)
            fid = s.new_id('d'); s.files[fid] = {'meta': json.loads(req.post_data), 'body': b'', 'version': 1, 'owner': s.name}
            return await j({'id': fid})
        if m == 'PATCH':  # metadata-only update: tagging an older board, or moving it to the trash
            f = s.files.get(fid)
            if not f: return await j({}, 404)
            body = json.loads(req.post_data)
            if 'trashed' in body: f['trashed'] = body['trashed']
            if 'appProperties' in body: f['meta']['appProperties'] = {**f['meta'].get('appProperties', {}), **body['appProperties']}
            return await j({'id': fid})
        return await j({'error': 'unhandled ' + m + ' ' + u.path}, 500)

# A stand-in for Google's sign-in script. Each requestAccessToken call is one Google popup; it is recorded
# in __gis.calls, and answers with a fresh one-hour token, or (mode 'cancel') as if the person closed the popup.
FAKE_GIS = """window.__gis={calls:[],mode:'ok'};
window.google={accounts:{oauth2:{initTokenClient(cfg){const c={callback:cfg.callback,error_callback:null,
  requestAccessToken(o){__gis.calls.push(o||{});setTimeout(()=>{
    if(__gis.mode==='ok')c.callback({access_token:'new'+__gis.calls.length,expires_in:3599});
    else c.error_callback&&c.error_callback({type:'popup_closed'});},50);}};return c;}}}};"""

# ---------------- pages ----------------

SYMBOLS = [{'_id': 1000 + i} for i in range(30)]

class Ctx:
    def __init__(s, pw, browser, url): s.pw, s.browser, s.url = pw, browser, url

    async def page(s, dev=PHONE, drive=None, signed_in=False, storage=None, sw='block', browser=None, path='', gis=False, expired=False, local=None):
        c = await (browser or s.browser).new_context(**dev, service_workers=sw, accept_downloads=True)
        await s.routes(c, drive, gis)
        pg = await c.new_page()
        pg.errors, pg.prompt_text = [], 'Board 2'
        pg.on('pageerror', lambda e: pg.errors.append(str(e)))
        pg.on('dialog', lambda d: asyncio.ensure_future(d.accept(pg.prompt_text) if d.type == 'prompt' else d.accept()))
        init = ''
        if drive or signed_in:  # a Google token that is still valid, as if signed in within the last hour
            exp = 'Date.now()-6e5' if expired else 'Date.now()+3.6e6'   # expired: signed in, but over an hour ago
            init += "localStorage.setItem('tb_google','1');localStorage.setItem('tb_token',JSON.stringify({t:'tok',exp:%s}));" % exp
        if storage is not None:  # an older saved state, written before the app starts
            init += """indexedDB.open('talkboard',1).onupgradeneeded=e=>{const d=e.target.result;d.createObjectStore('kv');
              d.createObjectStore('media').put(new Blob(['old-voice'],{type:'audio/wav'}),'oldaud');d.objectStoreNames.contains('kv')&&
              e.target.transaction.objectStore('kv').put(%s,'state');};""" % json.dumps(storage)
        if local:  # other localStorage on the same website, e.g. the First/Then app's boards
            init += ''.join('localStorage.setItem(%s,%s);' % (json.dumps(k), json.dumps(v)) for k, v in local.items())
        if init: await c.add_init_script(init)
        await pg.goto(s.url + path)
        await pg.wait_for_function('typeof state!=="undefined"&&state&&document.querySelector("#grid")')
        await pg.wait_for_timeout(150)
        return pg

    async def routes(s, c, drive, gis=False):
        lib = lambda p: (lambda r: r.fulfill(path=os.path.join(MODS, p)))
        await c.route(re.compile(r'cdnjs\.cloudflare\.com/.*Sortable\.min\.js'), lib('sortablejs/Sortable.min.js'))
        await c.route(re.compile(r'cdn\.jsdelivr\.net/npm/cropperjs@1\.6\.2/dist/cropper\.min\.js'), lib('cropperjs/dist/cropper.min.js'))
        await c.route(re.compile(r'cdn\.jsdelivr\.net/npm/cropperjs@1\.6\.2/dist/cropper\.min\.css'), lib('cropperjs/dist/cropper.min.css'))
        await c.route(re.compile(r'accounts\.google\.com|apis\.google\.com'), lambda r: r.abort())
        # registered after the block above, so it wins (Playwright tries the newest route first)
        if gis: await c.route(re.compile(r'accounts\.google\.com/gsi/client'), lambda r: r.fulfill(content_type='text/javascript', body=FAKE_GIS))
        await c.route(re.compile(r'api\.arasaac\.org'), lambda r: r.fulfill(content_type='application/json', body=json.dumps(SYMBOLS)))
        await c.route(re.compile(r'static\.arasaac\.org'), lambda r: r.fulfill(content_type='image/png', body=png(), headers={'Access-Control-Allow-Origin': '*'}))
        await c.route(re.compile(r'googleapis\.com'), drive.handle if drive else (lambda r: r.abort()))

    async def shot(s, pg, name):
        if SHOTS:
            os.makedirs(OUT, exist_ok=True); await pg.screenshot(path=os.path.join(OUT, name + '.png'))

async def editing(pg):
    if not await ev(pg, 'editing'): await pg.click('#editBtn')
async def add_tile(pg, label, wtype=None, color_idx=None):
    await editing(pg)
    await pg.click('.add-tile'); await pg.fill('#tLabel', label)
    if wtype: await pg.locator('#tTypes button').filter(has_text=re.compile('^' + re.escape(wtype) + '$')).click()
    if color_idx is not None: await pg.locator('#tColors button').nth(color_idx).click()
    await pg.click('#tSave'); await pg.wait_for_function('!document.querySelector("#tileDlg").open')
async def labels(pg): return await ev(pg, 'cur().tiles.map(t=>t.label).join(",")')
async def sync(pg): await ev(pg, 'syncAll(false)')
async def voice_text(pg, tile):
    return await ev(pg, 'async t=>{const id=state.voice[t];if(!id)return null;const b=await mediaGet(id);return b?await b.text():null;}', tile)
async def set_voice(pg, tile, text):
    await ev(pg, 'async([t,x])=>{const id=uid();await mediaPut(id,new Blob([x],{type:"audio/wav"}));await setVoice(t,id);await save();}', [tile, text])
async def tile_ids(pg): return await ev(pg, 'cur().tiles.map(t=>t.id)')

# ---------------- basics ----------------

@test
async def loads_without_errors(c):
    pg = await c.page()
    ok(await pg.title() == 'B/Chat', await pg.title())
    ok(await pg.is_visible('#empty'), 'empty-board hint should show on a new install')
    ok(await ev(pg, '!!window.Sortable'), 'Sortable should load (from the local copy)')
    ok(not pg.errors, pg.errors)

@test
async def manifest_and_icons(c):
    m = json.load(open(os.path.join(ROOT, 'manifest.webmanifest')))
    ok(m['scope'] == './' and m['start_url'] == './' and m['display'] == 'standalone', m)
    for ic in m['icons']: ok(os.path.exists(os.path.join(ROOT, ic['src'])), 'missing icon ' + ic['src'])
    pg = await c.page()
    ok(await ev(pg, '!!document.querySelector("link[rel=manifest]")'), 'page should link the manifest')

@test
async def tiles_add_edit_delete_and_persist(c):
    pg = await c.page()
    await add_tile(pg, 'eat'); await add_tile(pg, 'drink'); await add_tile(pg, 'park')
    ok(await labels(pg) == 'eat,drink,park', await labels(pg))
    await pg.locator('#grid .tile', has_text='drink').click()
    await pg.fill('#tLabel', 'juice'); await pg.click('#tSave'); await pg.wait_for_timeout(100)
    await pg.locator('#grid .tile', has_text='park').click(); await pg.click('#tDelete'); await pg.wait_for_timeout(150)
    ok(await labels(pg) == 'eat,juice', await labels(pg))
    await pg.reload(); await pg.wait_for_function('typeof state!=="undefined"&&state')
    ok(await labels(pg) == 'eat,juice', 'tiles should survive a reload: ' + await labels(pg))
    ok(not pg.errors, pg.errors)

@test
async def tile_tap_speaks_label_without_recording(c):
    pg = await c.page()
    await add_tile(pg, 'hello'); await pg.click('#editBtn')
    await ev(pg, '(()=>{window.said=[];speechSynthesis.speak=u=>said.push(u.text);})()')
    await pg.locator('#grid .tile', has_text='hello').click()
    ok(await ev(pg, 'said') == ['hello'], await ev(pg, 'said'))

@test
async def silent_tiles_marked_in_edit_mode(c):
    pg = await c.page()
    await add_tile(pg, 'quiet')
    ok(await pg.locator('#grid .tile.silent').count() == 1, 'a tile with no recording should be tagged in edit mode')

@test
async def boards_create_switch_and_link(c):
    pg = await c.page()
    await add_tile(pg, 'eat')
    pg.prompt_text = 'Food'
    await pg.click('.chip.add'); await pg.wait_for_timeout(150)
    ok(await ev(pg, 'cur().name') == 'Food', await ev(pg, 'cur().name'))
    await add_tile(pg, 'apple')
    await pg.locator('.chip', has_text='Home').click()
    await pg.locator('#grid .tile', has_text='eat').click()
    await pg.select_option('#tLink', label='Food'); await pg.click('#tSave'); await pg.wait_for_timeout(100)
    await pg.click('#editBtn')
    await ev(pg, '(()=>{speechSynthesis.speak=()=>{};})()')
    await pg.locator('#grid .tile', has_text='eat').click(); await pg.wait_for_timeout(100)
    ok(await ev(pg, 'cur().name') == 'Food', 'a linked tile should open its board')

@test
async def board_chips_all_fit_on_a_phone(c):
    # Three boards on a 390 px phone with the widest sync label. Edit mode lists every board, each fully on screen,
    # with its whole name and clear of the buttons. Play mode shows only a Home button, on one line with the buttons.
    pg = await c.page()
    await editing(pg)
    for name in ('Bathroom', 'Breakfast'):
        pg.prompt_text = name
        await pg.click('.chip.add'); await pg.wait_for_timeout(150)
    for mode in ('edit', 'play'):
        if mode == 'play': await pg.click('#editBtn')
        await ev(pg, "setSyncState('auth')")
        await pg.wait_for_timeout(100)
        boxes = await ev(pg, """()=>{const r=e=>{const b=e.getBoundingClientRect();return {l:b.left,r:b.right,t:b.top,b:b.bottom};};
          return {w:document.documentElement.clientWidth,scroll:document.documentElement.scrollWidth-document.documentElement.clientWidth,
            btns:[...document.querySelectorAll('header .hbtn')].filter(e=>!e.hidden).map(e=>[e.textContent,r(e)]),
            chips:[...document.querySelectorAll('#chips .chip')].map(e=>({t:e.textContent,b:r(e),sw:e.scrollWidth,cw:e.clientWidth}))};}""")
        names = [x['t'] for x in boxes['chips']]
        ok(names == (['Home', 'Bathroom', 'Breakfast', '+ Board', '+ First / Then'] if mode == 'edit' else ['⌂ Home']), f"{mode}: {names}")
        ok(boxes['scroll'] <= 0, f"{mode}: the page should not scroll sideways ({boxes['scroll']} px)")
        for ch in boxes['chips']:
            b = ch['b']
            ok(b['l'] >= 0 and b['r'] <= boxes['w'], f"{mode}: chip {ch['t']} runs off the screen: {b}")
            ok(ch['sw'] <= ch['cw'] + 1, f"{mode}: chip {ch['t']} has its name cut short: {ch['sw']} > {ch['cw']}")
            for name, o in boxes['btns']:
                ok(b['r'] <= o['l'] or o['r'] <= b['l'] or b['b'] <= o['t'] or o['b'] <= b['t'], f"{mode}: chip {ch['t']} overlaps {name}")
                if mode == 'play': ok(abs(b['t'] - o['t']) < 3, f"play: Home and {name} should share one line")
        await c.shot(pg, f'chips-{mode}')

@test
async def play_mode_opens_boards_from_tiles_and_goes_home(c):
    # Play mode has no board list: a linked tile opens its board, and the Home button (shown only off the
    # first board) goes back. Every board is still listed in edit mode.
    pg = await c.page()
    await add_tile(pg, 'eat')
    pg.prompt_text = 'Food'
    await pg.click('.chip.add'); await pg.wait_for_timeout(150)
    await pg.locator('.chip', has_text='Home').click()
    await pg.locator('#grid .tile', has_text='eat').click()
    await pg.select_option('#tLink', label='Food'); await pg.click('#tSave'); await pg.wait_for_timeout(100)
    await pg.click('#editBtn')
    await ev(pg, '(()=>{speechSynthesis.speak=()=>{};})()')
    ok(await pg.locator('#chips .chip').count() == 0, 'no board buttons on the first board in play mode')
    await pg.locator('#grid .tile', has_text='eat').click(); await pg.wait_for_timeout(100)
    ok(await ev(pg, 'cur().name') == 'Food', 'a linked tile should open its board')
    ok(await ev(pg, '[...document.querySelectorAll("#chips .chip")].map(e=>e.textContent).join()') == '⌂ Home', 'only Home shows off the first board')
    await pg.click('.chip.home'); await pg.wait_for_timeout(100)
    ok(await ev(pg, 'cur().name') == 'Home', 'Home should go back to the first board')
    await pg.click('#editBtn')
    ok(await pg.locator('#chips .chip').count() == 4, 'edit mode lists every board plus + Board and + First / Then')

@test
async def columns_setting(c):
    pg = await c.page()
    await editing(pg); await pg.click('#boardBtn')
    await pg.locator('#bCols').fill('6'); await pg.click('#bDone')
    ok(await ev(pg, 'getComputedStyle(document.querySelector("#grid")).getPropertyValue("--cols").trim()') == '6', 'grid should use 6 columns')

@test
async def reorder_by_drag(c):
    pg = await c.page(dev=LAPTOP)
    for w in ['one', 'two', 'three']: await add_tile(pg, w)
    await pg.locator('#grid .tile', has_text='three').drag_to(pg.locator('#grid .tile', has_text='one'))
    await pg.wait_for_timeout(300)
    ok((await labels(pg)).startswith('three'), 'dragging should reorder: ' + await labels(pg))
    ok(await ev(pg, 'cur().orderAt>0'), 'a reorder should be timestamped for sync')

# ---------------- colours ----------------

@test
async def word_types_set_colours(c):
    pg = await c.page()
    want = {'eat': ('Actions', '#8ce99a'), 'Dad': ('People', '#ffe066'), 'what': ('Questions', '#d0bfff'), 'more': ('Little words', '#ffffff')}
    for w, (t, _) in want.items(): await add_tile(pg, w, wtype=t)
    got = await ev(pg, 'Object.fromEntries(cur().tiles.map(t=>[t.label,[t.type,t.color]]))')
    for w, (t, col) in want.items(): ok(got[w][1] == col and got[w][0], f'{w}: {got[w]}')
    await c.shot(pg, 'word-types')

@test
async def dark_tiles_get_white_text(c):
    pg = await c.page()
    await add_tile(pg, 'night', color_idx=3)   # #3a3a3a
    col = await ev(pg, 'getComputedStyle(document.querySelector(".tile")).color')
    ok(col == 'rgb(255, 255, 255)', col)

# ---------------- recordings ----------------

@test
async def trim_finds_speech_and_ignores_tap(c):
    pg = await c.page()
    r = await ev(pg, '''async()=>{const sr=48000,s=new Float32Array(sr*3);
      for(let i=0;i<s.length;i++)s[i]=(Math.random()-.5)*0.004;
      for(let i=Math.round(sr*0.05);i<sr*0.06;i++)s[i]+=0.5*Math.sin(i);                // 10 ms button tap
      for(let i=sr*1.2;i<sr*1.8;i++)s[i]+=0.3*Math.sin(2*Math.PI*180*i/sr);             // 0.6 s of "speech"
      const t=await trimAudio(encodeWav(s,sr));return [t.before,t.after,t.blob.type];}''')
    ok(abs(r[0] - 3) < 0.01 and 0.75 < r[1] < 0.9 and r[2] == 'audio/wav', r)

@test
async def trim_keeps_silent_clip(c):
    pg = await c.page()
    r = await ev(pg, 'async()=>await trimAudio(encodeWav(new Float32Array(48000),48000))')
    ok(r is None, 'a silent clip should be left as recorded')

@test
async def record_with_microphone(c):
    """End to end through MediaRecorder, with Chromium's fake microphone playing a file."""
    wav = os.path.join(HERE, 'out', 'fake-mic.wav'); os.makedirs(os.path.dirname(wav), exist_ok=True)
    tone_wav(wav, [(0.8, 0), (0.6, 0.4), (2.0, 0)])
    b = await c.pw.chromium.launch(args=['--use-fake-ui-for-media-stream', '--use-fake-device-for-media-stream',
                                         f'--use-file-for-fake-audio-capture={wav}%noloop'])
    try:
        pg = await c.page(browser=b)
        await editing(pg); await pg.click('.add-tile'); await pg.fill('#tLabel', 'go')
        await pg.click('#tRec'); await pg.wait_for_timeout(2600); await pg.click('#tRec')
        await pg.wait_for_function('/Trimmed|kept as recorded/.test(document.querySelector("#tAudStatus").textContent)', timeout=10000)
        msg = await pg.text_content('#tAudStatus')
        m = re.search(r'Trimmed ([\d.]+)s → ([\d.]+)s', msg); ok(m, msg)
        ok(float(m.group(1)) >= 2 and 0.4 <= float(m.group(2)) <= 1.4, msg)
        await pg.click('#tSave'); await pg.wait_for_timeout(150)
        tid = (await tile_ids(pg))[0]
        ok(await ev(pg, 'async t=>(await mediaGet(state.voice[t])).type', tid) == 'audio/wav', 'saved recording should be the trimmed WAV')
        ok(not await ev(pg, 'cur().tiles[0].audioId'), 'recordings must not be stored on the (shared) tile')
    finally:
        await b.close()

@test
async def old_recordings_migrate_to_personal_list(c):
    old = {'boards': [{'id': 'home', 'name': 'Home', 'cols': 4,
                       'tiles': [{'id': 't1', 'label': 'eat', 'audioId': 'oldaud', 'updatedAt': 1}]}], 'current': 'home'}
    pg = await c.page(storage=old)
    r = await ev(pg, '({voice:state.voice,onTile:"audioId" in cur().tiles[0],pending:state.voiceMeta.t1?.pending})')
    ok(r == {'voice': {'t1': 'oldaud'}, 'onTile': False, 'pending': True}, r)
    ok(await voice_text(pg, 't1') == 'old-voice', 'the recording itself should be kept')

# ---------------- symbols and picture editor ----------------

@test
async def symbol_search_results_scroll_above_credit(c):
    pg = await c.page()
    await editing(pg); await pg.click('.add-tile'); await pg.fill('#tLabel', 'park')
    await pg.click('#tSymBtn'); await pg.click('#symGo')
    await pg.wait_for_function('document.querySelectorAll("#symResults button").length===24')
    r = await ev(pg, '''(()=>{const g=document.querySelector("#symResults"),h=document.querySelector("#symPanel .hint");
      return {scrolls:g.scrollHeight>g.clientHeight,gap:h.getBoundingClientRect().top-g.getBoundingClientRect().bottom}})()''')
    ok(r['scrolls'] and r['gap'] >= -0.5, r)
    await pg.locator('#symResults button').first.click(); await pg.wait_for_timeout(200)
    ok(await ev(pg, 'draft.img.kind') == 'blob', 'picking a symbol should keep a local copy of it')
    await c.shot(pg, 'symbol-picked')

@test
async def picture_editor_crop_rotate_square(c):
    pg = await c.page()
    await editing(pg); await pg.click('.add-tile'); await pg.fill('#tLabel', 'park')
    await pg.set_input_files('#fileImg', files=[{'name': 'photo.png', 'mimeType': 'image/png', 'buffer': png(1200, 600)}])
    await pg.wait_for_selector('#tImgEdit:not([hidden])')
    await pg.click('#tImgEdit'); await pg.wait_for_selector('.cropper-container'); await pg.wait_for_timeout(200)
    await pg.click('#cropSquare'); await pg.click('[data-act=rotR]'); await pg.click('[data-act=in]')
    await c.shot(pg, 'crop')
    await pg.click('#cropApply'); await pg.wait_for_timeout(300)
    dims = await ev(pg, 'async()=>{const b=await createImageBitmap(draft.img.value);return [b.width,b.height]}')
    ok(dims == [512, 512], dims)   # Cropper's own maxWidth gave 256 on rotated images; we scale ourselves
    await pg.click('#tImgEdit'); await pg.wait_for_selector('.cropper-container')
    ok(await pg.get_attribute('#cropSquare', 'aria-pressed') == 'true', 'reopening should remember the square crop')
    await pg.click('#cropCancel'); await pg.click('#tSave'); await pg.wait_for_timeout(150)
    ok(await ev(pg, '!!cur().tiles[0].imageId'), 'edited picture should be saved')

@test
async def take_photo_opens_camera(c):
    pg = await c.page()
    await editing(pg); await pg.click('.add-tile'); await pg.fill('#tLabel', 'dog')
    ok(await pg.get_attribute('#fileCam', 'capture') == 'environment', 'camera input should ask for the back camera')
    async with pg.expect_file_chooser() as fc: await pg.click('#tCam')
    chooser = await fc.value
    ok(await chooser.element.get_attribute('id') == 'fileCam', 'Take photo should open the camera input')
    await chooser.set_files(files=[{'name': 'snap.png', 'mimeType': 'image/png', 'buffer': png(800, 600)}])
    await pg.wait_for_selector('.cropper-container')
    ok(await ev(pg, 'document.querySelector("#cropDlg").open'), 'a camera photo should open the picture editor straight away')
    await pg.click('#cropSquare'); await pg.click('#cropApply'); await pg.wait_for_timeout(300)
    ok(await ev(pg, 'async()=>{const b=await createImageBitmap(draft.img.value);return b.width===b.height}'), 'the crop should apply')
    await pg.click('#tSave'); await pg.wait_for_timeout(150)
    ok(await ev(pg, '!!cur().tiles[0].imageId'), 'a camera photo should be saved on the tile')

@test
async def gallery_photo_does_not_open_editor(c):
    pg = await c.page()
    await editing(pg); await pg.click('.add-tile')
    await pg.set_input_files('#fileImg', files=[{'name': 'p.png', 'mimeType': 'image/png', 'buffer': png(600, 400)}])
    await pg.wait_for_selector('#tPrev.editable'); await pg.wait_for_timeout(300)
    ok(not await ev(pg, 'document.querySelector("#cropDlg").open'), 'a gallery pick should not open the editor by itself')

@test
async def tap_picture_to_edit(c):
    pg = await c.page()
    await editing(pg); await pg.click('.add-tile'); await pg.fill('#tLabel', 'park')
    ok('editable' not in (await pg.get_attribute('#tPrev', 'class')), 'no picture: preview should not be editable')
    await pg.click('#tPrev'); await pg.wait_for_timeout(200)
    ok(not await ev(pg, 'document.querySelector("#cropDlg").open'), 'tapping an empty preview should do nothing')
    await pg.set_input_files('#fileImg', files=[{'name': 'photo.png', 'mimeType': 'image/png', 'buffer': png(600, 400)}])
    await pg.wait_for_selector('#tPrev.editable')
    await pg.click('#tPrev'); await pg.wait_for_selector('.cropper-container')
    ok(await ev(pg, 'document.querySelector("#cropDlg").open'), 'tapping the picture should open the editor')
    await c.shot(pg, 'tap-to-edit')

@test
async def move_and_copy_tiles_between_boards(c):
    pg = await c.page()
    await add_tile(pg, 'eat'); await add_tile(pg, 'drink'); await add_tile(pg, 'park')
    eat, drink, park = await tile_ids(pg)
    await set_voice(pg, eat, 'eat-voice'); await set_voice(pg, park, 'park-voice')
    pg.prompt_text = 'Food'; await pg.click('.chip.add')
    await pg.locator('.chip', has_text='Home').click(); await editing(pg)
    # move "eat": same tile, so the recording comes too
    await pg.locator('#grid .tile', has_text='eat').click()
    ok(await pg.is_visible('#tMoveField'), 'move/copy should show for an existing tile')
    await pg.select_option('#tMoveTo', label='Food'); await pg.click('#tMove'); await pg.wait_for_timeout(150)
    ok(await labels(pg) == 'drink,park', 'moved tile should leave this board: ' + await labels(pg))
    ok(await pg.is_visible('#toast') and 'Moved' in await pg.text_content('#toast'), 'should confirm the move')
    # copy "park", with an edit made in the editor first
    await pg.locator('#grid .tile', has_text='park').click(); await pg.fill('#tLabel', 'playground')
    await pg.select_option('#tMoveTo', label='Food'); await pg.click('#tCopy'); await pg.wait_for_timeout(150)
    ok(await labels(pg) == 'drink,playground', 'copy keeps the original (with the edit): ' + await labels(pg))
    await pg.locator('.chip', has_text='Food').click()
    ok(await labels(pg) == 'eat,playground', await labels(pg))
    food = await ev(pg, 'cur().tiles.map(t=>t.id)')
    ok(food[0] == eat and await voice_text(pg, eat) == 'eat-voice', 'moved tile keeps its id and recording')
    ok(food[1] != park and await voice_text(pg, food[1]) == 'park-voice', 'copy gets a new id and a copy of my recording')
    await pg.reload(); await pg.wait_for_function('typeof state!=="undefined"&&state')
    ok(await ev(pg, 'state.boards.find(b=>b.name==="Food").tiles.map(t=>t.label).join()') == 'eat,playground', 'should persist')

@test
async def moved_tile_syncs_to_other_phones(c):
    me, partner = FakeDrive('me'), FakeDrive('partner')
    A = await phone(c, me); await add_tile(A, 'eat'); await add_tile(A, 'drink')
    A.prompt_text = 'Food'; await A.click('.chip.add'); await sync(A)
    home, food = await ev(A, 'state.boards.map(b=>b.drive.fileId)')
    for f in (home, food): me.share_to(partner, f)
    B = await phone(c, partner)
    for f in (home, food): await ev(B, 'id=>addRemoteBoard(id)', f)
    await A.locator('.chip', has_text='Home').click(); await editing(A)
    await A.locator('#grid .tile', has_text='eat').click(); await A.select_option('#tMoveTo', label='Food'); await A.click('#tMove')
    await A.wait_for_timeout(150); await sync(A); await sync(B)
    got = await ev(B, 'state.boards.map(b=>b.name+":"+b.tiles.map(t=>t.label).join("|")).sort().join(" ")')
    ok(got == 'Food:eat Home:drink', got)

@test
async def move_hidden_without_other_boards(c):
    pg = await c.page()
    await add_tile(pg, 'eat'); await pg.locator('#grid .tile', has_text='eat').click()
    ok(not await pg.is_visible('#tMoveField'), 'nothing to move to: hide the row')
    await pg.click('#tCancel'); await pg.click('.add-tile')
    ok(not await pg.is_visible('#tMoveField'), 'a new tile has nothing to move yet')

# ---------------- First / Then boards ----------------

def data_url(rgb): return 'data:image/png;base64,' + __import__('base64').b64encode(png(32, 32, rgb)).decode()
OLD_FT = [{'id': 'ft1', 'name': 'Bedtime', 'first': {'label': 'bath', 'image': data_url((255, 0, 0))}, 'then': {'label': 'story', 'image': None}},
          {'id': 'ft2', 'name': 'Park', 'first': {'label': 'shoes', 'image': None}, 'then': {'label': 'park', 'image': data_url((0, 0, 255))}}]

async def make_ft(pg, name='Morning'):
    await editing(pg); pg.prompt_text = name; await pg.click('.chip.ftadd'); await pg.wait_for_timeout(100)

@test
async def first_then_board_create_edit_and_use(c):
    pg = await c.page()
    await make_ft(pg)
    r = await ev(pg, '({kind:cur().kind,labels:cur().tiles.map(t=>t.label),add:!!document.querySelector(".add-tile")})')
    ok(r == {'kind': 'ft', 'labels': ['First', 'Then'], 'add': False}, r)
    await pg.locator('#grid .tile').first.click()
    ok(not await pg.is_visible('#tDelete') and not await pg.is_visible('#tMove'), 'the two halves cannot be deleted or moved away')
    await pg.fill('#tLabel', 'shoes'); await pg.click('#tSave'); await pg.wait_for_timeout(100)
    await pg.click('#boardBtn'); ok(not await pg.is_visible('#bColsField'), 'no columns setting'); await pg.click('#bDone')
    await pg.click('#editBtn')
    ok(await ev(pg, '[...document.querySelectorAll("#grid .eyebrow")].map(e=>e.textContent).join()') == 'FIRST,THEN', 'should show FIRST and THEN')
    ok(await ev(pg, 'getComputedStyle(document.querySelector("#grid")).flexDirection') == 'column', 'stacked on a phone held upright')
    box = await pg.locator('#grid .tile').first.bounding_box()
    ok(box['height'] > 250, 'halves should be big: ' + str(box))
    await ev(pg, '(()=>{window.said=[];speechSynthesis.speak=u=>said.push(u.text);})()')
    await pg.locator('#grid .tile').first.click()
    ok(await ev(pg, 'said') == ['shoes'], await ev(pg, 'said'))
    await c.shot(pg, 'first-then')
    await pg.set_viewport_size({'width': 780, 'height': 390}); await pg.wait_for_timeout(100)
    ok(await ev(pg, 'getComputedStyle(document.querySelector("#grid")).flexDirection') == 'row', 'side by side when turned sideways')
    ok(not pg.errors, pg.errors)

@test
async def first_then_half_from_an_existing_tile(c):
    pg = await c.page()
    await editing(pg); await pg.click('.add-tile'); await pg.fill('#tLabel', 'park')
    await pg.set_input_files('#fileImg', files=[{'name': 'p.png', 'mimeType': 'image/png', 'buffer': png(300, 200)}])
    await pg.wait_for_selector('#tPrev.editable'); await pg.locator('#tTypes button', has_text='Things').click()
    await pg.click('#tSave'); await pg.wait_for_timeout(150)
    park = (await tile_ids(pg))[0]; await set_voice(pg, park, 'park-voice')
    await make_ft(pg)
    await pg.locator('#grid .tile').nth(1).click()
    ok(await pg.is_visible('#tUseField'), 'First / Then halves should offer existing tiles')
    await pg.select_option('#tUse', label='park'); await pg.wait_for_function('document.querySelector("#tLabel").value==="park"')
    await pg.click('#tSave'); await pg.wait_for_timeout(150)
    then = await ev(pg, '(()=>{const t=cur().tiles[1];return {label:t.label,type:t.type,color:t.color,img:!!t.imageId,id:t.id}})()')
    ok(then['label'] == 'park' and then['type'] == 'things' and then['img'] and then['color'] == '#d3f1ea', then)
    ok(await voice_text(pg, then['id']) == 'park-voice', 'my recording should come with it')
    ok(await ev(pg, 'state.boards[0].tiles[0].imageId') != await ev(pg, 'cur().tiles[1].imageId'), 'the picture should be its own copy')
    await pg.locator('#grid .tile').nth(1).click(); await pg.fill('#tLabel', 'playground'); await pg.click('#tSave'); await pg.wait_for_timeout(100)
    ok(await ev(pg, 'state.boards[0].tiles[0].label') == 'park' and await voice_text(pg, park) == 'park-voice', 'the original tile is untouched')
    await pg.locator('.chip', has_text='Home').click(); await pg.locator('#grid .tile', has_text='park').click()
    ok(not await pg.is_visible('#tUseField'), 'normal boards do not show the picker')

@test
async def first_then_boards_are_marked(c):
    pg = await c.page()
    pg.prompt_text = 'Bath'; await editing(pg); await pg.click('.chip.add')       # a normal board
    await make_ft(pg, 'Bath time')
    await pg.locator('.chip', has_text='Home').click()
    marks = await ev(pg, '[...document.querySelectorAll("#chips .chip")].map(c=>c.textContent)')
    ok('Bath time1→2' in marks and 'Bath' in marks, 'the First / Then tab should carry the 1→2 mark: ' + str(marks))
    await pg.click('.add-tile'); await pg.fill('#tLabel', 'bath')
    opts = await ev(pg, '[...document.querySelectorAll("#tLink option")].map(o=>o.textContent)')
    ok('Bath time (First → Then)' in opts and 'Bath' in opts, opts)
    await pg.select_option('#tLink', label='Bath time (First → Then)'); await pg.click('#tSave'); await pg.wait_for_timeout(100)
    badge = pg.locator('#grid .tile', has_text='bath').locator('.badge')
    ok(await badge.text_content() == '1→2' and 'ft' in await badge.get_attribute('class'), 'a tile opening a First / Then board shows 1→2')
    await pg.click('.add-tile'); await pg.fill('#tLabel', 'tub')
    await pg.select_option('#tLink', label='Bath'); await pg.click('#tSave'); await pg.wait_for_timeout(100)
    ok(await pg.locator('#grid .tile', has_text='tub').locator('.badge').text_content() == '▸', 'normal boards keep the ▸')

@test
async def link_tile_can_open_without_sound(c):
    pg = await c.page()
    pg.prompt_text = 'Food'; await editing(pg); await pg.click('.chip.add'); await pg.locator('.chip', has_text='Home').click()
    await pg.click('.add-tile'); await pg.fill('#tLabel', 'food')
    ok(not await pg.is_visible('#tQuietField'), 'the switch only shows once the tile opens a board')
    await pg.select_option('#tLink', label='Food')
    ok(await pg.is_visible('#tQuietField'), 'the switch should show for a tile that opens a board')
    await pg.check('#tQuiet'); await pg.click('#tSave'); await pg.wait_for_timeout(100)
    ok(await ev(pg, 'cur().tiles[0].quiet') is True, 'should be saved on the tile')
    ok(await pg.locator('#grid .tile.silent').count() == 0, 'a deliberately silent tile needs no "no sound" reminder')
    await pg.click('#editBtn')
    await ev(pg, '(()=>{window.said=[];speechSynthesis.speak=u=>said.push(u.text);})()')
    await pg.locator('#grid .tile', has_text='food').click(); await pg.wait_for_timeout(100)
    ok(await ev(pg, 'said') == [] and await ev(pg, 'cur().name') == 'Food', 'should open the board without speaking')
    await pg.click('.chip.home'); await pg.click('#editBtn'); await pg.locator('#grid .tile', has_text='food').click()
    ok(await pg.is_checked('#tQuiet'), 'the switch should show its saved state')
    await pg.uncheck('#tQuiet'); await pg.click('#tSave'); await pg.click('#editBtn')
    await pg.locator('#grid .tile', has_text='food').click(); await pg.wait_for_timeout(100)
    ok(await ev(pg, 'said') == ['food'], 'turned off, it speaks again: ' + str(await ev(pg, 'said')))

@test
async def first_then_boards_are_not_move_targets(c):
    pg = await c.page()
    await add_tile(pg, 'eat'); await make_ft(pg)
    await pg.locator('.chip', has_text='Home').click(); await pg.locator('#grid .tile', has_text='eat').click()
    ok(not await pg.is_visible('#tMoveField'), 'a First / Then board has no room for more tiles')

@test
async def first_then_copy_a_half_to_a_normal_board(c):
    pg = await c.page()
    await make_ft(pg); await pg.locator('#grid .tile').first.click()
    ok(await pg.is_visible('#tCopy'), 'copying a half to a normal board is fine')
    await pg.select_option('#tMoveTo', label='Home'); await pg.click('#tCopy'); await pg.wait_for_timeout(150)
    ok(await ev(pg, 'state.boards[0].tiles.map(t=>t.label).join()') == 'First', await ev(pg, 'state.boards[0].tiles.length'))
    ok(len(await tile_ids(pg)) == 2, 'the First / Then board keeps both halves')

@test
async def first_then_app_boards_brought_in(c):
    pg = await c.page(local={'firstThenBoards.v1': json.dumps(OLD_FT)})
    ok(await pg.is_visible('#ftBanner') and '2 boards' in await pg.text_content('#ftBannerText'), await pg.text_content('#ftBannerText'))
    await pg.click('#ftImport'); await pg.wait_for_timeout(200)
    r = await ev(pg, 'state.boards.filter(b=>b.kind==="ft").map(b=>b.name+":"+b.tiles.map(t=>t.label+(t.imageId?"*":"")).join("|"))')
    ok(r == ['Bedtime:bath*|story', 'Park:shoes|park*'], r)
    ok(await ev(pg, 'async()=>(await mediaGet(state.boards[1].tiles[0].imageId)).size>0'), 'photos should come along')
    ok(not await pg.is_visible('#ftBanner'), 'banner should go once brought in')
    ok(await ev(pg, 'localStorage.getItem("firstThenBoards.v1")') is not None, 'the First/Then app keeps its own boards')
    await pg.reload(); await pg.wait_for_function('typeof state!=="undefined"&&state')
    ok(not await pg.is_visible('#ftBanner') and await ev(pg, 'state.boards.length') == 3, 'no banner or duplicates after a reload')

@test
async def first_then_banner_can_be_dismissed(c):
    pg = await c.page(local={'firstThenBoards.v1': json.dumps(OLD_FT)})
    await pg.click('#ftSkip'); await pg.wait_for_timeout(200); await pg.reload(); await pg.wait_for_function('typeof state!=="undefined"&&state')
    ok(not await pg.is_visible('#ftBanner') and await ev(pg, 'state.boards.length') == 1, 'dismissed should stay dismissed')

@test
async def first_then_backup_file_adds_boards(c):
    pg = await c.page()
    await add_tile(pg, 'eat')
    path = os.path.join(OUT, 'first-then-backup.json'); os.makedirs(OUT, exist_ok=True)
    json.dump({'app': 'first-then', 'version': 1, 'boards': OLD_FT}, open(path, 'w'))
    await editing(pg); await pg.click('#boardBtn'); await pg.set_input_files('#fileImport', path); await pg.wait_for_timeout(300)
    ok(await ev(pg, 'state.boards.map(b=>b.name).join()') == 'Home,Bedtime,Park', 'should add, not replace: ' + await ev(pg, 'state.boards.map(b=>b.name).join()'))
    ok(await ev(pg, 'state.boards[0].tiles[0].label') == 'eat', 'existing boards untouched')

@test
async def first_then_board_syncs_as_first_then(c):
    me = FakeDrive('me')
    A = await phone(c, me); await add_tile(A, 'eat'); await make_ft(A, 'Bath'); await sync(A)
    A2 = await phone(c, me); await sync(A2)
    ok(await ev(A2, 'state.boards.find(b=>b.name==="Bath")?.kind') == 'ft', 'kind should travel through Drive')
    await editing(A2); await A2.locator('.chip', has_text='Bath').click()
    await A2.locator('#grid .tile').nth(1).click(); await A2.fill('#tLabel', 'bed'); await A2.click('#tSave')
    await A2.wait_for_timeout(100); await sync(A2); await sync(A)
    r = await ev(A, '(()=>{const b=state.boards.find(b=>b.name==="Bath");return b.kind+":"+b.tiles.map(t=>t.label).join("|")})()')
    ok(r == 'ft:First|bed', 'kind should survive a merge: ' + r)

# ---------------- video ----------------

CLIP = os.path.join(HERE, 'fixtures', 'clip-720p-3s.webm')   # 3 s, 1280×720, with a tone (made with ffmpeg)
SPEAK_STUB = '(()=>{window.said=[];speechSynthesis.speak=u=>{said.push(u.text);setTimeout(()=>u.onend&&u.onend(),10);};})()'

async def add_video_tile(pg, label='go', say=True):
    await editing(pg); await pg.click('.add-tile'); await pg.fill('#tLabel', label)
    await pg.set_input_files('#fileVid', CLIP)
    await pg.wait_for_function('/New video ready/.test(document.querySelector("#tVidStatus").textContent)', timeout=30000)
    if not say: await pg.uncheck('#tVidSay')
    await pg.click('#tSave'); await pg.wait_for_function('!document.querySelector("#tileDlg").open')
    return (await tile_ids(pg))[-1]

@test
async def video_tile_add_and_play(c):
    pg = await c.page()
    await editing(pg); await pg.click('.add-tile'); await pg.fill('#tLabel', 'go')
    ok(await pg.is_visible('#tVidField') and not await pg.is_visible('#tVidPlay'), 'video section, no Play until there is a video')
    await pg.set_input_files('#fileVid', CLIP)
    await pg.wait_for_function('/New video ready/.test(document.querySelector("#tVidStatus").textContent)', timeout=30000)
    ok('(3 s)' in await pg.text_content('#tVidStatus'), await pg.text_content('#tVidStatus'))
    ok(await ev(pg, 'draft.img.kind') == 'blob', 'a frame of the video should become the picture')
    ok(await pg.is_checked('#tVidSay'), 'saying the word first is on by default')
    await pg.click('#tSave'); await pg.wait_for_timeout(150)
    t = await ev(pg, '(()=>{const t=cur().tiles[0];return {v:!!t.videoId,img:!!t.imageId,q:!!t.videoQuiet}})()')
    ok(t == {'v': True, 'img': True, 'q': False}, t)
    ok(await pg.locator('#grid .tile .vbadge').count() == 1, 'video tiles show ▶')
    await pg.click('#editBtn'); await ev(pg, SPEAK_STUB)
    await pg.locator('#grid .tile', has_text='go').click()
    await pg.wait_for_selector('#videoView:not([hidden])')
    ok(await ev(pg, 'said') == ['go'], 'the word should be said first')
    await pg.wait_for_function('!document.querySelector("#videoEl").paused', timeout=5000)
    await c.shot(pg, 'video-playing')
    await pg.wait_for_selector('#videoView[hidden]', state='attached', timeout=10000)   # closes by itself at the end
    ok(not pg.errors, pg.errors)

@test
async def video_without_saying_the_word(c):
    pg = await c.page()
    await add_video_tile(pg, 'go', say=False)
    ok(await ev(pg, 'cur().tiles[0].videoQuiet') is True, 'saved')
    ok(await pg.locator('#grid .tile.silent').count() == 0, 'no missing-recording reminder when the word is off')
    await pg.click('#editBtn'); await ev(pg, SPEAK_STUB)
    await pg.locator('#grid .tile', has_text='go').click(); await pg.wait_for_selector('#videoView:not([hidden])')
    ok(await ev(pg, 'said') == [], 'should not speak')
    await pg.click('#videoView'); await pg.wait_for_selector('#videoView[hidden]', state='attached')
    ok(await ev(pg, 'document.querySelector("#videoEl").paused'), 'a tap closes and stops the video')

@test
async def video_large_clips_are_shrunk(c):
    pg = await c.page()
    await ev(pg, '(()=>{VIDEO.keepBelow=0;})()')     # treat the test clip as "large"
    await editing(pg); await pg.click('.add-tile'); await pg.fill('#tLabel', 'go')
    await pg.set_input_files('#fileVid', CLIP)
    await pg.wait_for_function('/New video ready/.test(document.querySelector("#tVidStatus").textContent)', timeout=30000)
    r = await ev(pg, """async()=>{const b=draft.vid.value,v=document.createElement('video');v.src=URL.createObjectURL(b);
      await new Promise(r=>v.onloadedmetadata=r);return {w:v.videoWidth,h:v.videoHeight,size:b.size,type:b.type}}""")
    ok(r['w'] == 640 and r['h'] == 360 and r['type'].startswith('video/'), r)
    ok(r['size'] < 600000, 'about 1 MB per 10 s or less: ' + str(r['size']))

@test
async def video_too_long_is_refused(c):
    pg = await c.page()
    await ev(pg, '(()=>{VIDEO.maxSeconds=1;})()')
    await editing(pg); await pg.click('.add-tile'); await pg.set_input_files('#fileVid', CLIP)
    await pg.wait_for_function('/under a minute/.test(document.querySelector("#tVidStatus").textContent)', timeout=20000)
    ok(await ev(pg, 'draft.vid.kind') is None, 'nothing should be kept')

@test
async def video_copies_with_its_tile(c):
    pg = await c.page()
    vid_tile = await add_video_tile(pg)
    pg.prompt_text = 'Out'; await pg.click('.chip.add'); await pg.locator('.chip', has_text='Home').click()
    await pg.locator('#grid .tile', has_text='go').click(); await pg.select_option('#tMoveTo', label='Out'); await pg.click('#tCopy')
    await pg.wait_for_timeout(200)
    r = await ev(pg, 'async()=>{const a=state.boards[0].tiles[0],b=state.boards[1].tiles[0];return [a.videoId!==b.videoId,!!(await mediaGet(b.videoId))]}')
    ok(r == [True, True], 'a copy gets its own copy of the video: ' + str(r))

@test
async def drive_videos_are_separate_files(c):
    me = FakeDrive('me')
    A = await phone(c, me); await add_video_tile(A); await sync(A); await sync(A)
    vids = [f for f in me.files.values() if f['meta'].get('appProperties', {}).get('talkboard') == 'video']
    ok(len(vids) == 1 and vids[0]['meta']['mimeType'].startswith('video/') and len(vids[0]['body']) > 100000, 'one video file')
    folder = me.files[vids[0]['meta']['parents'][0]]['meta']['name']
    ok(folder == 'B/Chat – videos', folder)
    board = json.loads(me.board_files()[0]['body'])
    ok(len(me.board_files()[0]['body']) < 120000 and list(board['board']['videoFiles'].values()), 'the board only lists the video, it does not contain it')
    A2 = await phone(c, me); await sync(A2)            # same account, another phone
    tid = (await ev(A2, 'cur().tiles.map(t=>t.videoId)'))[0]
    ok(await ev(A2, 'async v=>(await mediaGet(v))?.size>100000', tid), 'the video should download on my other phone')
    await add_tile(A, 'eat'); await sync(A)
    ok(len([f for f in me.files.values() if f['meta'].get('appProperties', {}).get('talkboard') == 'video']) == 1, 'editing the board does not re-upload the video')

@test
async def drive_shared_videos_reach_the_partner(c):
    me, partner = FakeDrive('me'), FakeDrive('partner')
    A = await phone(c, me); await add_tile(A, 'eat'); await sync(A)
    await share_by_email(A, 'partner@example.com')
    home = await ev(A, 'cur().drive.fileId'); me.share_to(partner, home)
    B = await phone(c, partner); await ev(B, 'id=>addRemoteBoard(id)', home)
    await add_video_tile(A); await sync(A); await sync(A)
    vfile = list((await ev(A, 'cur().videoFiles')).values())[0]
    ok([p['emailAddress'] for p in me.files[vfile].get('perms', [])] == ['partner@example.com'], 'a new video is shared with the board\'s people')
    await sync(B)
    ok(await B.is_visible('#addBanner') and 'A new video was shared with you' in await B.text_content('#addBanner'), await B.text_content('#addBanner'))
    me.share_to(partner, vfile); await sync(B)        # the partner picks it once in Google's picker
    tid = await ev(B, 'cur().tiles.find(t=>t.videoId).videoId')
    ok(await ev(B, 'async v=>!!(await mediaGet(v))', tid) and not await B.is_visible('#addBanner'), 'video arrives, banner goes')
    await share_by_email(A, 'aide@example.com')
    ok(vfile in me.notified[-1][1], 'the share link includes the video so it is picked in the same step')

@test
async def drive_replacing_a_video_trashes_the_old_file(c):
    me = FakeDrive('me')
    A = await phone(c, me); await add_video_tile(A); await sync(A); await sync(A)
    old = list((await ev(A, 'cur().videoFiles')).values())[0]
    await editing(A); await A.locator('#grid .tile', has_text='go').click(); await A.click('#tVidRemove'); await A.click('#tSave')
    await A.wait_for_timeout(150); await sync(A)
    ok(me.files[old].get('trashed'), 'the removed video should go to Drive\'s trash')

# ---------------- backup file ----------------

@test
async def export_then_import_restores_everything(c):
    pg = await c.page()
    await add_tile(pg, 'eat'); tid = (await tile_ids(pg))[0]
    await set_voice(pg, tid, 'my-voice')
    await editing(pg); await pg.click('#boardBtn')
    async with pg.expect_download() as dl: await pg.click('#bExport')
    path = await (await dl.value).path()
    pg2 = await c.page()
    await editing(pg2); await pg2.click('#boardBtn'); await pg2.set_input_files('#fileImport', path)
    await pg2.wait_for_function('cur().tiles.length===1')
    ok(await labels(pg2) == 'eat' and await voice_text(pg2, tid) == 'my-voice', 'import should bring back tiles and recordings')

# ---------------- Google Drive (fake) ----------------

async def phone(c, drive, **kw):
    pg = await c.page(drive=drive, **kw)
    return pg

async def save_board_to_drive(pg):
    await ev(pg, 'saveToDrive()'); return await ev(pg, 'cur().drive.fileId')

@test
async def drive_boards_merge_between_people(c):
    me, partner = FakeDrive('me'), FakeDrive('partner')
    A = await phone(c, me)
    for w in ['eat', 'drink', 'park']: await add_tile(A, w)
    fid = await save_board_to_drive(A)
    ok(me.board_files(), 'saving should create a Drive file')
    me.share_to(partner, fid)
    B = await phone(c, partner)
    await ev(B, 'id=>addRemoteBoard(id)', fid)
    ok(await labels(B) == 'eat,drink,park', await labels(B))
    # at the same time: A renames a tile, B deletes one and adds one
    await A.locator('#grid .tile', has_text='drink').click(); await A.fill('#tLabel', 'juice'); await A.click('#tSave')
    await editing(B); await B.locator('#grid .tile', has_text='park').click(); await B.click('#tDelete'); await B.wait_for_timeout(100)
    await add_tile(B, 'more')
    await sync(A); await sync(B); await sync(A)
    ok(await labels(A) == await labels(B) == 'eat,juice,more', (await labels(A), await labels(B)))
    await ev(B, 'async()=>{const b=cur();b.tiles.reverse();b.orderAt=Date.now();markDirty(b);await save();await syncAll(false);}')
    await sync(A)
    ok(await labels(A) == 'more,juice,eat', 'reorder should sync: ' + await labels(A))
    ok(await ev(A, 'syncState') == 'ok' and not await ev(A, 'cur().drive.dirty'), await ev(A, 'syncState'))

@test
async def drive_view_only_board(c):
    me, therapist = FakeDrive('me'), FakeDrive('therapist')
    A = await phone(c, me); await add_tile(A, 'help'); fid = await save_board_to_drive(A)
    me.share_to(therapist, fid, can_edit=False)
    T = await phone(c, therapist); await ev(T, 'id=>addRemoteBoard(id)', fid)
    await editing(T)
    ok(await ev(T, 'ro()') and await T.locator('.add-tile').count() == 0 and await T.is_visible('#roNote'), 'view-only board should block editing')
    v = me.files[fid]['version']; await sync(T)
    ok(me.files[fid]['version'] == v, 'a view-only phone must never upload')

@test
async def drive_share_by_email(c):
    me = FakeDrive('me')
    A = await phone(c, me); await add_tile(A, 'eat'); await save_board_to_drive(A)
    await editing(A); await A.click('#boardBtn')
    await A.fill('#bShareEmail', 'aide@example.com'); await A.select_option('#bShareRole', 'writer'); await A.click('#bShareGo')
    await A.wait_for_function('/Shared with/.test(document.querySelector("#bDriveStatus").textContent)')
    ok(me.perms == [{'role': 'writer', 'type': 'user', 'emailAddress': 'aide@example.com'}], me.perms)

@test
async def drive_never_uploads_recordings_in_boards(c):
    me, partner = FakeDrive('me'), FakeDrive('partner')
    A = await phone(c, me); await add_tile(A, 'eat'); await add_tile(A, 'drink')
    t1, t2 = await tile_ids(A)
    await set_voice(A, t1, 'daves-voice')
    fid = await save_board_to_drive(A)
    saved = json.loads(me.files[fid]['body'])
    ok(not [k for k, v in saved['media'].items() if not v.startswith('data:image/')], 'board file must not contain recordings')
    ok(not any('audioId' in t for t in saved['board']['tiles']), 'board tiles must not point at recordings')
    me.share_to(partner, fid)
    B = await phone(c, partner); await ev(B, 'id=>addRemoteBoard(id)', fid)
    ok(await ev(B, 'Object.keys(state.voice).length') == 0, 'partner should not get my recordings')
    v = me.files[fid]['version']
    await editing(B); await B.locator('#grid .tile', has_text='drink').click()
    await ev(B, 'draft.aud={kind:"blob",value:new Blob(["partner-voice"])}'); await B.click('#tSave'); await B.wait_for_timeout(100)
    ok(not await ev(B, 'cur().drive.dirty'), 're-recording alone should not touch the shared board')
    await sync(B); await sync(A)
    ok(me.files[fid]['version'] == v, 'board file should be unchanged by a recording')
    ok(await voice_text(A, t1) == 'daves-voice' and await voice_text(A, t2) is None, 'my recordings stay mine')
    ok(await voice_text(B, t2) == 'partner-voice', 'partner keeps theirs')

@test
async def drive_recording_backup_follows_me_to_a_new_phone(c):
    me = FakeDrive('me')
    A = await phone(c, me); await add_tile(A, 'eat'); tid = (await tile_ids(A))[0]
    await set_voice(A, tid, 'v1'); await sync(A)
    folders = [f['meta']['name'] for f in me.files.values() if 'folder' in f['meta'].get('mimeType', '')]
    ok(folders == ['B/Chat – my recordings (private)'], folders)
    ok([f['body'] for f in me.voice_files()] == [b'v1'], me.voice_files())
    A2 = await phone(c, me); await sync(A2)        # same Google account, new phone
    ok(await voice_text(A2, tid) == 'v1', 'new phone should restore the recording')
    await set_voice(A, tid, 'v2'); await sync(A); await sync(A2)
    ok(await voice_text(A2, tid) == 'v2' and len(me.voice_files()) == 1, 're-record should replace, not duplicate')
    await ev(A2, 'async t=>{await setVoice(t,null);await save();}', tid); await sync(A2); await sync(A)
    ok(me.voice_files() == [] and await voice_text(A, tid) is None, 'removal should follow too')

@test
async def drive_deleting_my_board_removes_it_everywhere(c):
    me, partner = FakeDrive('me'), FakeDrive('partner')
    A = await phone(c, me); await add_tile(A, 'eat'); tid = (await tile_ids(A))[0]
    await set_voice(A, tid, 'mine'); fid = await save_board_to_drive(A); await sync(A)
    me.share_to(partner, fid)
    B = await phone(c, partner); await ev(B, 'id=>addRemoteBoard(id)', fid)
    A.prompt_text = 'Other'; await A.click('.chip.add'); await A.locator('.chip', has_text='Home').click()
    await editing(A); await A.click('#boardBtn')
    ok(await A.text_content('#bDelete') == 'Delete this board', await A.text_content('#bDelete'))
    await A.click('#bDelete'); await A.wait_for_timeout(200); await sync(A)
    ok(me.files[fid].get('trashed'), 'my deleted board should go to Drive\'s trash')
    ok(await voice_text(A, tid) is None and me.voice_files() == [], 'a real delete removes my recordings too')
    await sync(A)
    ok('Home' not in await ev(A, 'state.boards.map(b=>b.name).join()'), 'a deleted board must not come back on the next sync')
    await sync(B)
    ok(await ev(B, 'state.boards.find(b=>b.name==="Home")?.drive.error') == 'gone', 'people I shared it with should see it is gone')

@test
async def drive_removing_a_shared_board_keeps_recordings(c):
    me, partner = FakeDrive('me'), FakeDrive('partner')
    A = await phone(c, me); await add_tile(A, 'eat'); tid = (await tile_ids(A))[0]
    fid = await save_board_to_drive(A); me.share_to(partner, fid)
    B = await phone(c, partner); await ev(B, 'id=>addRemoteBoard(id)', fid)
    await set_voice(B, tid, 'partner-voice'); await sync(B)
    B.prompt_text = 'Mine'; await editing(B); await B.click('.chip.add')
    await B.locator('.chip', has_text='Home').click(); await B.click('#boardBtn')
    ok(await B.text_content('#bDelete') == 'Remove this board from this phone', await B.text_content('#bDelete'))
    await B.click('#bDelete'); await B.wait_for_timeout(200); await sync(B); await sync(B)
    ok(not me.files[fid].get('trashed'), 'removing a board someone shared must not delete their file')
    ok(fid not in await ev(B, 'state.boards.map(b=>b.drive?.fileId).join()'), 'a removed shared board must not come back by itself')
    ok(await voice_text(B, tid) == 'partner-voice', 'removing a shared board keeps my recordings')
    await ev(B, 'id=>addRemoteBoard(id)', fid)
    ok(await ev(B, 'cur().name') == 'Home', 'adding it back on purpose should work')

@test
async def drive_every_board_syncs_automatically(c):
    me = FakeDrive('me')
    A = await phone(c, me)
    await add_tile(A, 'eat'); await sync(A)
    ok(len(me.board_files()) == 1, 'the first board should upload without a Save button')
    A.prompt_text = 'Food'; await A.click('.chip.add'); await add_tile(A, 'apple'); await sync(A)
    ok(len(me.board_files()) == 2, 'a new board should upload by itself')
    ok(all(f['meta'].get('appProperties', {}).get('talkboard') == 'board' for f in me.board_files()), 'board files should be tagged')
    A2 = await phone(c, me); await sync(A2)        # same account, a new phone
    names = await ev(A2, 'state.boards.map(b=>b.name).sort().join()')
    ok(names == 'Food,Home', 'my boards should appear on my other phone, without its empty starter board: ' + names)
    await editing(A2); await A2.locator('.chip', has_text='Food').click(); await add_tile(A2, 'pear'); await sync(A2); await sync(A)
    await editing(A); await A.locator('.chip', has_text='Food').click()
    ok(await labels(A) == 'apple,pear', await labels(A))
    ok(len(me.board_files()) == 2, 'no duplicate files')

@test
async def drive_older_board_files_get_tagged(c):
    me = FakeDrive('me')
    A = await phone(c, me); await add_tile(A, 'eat'); fid = await save_board_to_drive(A)
    me.files[fid]['meta'].pop('appProperties')    # as saved before tagging existed
    await sync(A)
    ok(me.files[fid]['meta'].get('appProperties', {}).get('talkboard') == 'board', 'an untagged board should be tagged on sync')

@test
async def drive_offline_and_expired_sign_in(c):
    me = FakeDrive('me')
    A = await phone(c, me); await add_tile(A, 'eat'); await save_board_to_drive(A)
    await A.context.set_offline(True); await sync(A)
    ok(await ev(A, 'syncState') == 'offline' and await A.text_content('#syncBtn') == '☁ Offline', await ev(A, 'syncState'))
    await A.context.set_offline(False); await A.wait_for_timeout(300); await sync(A)
    ok(await ev(A, 'syncState') == 'ok', await ev(A, 'syncState'))
    await ev(A, 'gToken=null'); await sync(A)
    ok(await ev(A, 'syncState') == 'auth' and await A.text_content('#syncBtn') == '☁ Reconnect', await ev(A, 'syncState'))

@test
async def drive_merge_rules(c):
    pg = await c.page()
    r = await ev(pg, '''(()=>{const L={id:"b",name:"Local",cols:4,metaAt:5,orderAt:1,deleted:{x:10},
        tiles:[{id:"a",label:"A-new",updatedAt:9},{id:"x",label:"X",updatedAt:3},{id:"l",label:"L",updatedAt:2}]};
      const R={id:"b",name:"Remote",cols:3,metaAt:1,orderAt:7,deleted:{},
        tiles:[{id:"r",label:"R",updatedAt:4},{id:"a",label:"A-old",updatedAt:2},{id:"x",label:"X",updatedAt:3}]};
      const m=mergeBoards(L,R);return {name:m.name,cols:m.cols,order:m.tiles.map(t=>t.label).join(",")}})()''')
    ok(r == {'name': 'Local', 'cols': 4, 'order': 'R,A-new,L'}, r)   # newest edit wins, deletes stick, newest order leads

# ---------------- staying signed in to Google ----------------
# Google's sign-in lasts an hour and a new one needs a popup, which only a tap can open.
# The app renews on the next tap instead of waiting for Reconnect, but never on a tile tap while talking.

async def gis_calls(pg): return await ev(pg, '__gis.calls.length')
async def gis_loaded(pg): await pg.wait_for_function('typeof tokenClient!=="undefined"&&tokenClient')

@test
async def sign_in_renews_on_next_tap_after_it_ends(c):
    me = FakeDrive('me')
    A = await c.page(drive=me, gis=True, expired=True)   # signed in over an hour ago
    await gis_loaded(A)
    await ev(A, "cur().tiles.push({id:'t1',label:'eat',updatedAt:1});render()")
    ok(await ev(A, 'syncState') == 'auth', 'with an ended sign-in, sync waits: ' + await ev(A, 'syncState'))
    await A.locator('#grid .tile', has_text='eat').click(); await A.wait_for_timeout(200)
    ok(await gis_calls(A) == 0, 'a tile tap while talking must not open Google\'s popup')
    await A.click('#editBtn'); await A.wait_for_function('syncState==="ok"')
    ok(await gis_calls(A) == 1, 'one tap elsewhere should renew sign-in once: %s' % await gis_calls(A))
    ok(await ev(A, '__gis.calls[0].prompt') == '', 'a returning person should not be asked to consent again')
    ok(await ev(A, 'gToken') == 'new1' and await A.text_content('#syncBtn') == '☁ Synced', await ev(A, 'gToken'))
    await A.click('#editBtn'); await A.wait_for_timeout(200)
    ok(await gis_calls(A) == 1, 'no popup while the new sign-in has time left')
    ok(not A.errors, A.errors)

@test
async def sign_in_renews_before_it_ends(c):
    me = FakeDrive('me')
    A = await phone(c, me, gis=True); await gis_loaded(A)
    await add_tile(A, 'eat'); await save_board_to_drive(A)
    await ev(A, 'gTokenExp=Date.now()+5*60000')   # 5 minutes left
    await A.click('#editBtn'); await A.wait_for_function('gToken==="new1"')
    ok(await gis_calls(A) == 1 and await ev(A, 'gTokenExp-Date.now()>50*60000'), 'should renew with minutes to spare')

@test
async def sign_in_remembers_account_for_next_time(c):
    me = FakeDrive('me')
    A = await c.page(drive=me, gis=True, expired=True); await gis_loaded(A)
    await A.click('#syncBtn'); await A.wait_for_function('localStorage.getItem("tb_gemail")')
    ok(await ev(A, 'localStorage.getItem("tb_gemail")') == 'me@example.com', 'should keep the account email on the phone')
    ok(await ev(A, '__gis.calls[0].hint') is None, 'nothing to hint the first time')
    await ev(A, 'gToken=null;gTokenExp=0'); await A.click('#editBtn'); await A.wait_for_function('__gis.calls.length===2')
    ok(await ev(A, '__gis.calls[1].hint') == 'me@example.com', 'later sign-ins should name the same account so Google can skip its chooser')
    ok(me.about_calls == 1, 'the email is read once: %s' % me.about_calls)

@test
async def sign_in_cancelled_does_not_nag(c):
    me = FakeDrive('me')
    A = await c.page(drive=me, gis=True, expired=True); await gis_loaded(A)
    await ev(A, "__gis.mode='cancel'")
    await A.click('#editBtn'); await A.wait_for_timeout(300)
    ok(await gis_calls(A) == 1 and await ev(A, 'syncState') == 'auth', 'a cancelled popup leaves Reconnect showing')
    await A.click('#editBtn'); await A.click('#editBtn'); await A.wait_for_timeout(300)
    ok(await gis_calls(A) == 1, 'after a cancel, taps should not keep opening the popup: %s' % await gis_calls(A))
    await ev(A, "__gis.mode='ok'"); await A.click('#syncBtn'); await A.wait_for_function('syncState==="ok"')
    ok(await gis_calls(A) == 2, 'Reconnect opens exactly one popup: %s' % await gis_calls(A))
    ok(not A.errors, A.errors)

@test
async def sign_in_ended_while_offline_waits(c):
    me = FakeDrive('me')
    A = await c.page(drive=me, gis=True, expired=True); await gis_loaded(A)
    await A.context.set_offline(True); await A.wait_for_timeout(100)
    await A.click('#editBtn'); await A.wait_for_timeout(200)
    ok(await gis_calls(A) == 0, 'no popup with no connection')

@test
async def drive_401_forgets_stored_token(c):
    me = FakeDrive('me')
    A = await phone(c, me); await add_tile(A, 'eat'); await save_board_to_drive(A)
    await A.context.route(re.compile(r'googleapis\.com'), lambda r: r.fulfill(status=401, body='{}'))
    await sync(A)
    ok(await ev(A, 'syncState') == 'auth', await ev(A, 'syncState'))
    ok(not await ev(A, 'localStorage.getItem("tb_token")'), 'a refused token should not come back after a reload')

async def linked_set(pg):
    """Home → Food → Snacks, each linked from a tile on the board before it."""
    await add_tile(pg, 'food'); pg.prompt_text = 'Food'; await pg.click('.chip.add'); await add_tile(pg, 'snack')
    pg.prompt_text = 'Snacks'; await pg.click('.chip.add'); await add_tile(pg, 'chips')
    await pg.locator('.chip', has_text='Food').click(); await pg.locator('#grid .tile', has_text='snack').click()
    await pg.select_option('#tLink', label='Snacks'); await pg.click('#tSave'); await pg.wait_for_timeout(100)
    await pg.locator('.chip', has_text='Home').click(); await pg.locator('#grid .tile', has_text='food').click()
    await pg.select_option('#tLink', label='Food'); await pg.click('#tSave'); await pg.wait_for_timeout(100)
    await sync(pg)
    return await ev(pg, '["Home","Food","Snacks"].map(n=>state.boards.find(b=>b.name===n).drive.fileId)')

async def share_by_email(pg, email, role='writer'):
    await editing(pg); await pg.locator('.chip', has_text='Home').click(); await pg.click('#boardBtn')
    await pg.fill('#bShareEmail', email); await pg.select_option('#bShareRole', role); await pg.click('#bShareGo')
    await pg.wait_for_function('/Shared with/.test(document.querySelector("#bDriveStatus").textContent)')
    await pg.click('#bDone')

@test
async def drive_sharing_a_board_shares_its_linked_boards(c):
    me = FakeDrive('me')
    A = await phone(c, me); home, food, snacks = await linked_set(A)
    await share_by_email(A, 'aide@example.com', 'reader')
    for f in (home, food, snacks):
        ok([(p['emailAddress'], p['role']) for p in me.files[f].get('perms', [])] == [('aide@example.com', 'reader')], (f, me.files[f].get('perms')))
    ok([n[0] for n in me.notified] == [home], 'only one email, for the board that was shared: ' + str(me.notified))
    ok(f'?add={home},{food},{snacks}' in me.notified[0][1] or f'?add={home},{snacks},{food}' in me.notified[0][1], me.notified[0][1])
    ok('plus the 2 boards it links to' in me.notified[0][1], me.notified[0][1])

@test
async def drive_partner_gets_linked_boards_from_the_link(c):
    me, partner = FakeDrive('me'), FakeDrive('partner')
    A = await phone(c, me); home, food, snacks = await linked_set(A)
    await share_by_email(A, 'partner@example.com')
    link = re.search(r'\?add=[\w,]+', me.notified[0][1]).group(0)
    me.share_to(partner, home)                    # opening the link grants the app the main board only
    B = await phone(c, partner, path=link)
    ok(await B.is_visible('#addBanner'), 'the share link should offer to add the boards')
    await ev(B, '(()=>{openPicker=async ids=>{window.__picked=ids;};})()')   # stands in for Google's picker
    await B.click('#addBanner button'); await B.wait_for_function('window.__picked')
    ok(sorted(await ev(B, '__picked')) == sorted([food, snacks]), 'the picker should offer the linked boards it could not open')
    for f in (food, snacks): me.share_to(partner, f)   # the partner selects them in the picker
    for f in await ev(B, '__picked'): await ev(B, 'id=>addRemoteBoard(id)', f)
    await ev(B, 'id=>addRemoteBoard(id)', home)
    ok(await ev(B, 'state.boards.map(b=>b.name).sort().join()') == 'Food,Home,Snacks', await ev(B, 'state.boards.map(b=>b.name).join()'))
    await ev(B, '(()=>{speechSynthesis.speak=()=>{};})()')
    await B.locator('#grid .tile', has_text='food').click(); await B.wait_for_timeout(100)
    ok(await ev(B, 'cur().name') == 'Food', 'the linked tile should open the shared linked board')

@test
async def drive_links_added_later_are_shared_too(c):
    me, partner = FakeDrive('me'), FakeDrive('partner')
    A = await phone(c, me); await add_tile(A, 'toys'); await sync(A)
    await share_by_email(A, 'partner@example.com')
    home = await ev(A, 'cur().drive.fileId'); me.share_to(partner, home)
    B = await phone(c, partner); await ev(B, 'id=>addRemoteBoard(id)', home)
    A.prompt_text = 'Toys'; await A.click('.chip.add'); await add_tile(A, 'car')
    await A.locator('.chip', has_text='Home').click(); await A.locator('#grid .tile', has_text='toys').click()
    await A.select_option('#tLink', label='Toys'); await A.click('#tSave'); await A.wait_for_timeout(100)
    await sync(A)
    toys = await ev(A, 'state.boards.find(b=>b.name==="Toys").drive.fileId')
    ok([p['emailAddress'] for p in me.files[toys].get('perms', [])] == ['partner@example.com'], 'a newly linked board should be shared with the same people')
    ok(len(me.notified) == 1, 'no extra emails for it')
    await sync(B)
    ok(await B.is_visible('#addBanner') and 'linked board' in await B.text_content('#addBanner'), 'partner should be offered the new linked board')
    me.share_to(partner, toys); await sync(B)     # once their app can open it, it arrives by itself
    ok('Toys' in await ev(B, 'state.boards.map(b=>b.name).join()') and not await B.is_visible('#addBanner'), 'the linked board should arrive and the banner go')

# ---------------- offline app ----------------

@test
async def opens_offline_after_first_visit(c):
    pg = await c.page(sw='allow')
    await ev(pg, 'navigator.serviceWorker.ready.then(()=>1)')
    await pg.reload(); await pg.wait_for_function('navigator.serviceWorker.controller')
    await add_tile(pg, 'still here')
    await pg.context.set_offline(True)
    await pg.reload(); await pg.wait_for_function('typeof state!=="undefined"&&state', timeout=15000)
    ok(await labels(pg) == 'still here', 'the app and its boards should open with no connection')

# ---------------- runner ----------------

async def main():
    srv = serve()
    url = f'http://127.0.0.1:{srv.server_address[1]}/'
    tests = [t for t in TESTS if not ONLY or ONLY in t.__name__]
    if SHARD: tests = tests[SHARD[0] - 1::SHARD[1]]
    fails = 0
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        for t in tests:
            c = Ctx(pw, browser, url); start = time.time()
            try:
                await asyncio.wait_for(t(c), 90)
                print(f'PASS  {t.__name__}  ({time.time() - start:.1f}s)')
            except Exception as e:
                fails += 1
                print(f'FAIL  {t.__name__}: {e!r}'[:2000])
                if not isinstance(e, AssertionError): traceback.print_exc()
            for ctx in list(browser.contexts): await ctx.close()
        await browser.close()
    srv.shutdown()
    print(f'\n{len(tests) - fails}/{len(tests)} passed')
    sys.exit(1 if fails else 0)

if __name__ == '__main__':
    asyncio.run(main())
