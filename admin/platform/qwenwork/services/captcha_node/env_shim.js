const fs = require('fs');
const vm = require('vm');
const https = require('https');
const http = require('http');
const crypto = require('crypto');
const { URL } = require('url');


function parseHTMLInto(parentEl, html) {
    // Simple stack-based tag parser supporting id, class, style, type, src
    const tagRe = /<\/?([a-zA-Z0-9-]+)([^>]*)>/g;
    const stack = [parentEl];
    let m;
    while ((m = tagRe.exec(html)) !== null) {
        const full = m[0], tag = m[1].toLowerCase(), attrs = m[2] || '';
        if (full.startsWith('</')) { if (stack.length > 1) stack.pop(); continue; }
        if (tag === 'script' || tag === 'style' || tag === 'img' && /\/>$/.test(full)) {
            // handled below generically
        }
        let el;
        if (tag === 'button') el = new parentEl.constructor('button');
        else el = new parentEl.constructor(tag);
        el.tagName = tag.toUpperCase(); el.nodeName = el.tagName;
        const attrRe = /([a-zA-Z_:][-a-zA-Z0-9_:.]*)\s*(?:=\s*["']([^"']*)["']|=\s*([^\s>]+))?/g;
        let a;
        while ((a = attrRe.exec(attrs)) !== null) {
            const k = a[1].toLowerCase(), v = a[2] !== undefined ? a[2] : (a[3] !== undefined ? a[3] : '');
            if (k === 'id') el.id = v;
            else if (k === 'class') el.className = v;
            else if (k === 'style') { el.style.cssText = v; }
            else el.setAttribute(k, v);
        }
        stack[stack.length - 1].appendChild(el);
        if (full.endsWith('/>') || ['img', 'br', 'input', 'meta', 'link', 'hr'].includes(tag)) continue;
        stack.push(el);
        if (tag === 'script') { if (stack.length > 1) stack.pop(); }
    }
}
function matchesSimple(el, sel) {
    if (!el || !el.tagName) return false;
    sel = sel.trim();
    // handle tag#id, tag.class1.class2, [attr=val], :not(...)
    const tagM = sel.match(/^[a-zA-Z0-9*]+/);
    if (tagM && tagM[0] !== '*' && el.tagName !== tagM[0].toUpperCase()) return false;
    const ids = [...sel.matchAll(/#([A-Za-z0-9_-]+)/g)].map(m => m[1]);
    for (const id of ids) if (el.id !== id) return false;
    const classes = [...sel.matchAll(/\.([A-Za-z0-9_-]+)/g)].map(m => m[1]);
    const elClasses = (el.className || '').split(/\s+/).filter(Boolean);
    for (const c of classes) if (!elClasses.includes(c)) return false;
    const attrM = [...sel.matchAll(/\[([^\]=]+)(?:=["']?([^"\]']+)["']?)?\]/g)];
    for (const a of attrM) {
        const val = el.getAttribute(a[1]);
        if (val === null) return false;
        if (a[2] !== undefined && val !== a[2]) return false;
    }
    return true;
}
function queryAll(root, selector, includeRoot = false) {
    selector = String(selector || '').trim();
    if (!selector) return [];
    // comma separated
    if (selector.includes(',')) {
        const out = [];
        for (const part of selector.split(',')) { for (const e of queryAll(root, part.trim(), includeRoot)) if (!out.includes(e)) out.push(e); }
        return out;
    }
    // descendant combinator (space or >)
    const tokens = selector.split(/\s+/).filter(Boolean);
    if (tokens.length > 1) {
        let current = [root];
        for (let i = 0; i < tokens.length; i++) {
            const next = [];
            for (const base of current) {
                const found = queryAll(base, tokens[i], false);
                for (const f of found) if (!next.includes(f)) next.push(f);
            }
            current = next;
        }
        return current;
    }
    const out = [];
    const walk = (n) => { for (const c of (n.children || [])) { if (matchesSimple(c, tokens[0])) out.push(c); walk(c); } };
    if (includeRoot && matchesSimple(root, tokens[0])) out.push(root);
    walk(root);
    return out;
}

function createCaptchaEnv(options = {}) {
    const cookies = new Map();
    const blobStore = new Map();
    let blobSeq = 1;
    const onLog = options.onLog || ((...a) => console.log(...a));
    const onNetwork = options.onNetwork || (() => {});
    const userAgent = options.userAgent || 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36';

    function httpReq(method, urlStr, headers = {}, body = null, _retry = 0) {
        return httpReqOnce(method, urlStr, headers, body).catch(err => {
            if (_retry < 3) return new Promise(r => setTimeout(r, 600 * (_retry + 1))).then(() => httpReq(method, urlStr, headers, body, _retry + 1));
            throw err;
        });
    }
    function httpReqOnce(method, urlStr, headers = {}, body = null) {
        return new Promise((resolve, reject) => {
            const u = new URL(urlStr);
            const mod = u.protocol === 'https:' ? https : http;
            const ck = [...cookies.entries()].map(([k, v]) => `${k}=${v}`).join('; ');
            const h = Object.assign({ 'User-Agent': userAgent }, headers);
            if (ck) h['Cookie'] = ck;
            const req = mod.request(u, { method, headers: h }, (res) => {
                const chunks = [];
                res.on('data', c => chunks.push(c));
                res.on('end', () => {
                    const setCk = res.headers['set-cookie'] || [];
                    for (const sc of setCk) {
                        const pair = sc.split(';')[0];
                        const eq = pair.indexOf('=');
                        if (eq > 0) cookies.set(pair.slice(0, eq).trim(), pair.slice(eq + 1).trim());
                    }
                    const buf = Buffer.concat(chunks);
                    resolve({ status: res.statusCode, headers: res.headers, text: buf.toString('utf8'), buf });
                });
            });
            req.on('error', reject);
            req.setTimeout(15000, () => { req.destroy(new Error('http timeout')); });
            if (body) {
                if (body instanceof ArrayBuffer) body = Buffer.from(body);
                req.write(body);
            }
            req.end();
        });
    }

    // --- DOM Class Hierarchy ---
    class Node {
        constructor() { this.childNodes = []; this.parentNode = null; this.nodeType = 1; }
        appendChild(c) { this.children.push(c); this.childNodes.push(c); c.parentNode = this; c.parentElement = this; handleAppend(c); return c; }
        insertBefore(c, ref) { this.children.unshift(c); this.childNodes.unshift(c); c.parentNode = this; c.parentElement = this; handleAppend(c); return c; }
        removeChild(c) { this.children = (this.children || []).filter(x => x !== c); this.childNodes = (this.childNodes || []).filter(x => x !== c); c.parentNode = null; return c; }
        cloneNode() { return makeElement(this.tagName || 'div'); }
        contains(n) { return false; }
        hasChildNodes() { return (this.childNodes || []).length > 0; }
        addEventListener(type, fn) { this._listeners = this._listeners || {}; (this._listeners[type] = this._listeners[type] || []).push(fn); }
        removeEventListener(type, fn) { if (this._listeners && this._listeners[type]) this._listeners[type] = this._listeners[type].filter(f => f !== fn); }
        dispatchEvent(ev) {
            ev.target = ev.target || this;
            ev.preventDefault = ev.preventDefault || function() { this.defaultPrevented = true; };
            ev.stopPropagation = ev.stopPropagation || function() { this._stop = true; };
            ev.stopImmediatePropagation = ev.stopImmediatePropagation || function() { this._stop = true; this._stopNow = true; };
            if (ev.timeStamp === undefined) ev.timeStamp = performance.now();
            const chain = [this];
            let p = this.parentNode;
            while (p) { chain.push(p); p = p.parentNode; }
            chain.push(document);
            for (const cur of chain) {
                ev.currentTarget = cur;
                (cur._listeners && cur._listeners[ev.type] || []).forEach(fn => { try { fn.call(cur, ev); } catch(e) {} });
                const inline = cur['on' + ev.type];
                if (typeof inline === 'function') { try { inline.call(cur, ev); } catch(e) {} }
                if (ev._stop) break;
            }
            if (!ev._stop && typeof windowListeners[ev.type] !== 'undefined') {
                ev.currentTarget = sandbox;
                (windowListeners[ev.type] || []).forEach(fn => { try { fn.call(sandbox, ev); } catch(e) {} });
            }
            return !ev.defaultPrevented;
        }
        get firstChild() { return this.childNodes[0] || null; }
        get nextSibling() { return null; }
        get nextElementSibling() { return null; }
        get previousSibling() { return null; }
    }
    class Element extends Node {
        constructor(tag = 'div') {
            super();
            this.tagName = tag.toUpperCase(); this.nodeName = this.tagName;
            this.children = []; this.childNodes = [];
            this.styleSheet = null; this.sheet = (tag === 'style' || tag === 'link') ? new sandboxStyleSheet() : null; this.style = new Proxy({}, { get(t, k) { if (k === 'setProperty' || k === 'removeProperty') return () => {}; if (k === 'getPropertyValue') return () => ''; return t[k] || ''; }, set(t, k, v) { t[k] = v; return true; } });
            this.attributes = {}; this.dataset = {};
            this.innerHTML = ''; this.outerHTML = ''; this.innerText = ''; this.textContent = ''; this.value = '';
            this.className = ''; this._id = ''; this.type = ''; this.src = ''; this.href = ''; this.rel = ''; this.sheet = null;
            this.async = true; this.defer = false; this.crossOrigin = ''; this.disabled = false; this.tabIndex = 0;
            this.width = 300; this.height = 150;
            this.scrollLeft = 0; this.scrollTop = 0;
            const self = this;
            this.classList = {
                add(...cs) { const set = new Set(self.className.split(/\s+/).filter(Boolean)); cs.forEach(c => set.add(c)); self.className = [...set].join(' '); },
                remove(...cs) { self.className = self.className.split(/\s+/).filter(x => x && !cs.includes(x)).join(' '); },
                contains(c) { return self.className.split(/\s+/).includes(c); },
                toggle(c) { if (this.contains(c)) { this.remove(c); return false; } this.add(c); return true; }
            };
            this.ownerDocument = null;
        }
        get innerHTML() { return this._innerHTML || ''; }
        set innerHTML(v) {
            this._innerHTML = String(v || '');
            if (v) { this.children = []; this.childNodes = []; parseHTMLInto(this, String(v)); }
        }
        get id() { return this._id; } set id(v) { this._id = String(v || ''); if (this._id) elementsById.set(this._id, this); }
        setAttribute(k, v) { this.attributes[k] = String(v); if (k === 'id') { this.id = v; elementsById.set(String(v), this); } if (k === 'src') this.src = String(v); if (k === 'href') this.href = String(v); if (k === 'class') this.className = String(v); }
        getAttribute(k) { if (k in this.attributes) return this.attributes[k]; if (k === 'id') return this.id || null; return null; }
        removeAttribute(k) { delete this.attributes[k]; }
        hasAttribute(k) { return k in this.attributes; }
        remove() { if (this.parentNode) this.parentNode.removeChild(this); }
        closest(sel) { if (sel === 'button' && this.tagName === 'BUTTON') return this; return null; }
        matches(sel) { return false; }
        querySelector(sel) { return queryAll(this, sel)[0] || null; }
        querySelectorAll(sel) { return queryAll(this, sel); }
        getElementsByTagName(t) { const r = []; const w = n => { for (const c of (n.children || [])) { if (t === '*' || c.tagName === String(t).toUpperCase()) r.push(c); w(c); } }; w(this); return r; }
        getElementsByClassName(c) { return queryAll(this, '.' + c); }
        insertAdjacentHTML(pos, html) {
            const tmp = document.createElement('div'); tmp.innerHTML = html; for (const c of [...tmp.children]) this.appendChild(c); this._innerHTML = (this._innerHTML || '') + html;
        }
        getBoundingClientRect() { return { left: 100, top: 100, right: 400, bottom: 140, width: 300, height: 40, x: 100, y: 100, toJSON() {} }; }
        get offsetWidth() { return 300; }
        get offsetHeight() { return 40; }
        get clientWidth() { return 300; }
        get clientHeight() { return 40; }
        get offsetLeft() { return 100; }
        get offsetTop() { return 100; }
        get offsetParent() { return document.body; }
        focus() {} blur() {} select() {}
        click() { const ev = { type: 'click', target: this, preventDefault() {}, stopPropagation() {} }; if (this.onclick) this.onclick(ev); this.dispatchEvent(ev); }
        getContext(type) {
            if (type === '2d') {
                return new Proxy({
                    canvas: this, fillStyle: '', strokeStyle: '', font: '', globalCompositeOperation: '', textBaseline: '', shadowBlur: 0, shadowColor: '',
                    measureText: (t) => { const s = String(t); let w = 0; for (const ch of s) w += (ch.charCodeAt(0) > 255 ? 14.2 : (ch >= '0' && ch <= '9' ? 7.8 : 7.1)); return { width: w, actualBoundingBoxAscent: 11, actualBoundingBoxDescent: 3 }; },
                    getImageData: (x, y, w, h) => { const d = new Uint8ClampedArray(w * h * 4); let seed = 1337; for (let i = 0; i < d.length; i += 4) { seed = (seed * 1103515245 + 12345) & 0x7fffffff; const v = (seed >> 8) & 0xff; d[i] = v; d[i+1] = (v * 3) & 0xff; d[i+2] = (v * 7) & 0xff; d[i+3] = 255; } return { data: d }; },
                    createLinearGradient: () => ({ addColorStop() {} }),
                    createRadialGradient: () => ({ addColorStop() {} }),
                    createPattern: () => ({}), isPointInPath: () => false,
                }, { get(t, k) { if (k in t) return t[k]; return () => {}; }, set(t, k, v) { t[k] = v; return true; } });
            }
            if (type === 'webgl' || type === 'experimental-webgl' || type === 'webgl2') {
                return new Proxy({
                    canvas: this,
                    getParameter(p) {
                        const map = { 37445: 'Google Inc. (NVIDIA)', 37446: 'ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 Direct3D11 vs_5_0 ps_5_0, D3D11)', 7936: 'WebKit', 7937: 'WebKit WebGL', 7938: 'WebGL 1.0 (OpenGL ES 2.0 Chromium)', 35724: 'WebGL GLSL ES 1.0 (OpenGL ES GLSL ES 1.0 Chromium)' };
                        return map[p] || 'WebGL 1.0';
                    },
                    getSupportedExtensions: () => ['ANGLE_instanced_arrays', 'EXT_blend_minmax', 'OES_texture_float', 'WEBGL_debug_renderer_info'],
                    getExtension: (n) => n === 'WEBGL_debug_renderer_info' ? { UNMASKED_VENDOR_WEBGL: 37445, UNMASKED_RENDERER_WEBGL: 37446 } : ({}),
                    getShaderPrecisionFormat: () => ({ rangeMin: 127, rangeMax: 127, precision: 23 }),
                    getContextAttributes: () => ({ alpha: true, antialias: true, depth: true, stencil: false }),
                }, { get(t, k) { if (k in t) return t[k]; return () => {}; } });
            }
            return null;
        }
        toDataURL() { return 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=='; }
        toBlob(cb) { cb(null); }
    }
    class HTMLElement extends Element { constructor(tag) { super(tag); } }
    class HTMLButtonElement extends HTMLElement { constructor() { super('button'); } }
    class HTMLDivElement extends HTMLElement { constructor() { super('div'); } }
    class HTMLScriptElement extends HTMLElement { constructor() { super('script'); } }
    class HTMLLinkElement extends HTMLElement { constructor() { super('link'); } }
    class HTMLCanvasElement extends HTMLElement { constructor() { super('canvas'); } }
    class HTMLImageElement extends HTMLElement {
        constructor() { super('img'); this.complete = true; this.naturalWidth = 300; this.naturalHeight = 150; this.width = 300; this.height = 150; }
        set src(v) { this._src = v; setTimeout(() => { this.onload && this.onload({ target: this }); this.dispatchEvent({ type: 'load', target: this }); }, 5); }
        get src() { return this._src || ''; }
    }
    function Option(text, value) { const o = new HTMLElement('option'); o.text = text || ''; o.value = value || ''; return o; }
    function Image(w, h) { const i = new HTMLImageElement(); if (w) i.width = w; if (h) i.height = h; return i; }
    class Audio { constructor(src) { this.src = src || ''; this.readyState = 4; } play() { return Promise.resolve(); } pause() {} addEventListener() {} canPlayType() { return 'probably'; } }

    class sandboxStyleSheet { constructor() { this.cssRules = []; this.rules = this.cssRules; } insertRule(r, i = 0) { this.cssRules.splice(i, 0, { cssText: r, style: {} }); return i; } deleteRule(i) { this.cssRules.splice(i, 1); } }
    class Storage {
        constructor() { this._m = new Map(); }
        getItem(k) { k = String(k); return this._m.has(k) ? this._m.get(k) : null; }
        setItem(k, v) { this._m.set(String(k), String(v)); }
        removeItem(k) { this._m.delete(String(k)); }
        clear() { this._m.clear(); }
        key(i) { return [...this._m.keys()][i] || null; }
        get length() { return this._m.size; }
    }

    const elementsById = new Map();
    const head = new HTMLDivElement(); head.tagName = 'HEAD'; head.nodeName = 'HEAD';
    const body = new HTMLElement('body');
    const htmlEl = new HTMLElement('html'); htmlEl.appendChild(head); htmlEl.appendChild(body);

    function makeStyleSheetLink() {}
    function handleAppend(node) {
        if (!node || !node.tagName) return;
        if (node.tagName === 'SCRIPT' && node.src) {
            const src = new URL(node.src, location.href).href;
            setImmediate(async () => {
                try {
                    const cacheDir = process.env.MIRAI_CAPTCHA_CACHE_DIR || require('path').join(require('os').tmpdir(), 'mirai-qw-captcha-cache');
                    if (!fs.existsSync(cacheDir)) fs.mkdirSync(cacheDir, { recursive: true });
                    const key = crypto.createHash('md5').update(src).digest('hex') + '.js';
                    const fp = cacheDir + '/' + key;
                    let codeText;
                    if (fs.existsSync(fp)) {
                        codeText = fs.readFileSync(fp, 'utf8');
                        onLog('[SCRIPT CACHE]', src);
                    } else {
                        onLog('[SCRIPT]', src);
                        onNetwork({ type: 'script', url: src });
                        const r = await httpReq('GET', src, { 'Referer': 'https://qwenwork.cn/signin' });
                        if (r.status < 200 || r.status >= 300) throw new Error('HTTP ' + r.status);
                        codeText = r.text;
                        fs.writeFileSync(fp, codeText);
                    }
                    const prevCS = document.currentScript;
                    document.currentScript = node;
                    try {
                        vm.runInContext(codeText, sandbox, { filename: src });
                    } finally { document.currentScript = prevCS; }
                    node.onload && node.onload({ target: node });
                    node.dispatchEvent({ type: 'load', target: node });
                } catch (e) {
                    onLog('[SCRIPT ERR]', src, (e.stack || e.message || '').slice(0, 800));
                    node.onerror && node.onerror(e);
                    node.dispatchEvent({ type: 'error', target: node });
                }
            });
        } else if (node.tagName === 'LINK' && node.href) {
            setImmediate(() => { node.onload && node.onload({ target: node }); node.dispatchEvent({ type: 'load', target: node }); });
        } else if (node.tagName === 'IFRAME' && node.src) {
            node.contentWindow = sandbox; node.contentDocument = document;
        }
    }

    const document = {
        head, body, documentElement: htmlEl,
        currentScript: null, readyState: 'complete', visibilityState: 'visible', hidden: false,
        referrer: 'https://qwenwork.cn/signin', URL: 'https://qwenwork.cn/signin',
        location: null, defaultView: null, documentMode: undefined, compatMode: 'CSS1Compat', characterSet: 'UTF-8',
        fonts: { check: () => true, forEach() {}, ready: Promise.resolve() },
        createElement(tag) { let el; const t = String(tag).toLowerCase(); if (t === 'button') el = new HTMLButtonElement(); else if (t === 'script') el = new HTMLScriptElement(); else if (t === 'link') el = new HTMLLinkElement(); else if (t === 'canvas') el = new HTMLCanvasElement(); else if (t === 'img' || t === 'image') el = new HTMLImageElement(); else el = new HTMLElement(t); el.ownerDocument = document; return el; },
        createTextNode: (t) => ({ nodeType: 3, textContent: t, nodeValue: t, data: t }),
        createDocumentFragment: () => new Element('div'),
        createComment: (t) => ({ nodeType: 8, textContent: t }),
        createEvent: (type) => ({ type, initEvent(t) { this.type = t; }, initCustomEvent(t, b, c, d) { this.type = t; this.detail = d; } }),
        createRange: () => ({ selectNode() {}, selectNodeContents() {}, getBoundingClientRect: () => ({ width: 100, height: 20 }), getClientRects: () => [{ width: 100, height: 20 }], cloneContents: () => ({}) }),
        adoptNode: (n) => n, importNode: (n) => n,
        getElementById: (id) => {
            id = String(id || '');
            if (elementsById.has(id)) return elementsById.get(id);
            return null;
        },
        getElementsByTagName: (t) => {
            const all = [];
            const walk = (n) => { if (!n || !n.children) return; for (const c of n.children) { if (t === '*' || c.tagName === String(t).toUpperCase()) all.push(c); walk(c); } };
            walk(htmlEl);
            return all;
        },
        getElementsByClassName: (c) => queryAll(htmlEl, '.' + c, true),
        getElementsByName: () => [],
        querySelector: (sel) => queryAll(htmlEl, sel, true)[0] || null,
        querySelectorAll: (sel) => queryAll(htmlEl, sel, true),
        _listeners: {},
        addEventListener(t, fn) { (this._listeners[t] = this._listeners[t] || []).push(fn); },
        removeEventListener(t, fn) { if (this._listeners[t]) this._listeners[t] = this._listeners[t].filter(f => f !== fn); },
        dispatchEvent(ev) { ev.target = ev.target || document.body; ev.currentTarget = document; (this._listeners[ev.type] || []).forEach(fn => { try { fn.call(document, ev); } catch(e){ onLog('[docEvErr]', e.message); } }); return true; },
        hasFocus: () => true, elementFromPoint: () => body,
        exitPointerLock() {}, mozCancelFullScreen() {}, webkitCancelFullScreen() {},
    };
    Object.defineProperty(document, 'cookie', {
        get() { return [...cookies.entries()].map(([k, v]) => `${k}=${v}`).join('; '); },
        set(v) { const pair = String(v).split(';')[0]; const eq = pair.indexOf('='); if (eq > 0) cookies.set(pair.slice(0, eq).trim(), pair.slice(eq + 1).trim()); },
        configurable: true
    });
    // Register innerHTML injected ids whenever setAttribute('id') or direct .id assignment happens
    for (const id of ['aliyunCaptcha-common-errorTip']) {
        // ignore
    }

    const locUrl = new URL('https://qwenwork.cn/signin');
    const location = {
        href: locUrl.href, origin: locUrl.origin, protocol: locUrl.protocol,
        host: locUrl.host, hostname: locUrl.hostname, port: '', pathname: locUrl.pathname,
        search: locUrl.search, hash: '', ancestorOrigins: { length: 1, item: () => locUrl.origin, contains: () => true, 0: locUrl.origin },
        replace() {}, assign() {}, reload() {}, toString() { return this.href; }
    };
    document.location = location;

    class XMLHttpRequest {
        constructor() { this.headers = {}; this.readyState = 0; this.status = 0; this.responseText = ''; this.response = ''; this._listeners = {}; this.withCredentials = true; this.upload = { addEventListener() {} }; }
        open(method, url, async = true) { this.method = method; this.url = new URL(url, location.href).href; this.readyState = 1; this.async = async; }
        setRequestHeader(k, v) { this.headers[k] = v; }
        overrideMimeType() {}
        getResponseHeader(k) { return (this.respHeaders || {})[String(k).toLowerCase()] || null; }
        getAllResponseHeaders() { return Object.entries(this.respHeaders || {}).map(([k, v]) => `${k}: ${v}`).join('\r\n'); }
        addEventListener(t, fn) { (this._listeners[t] = this._listeners[t] || []).push(fn); }
        removeEventListener(t, fn) { if (this._listeners[t]) this._listeners[t] = this._listeners[t].filter(f => f !== fn); }
        _fire(type, ev) { ev = ev || { target: this }; if (this['on' + type]) { try { this['on' + type](ev); } catch (e) { onLog('[on' + type + ' err]', e.message); } } (this._listeners[type] || []).forEach(fn => { try { fn(ev); } catch (e) {} }); }
        send(body) {
            onNetwork({ type: 'xhr', method: this.method, url: this.url, headers: this.headers, body: body ? String(body).slice(0, 600) : '' });
            if (this.timeout > 0) {
                this._timer = setTimeout(() => { this._fire('timeout'); this._fire('loadend'); }, this.timeout);
            }
            let payload = body;
            if (payload && !(typeof payload === 'string' || payload instanceof ArrayBuffer || Buffer.isBuffer(payload))) payload = String(payload);
            httpReq(this.method, this.url, this.headers, payload).then(r => {
                clearTimeout(this._timer);
                this.status = r.status; this.readyState = 4; this.response = r.text; this.responseText = r.text; this.respHeaders = r.headers;
                onNetwork({ type: 'xhr-resp', url: this.url, status: r.status, text: r.text.slice(0, 500) });
                this._fire('readystatechange'); this._fire('load'); this._fire('loadend');
            }).catch(e => {
                clearTimeout(this._timer);
                onNetwork({ type: 'xhr-err', url: this.url, error: e.message });
                this.status = 0; this.readyState = 4; this._fire('error'); this._fire('loadend');
            });
        }
        abort() { clearTimeout(this._timer); this._fire('abort'); }
    }

    const navigator = {
        userAgent, appVersion: userAgent.replace('Mozilla/', ''), platform: 'Win32', vendor: 'Google Inc.', vendorSub: '',
        product: 'Gecko', productSub: '20030107', appName: 'Netscape', appCodeName: 'Mozilla',
        language: 'zh-CN', languages: ['zh-CN', 'zh'], browserLanguage: 'zh-CN', systemLanguage: 'zh-CN',
        onLine: true, cookieEnabled: true, hardwareConcurrency: 8, deviceMemory: 8, maxTouchPoints: 0,
        doNotTrack: null, webdriver: false, pdfViewerEnabled: true, vendorSub: '',
        plugins: { length: 5, item: (i) => ({ name: 'PDF Viewer', filename: 'internal-pdf-viewer', length: 1, 0: { type: 'application/pdf' } }), namedItem: () => null, refresh() {} },
        mimeTypes: { length: 2, item: () => ({ type: 'application/pdf' }), namedItem: () => null },
        mediaDevices: { enumerateDevices: () => Promise.resolve([]) },
        permissions: { query: () => Promise.resolve({ state: 'prompt', addEventListener() {} }) },
        connection: { effectiveType: '4g', rtt: 50, downlink: 10, saveData: false, type: 'wifi', addEventListener() {} },
        sendBeacon: () => true, javaEnabled: () => false, canShare: () => false, share: () => Promise.reject(new Error('not supported')),
        getBattery: () => Promise.resolve({ charging: true, chargingTime: 0, dischargingTime: Infinity, level: 0.85, addEventListener() {} }),
        mediaCapabilities: { decodingInfo: () => Promise.resolve({ supported: true, smooth: true, powerEfficient: true }) },
        userAgentData: { brands: [{ brand: 'Google Chrome', version: '131' }, { brand: 'Chromium', version: '131' }, { brand: 'Not_A Brand', version: '24' }], mobile: false, platform: 'Windows', getHighEntropyValues: () => Promise.resolve({ architecture: 'x86', bitness: '64', model: '', platformVersion: '15.0.0', uaFullVersion: '131.0.0.0' }) },
        oscpu: undefined, cpuClass: undefined, buildID: undefined,
    };

    const screen = { width: 1920, height: 1080, availWidth: 1920, availHeight: 1040, colorDepth: 24, pixelDepth: 24, availLeft: 0, availTop: 0, isExtended: false, orientation: { type: 'landscape-primary', angle: 0, addEventListener() {} } };

    class StorageEvent {}
    class CustomEvent { constructor(type, opts = {}) { this.type = type; this.detail = opts.detail; this.bubbles = !!opts.bubbles; this.cancelable = !!opts.cancelable; } preventDefault() {} stopPropagation() {} initCustomEvent(t, b, c, d) { this.type = t; this.detail = d; } }
    class Event { constructor(type, opts = {}) { this.type = type; this.bubbles = !!opts.bubbles; this.cancelable = !!opts.cancelable; } preventDefault() {} stopPropagation() {} }
    class MouseEvent extends Event { constructor(type, opts = {}) { super(type, opts); Object.assign(this, { clientX: 150, clientY: 120, pageX: 150, pageY: 120, screenX: 150, screenY: 220, button: 0, buttons: 1 }, opts); } }
    class TouchEvent extends Event {}
    class PointerEvent extends MouseEvent {}

    const windowListeners = {};
    class Window {}
    class History { constructor() { this.length = 1; this.state = null; } pushState() {} replaceState() {} back() {} forward() {} go() {} }
    class StorageCtor extends Storage {}
    class Range { selectNode() {} selectNodeContents() {} getBoundingClientRect() { return { width: 100, height: 20 }; } getClientRects() { return [{ width: 100, height: 20 }]; } }
    class Text { constructor(t) { this.textContent = t || ''; this.data = t || ''; } }
    class Attr { constructor(n, v) { this.name = n; this.value = v; } }
    class File {}
    class DOMParser { parseFromString(s) { return document; } }
    class ImageData { constructor(w, h) { this.width = w; this.height = h; this.data = new Uint8ClampedArray(w * h * 4); } }


    const NodeWorkerThreads = require('worker_threads');
    const blobUrls = new Map();
    class Worker {
        constructor(scriptUrl, opts = {}) {
            this.onmessage = null; this.onerror = null; this._listeners = {};
            let code = '';
            const u = String(scriptUrl);
            if (u.startsWith('blob:')) code = blobUrls.get(u) || '';
            else if (u.startsWith('data:')) code = Buffer.from(u.split(',')[1] || '', 'base64').toString('utf8');
            this._w = new NodeWorkerThreads.Worker(code, { eval: true });
            this._w.on('message', (data) => {
                const ev = { data, target: this, type: 'message' };
                if (this.onmessage) try { this.onmessage(ev); } catch (e) { onLog('[worker msg err]', e.message); }
                (this._listeners['message'] || []).forEach(fn => { try { fn(ev); } catch (e) {} });
            });
            this._w.on('error', (err) => { if (this.onerror) this.onerror({ message: err.message }); });
        }
        postMessage(data) { this._w.postMessage(data); }
        terminate() { this._w.terminate(); }
        addEventListener(t, fn) { (this._listeners[t] = this._listeners[t] || []).push(fn); }
        removeEventListener(t, fn) { if (this._listeners[t]) this._listeners[t] = this._listeners[t].filter(f => f !== fn); }
    }
    class InnerURL extends URL {}
    InnerURL.createObjectURL = (blob) => {
        const id = 'blob:https://qwenwork.cn/' + crypto.randomUUID();
        blobUrls.set(id, (blob && blob.parts ? blob.parts.join('') : String(blob || '')));
        return id;
    };
    InnerURL.revokeObjectURL = (u) => { blobUrls.delete(u); };

    const sandbox = {
        console: { log: (...a) => onLog('[sdk]', ...a), warn: (...a) => onLog('[warn]', ...a), error: (...a) => onLog('[err]', ...a), info() {}, debug() {} },
        setTimeout, clearTimeout, setInterval, clearInterval, queueMicrotask,
 Array, Object, String, Number, Boolean, Math, Date, JSON, RegExp, Error, TypeError, RangeError, SyntaxError, ReferenceError, EvalError, URIError,
 Atomics,
 decodeURI, encodeURI, escape, unescape, NaN, Infinity, undefined,
        btoa: (s) => Buffer.from(String(s), 'binary').toString('base64'),
        atob: (s) => Buffer.from(String(s), 'base64').toString('binary'),
        TextEncoder, TextDecoder, URL: InnerURL, URLSearchParams, Worker,
        Blob: class Blob { constructor(parts = [], opts = {}) { this.parts = parts.map(p => typeof p === 'string' ? p : (Buffer.isBuffer(p) ? p.toString('utf8') : '')); this.type = opts.type || ''; this.size = this.parts.join('').length; } text() { return Promise.resolve(this.parts.join('')); } },
        FormData: class FormData { constructor() { this.data = new Map(); } append(k, v) { this.data.set(k, v); } get(k) { return this.data.get(k); } entries() { return this.data.entries(); } [Symbol.iterator]() { return this.data[Symbol.iterator](); } },
        XMLHttpRequest, fetch: (url, opts = {}) => httpReq(opts.method || 'GET', new URL(typeof url === 'string' ? url : url.url, location.href).href, opts.headers || {}, opts.body || null).then(r => ({
            ok: r.status >= 200 && r.status < 300, status: r.status, statusText: 'OK',
            headers: { get: (k) => r.headers[String(k).toLowerCase()] || null, forEach(cb) {} },
            text: () => Promise.resolve(r.text), json: () => Promise.resolve(JSON.parse(r.text)),
            arrayBuffer: () => Promise.resolve(r.buf.buffer.slice(r.buf.byteOffset, r.buf.byteOffset + r.buf.byteLength)),
        })),
        location, navigator, screen, document,
        innerWidth: 1920, innerHeight: 969, outerWidth: 1920, outerHeight: 1040, screenLeft: 0, screenTop: 0,
        devicePixelRatio: 1, screenX: 0, screenY: 0, pageXOffset: 0, pageYOffset: 0, scrollX: 0, scrollY: 0,
        localStorage: new Storage(), sessionStorage: new Storage(), indexedDB: { open: () => ({ onupgradeneeded: null, onsuccess: null, onerror: null, result: null }) },
        Window, window: null, self: null, top: null, parent: null, frames: null, globalThis: null, opener: null, frameElement: null, length: 0,
        Node, Element, HTMLElement, HTMLButtonElement, HTMLDivElement, HTMLScriptElement, HTMLLinkElement, HTMLCanvasElement, HTMLImageElement,
        Storage: StorageCtor, History, Range, Text, Attr, File, Option, Image, Audio, DOMParser, ImageData,
        CSSRule: function CSSRule() {}, CSSStyleRule: function CSSStyleRule() {}, CSSStyleSheet: class { constructor() { this.cssRules = []; this.rules = this.cssRules; } insertRule(r, i = 0) { this.cssRules.splice(i, 0, { cssText: r, style: {} }); return i; } deleteRule(i) { this.cssRules.splice(i, 1); } }, HTMLStyleElement: HTMLElement, HTMLFormElement: HTMLElement, HTMLInputElement: HTMLElement,  HTMLCollection: Array, NodeList: Array, SVGElement: Element, CSS: { supports: () => true, escape: (s) => String(s) },
        CustomEvent, Event, MouseEvent, TouchEvent, PointerEvent, KeyboardEvent: Event, FocusEvent: Event, InputEvent: Event, WheelEvent: MouseEvent, StorageEvent, PopStateEvent: Event, HashChangeEvent: Event,
        MutationObserver: class { constructor(cb) {} observe() {} disconnect() {} takeRecords() { return []; } },
        ResizeObserver: class { constructor(cb) {} observe() {} disconnect() {} },
        IntersectionObserver: class { constructor(cb) {} observe() {} disconnect() {} },
        performance: { now: () => Date.now() % 1000000, timing: { navigationStart: Date.now() - 5000, domContentLoadedEventEnd: Date.now() - 100 }, timeOrigin: Date.now() - 5000, getEntriesByType: () => [], getEntriesByName: () => [], mark() {}, measure() {}, clearMarks() {}, clearMeasures() {} },
        crypto: { getRandomValues: (arr) => crypto.randomFillSync(arr), subtle: crypto.webcrypto ? crypto.webcrypto.subtle : undefined, randomUUID: () => crypto.randomUUID() },
        getComputedStyle: (el) => ({ getPropertyValue: () => '', display: 'block', visibility: 'visible', opacity: '1', fontSize: '14px', width: '300px', height: '40px' }),
        matchMedia: (q) => ({ matches: /min-width/.test(q), media: q, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, onchange: null }),
        addEventListener(type, fn) { (windowListeners[type] = windowListeners[type] || []).push(fn); },
        removeEventListener(type, fn) { if (windowListeners[type]) windowListeners[type] = windowListeners[type].filter(f => f !== fn); },
        dispatchEvent(ev) { (windowListeners[ev.type] || []).forEach(fn => fn(ev)); return true; },
        requestAnimationFrame: (fn) => setTimeout(() => fn(Date.now()), 16), cancelAnimationFrame: clearTimeout,
        getSelection: () => ({ toString: () => '', rangeCount: 0 }), selection: { createRange: () => new Range() },
        scrollTo() {}, scrollBy() {}, scroll() {}, resizeTo() {}, resizeBy() {}, moveTo() {}, moveBy() {},
        open() { return null; }, close() {}, focus() {}, blur() {}, alert() {}, confirm: () => true, prompt: () => null, print() {}, stop() {},
        postMessage() {}, history: new History(),
        devicePixelRatio: 1, visualViewport: { width: 1920, height: 969, scale: 1, offsetLeft: 0, offsetTop: 0, pageLeft: 0, pageTop: 0, addEventListener() {} },
        onerror: null, onunhandledrejection: null,
    };
    // Fix Audio/Option/Image to be callable with `new` too
    sandbox.Audio = function Audio(s) { return new Audio(s); };
    sandbox.Option = function Option(t, v) { return new Option(t, v); };
    sandbox.Image = function Image(w, h) { return new Image(w, h); };
    sandbox.HTMLImageElement = HTMLImageElement;
    sandbox.Option.prototype = Object.create(HTMLElement.prototype);
    sandbox.Image.prototype = HTMLImageElement.prototype;
    sandbox.Audio.prototype = HTMLElement.prototype;
    sandbox.HTMLImageElement = HTMLImageElement;
    sandbox.Image.prototype = Object.create(HTMLElement.prototype);
    sandbox.Audio.prototype = Object.create(HTMLElement.prototype);
    sandbox.Option.prototype.constructor = sandbox.Option;
    sandbox.Image.prototype.constructor = sandbox.Image;
    sandbox.Audio.prototype.constructor = sandbox.Audio;

    sandbox.window = sandbox; sandbox.self = sandbox; sandbox.top = sandbox; sandbox.parent = sandbox; sandbox.frames = sandbox; sandbox.globalThis = sandbox;
    document.defaultView = sandbox;

    async function sleep(ms) { return new Promise(r => setTimeout(r, ms)); }
    function dispatchMouse(type, x, y, extra = {}) {
        const t0 = performance.now() + (options._tOffset || 0);
        options._tOffset = (options._tOffset || 0);
        const ev = Object.assign({
            type, bubbles: true, cancelable: true, composed: true,
            clientX: x, clientY: y, pageX: x, pageY: y, screenX: x, screenY: y + 111,
            x, y, movementX: 0, movementY: 0, button: type === 'mousemove' ? -1 : 0,
            buttons: type === 'mousedown' ? 1 : 0, which: type === 'mousemove' ? 0 : 1,
            detail: type === 'click' ? 1 : 0, view: sandbox, isTrusted: true,
            timeStamp: Date.now(), altKey: false, ctrlKey: false, shiftKey: false, metaKey: false,
        }, extra);
        btnTarget.dispatchEvent(ev);
    }
    let btnTarget = body;
    async function simulateUserBehavior(targetBtn) {
        btnTarget = targetBtn || body;
        // initial mouse positions
        let x = 420 + Math.random() * 80, y = 300 + Math.random() * 40;
        // move to button
        const tx = 360 + Math.random() * 80, ty = 210 + Math.random() * 20;
        const steps = 35 + Math.floor(Math.random() * 20);
        for (let i = 1; i <= steps; i++) {
            const t = i / steps;
            const ease = 1 - Math.pow(1 - t, 3);
            const nx = x + (tx - x) * ease + (Math.random() - 0.5) * 2.2;
            const ny = y + (ty - y) * ease + (Math.random() - 0.5) * 1.8;
            const dx = nx - x, dy = ny - y;
            dispatchMouse('mousemove', nx, ny, { movementX: dx, movementY: dy });
            document.dispatchEvent({ type: 'mousemove', target: btnTarget, clientX: nx, clientY: ny, pageX: nx, pageY: ny, screenX: nx, screenY: ny + 111, bubbles: true, preventDefault() {}, stopPropagation() {}, timeStamp: Date.now() });
            x = nx; y = ny;
            await sleep(8 + Math.random() * 14);
        }
        dispatchMouse('mouseover', x, y); dispatchMouse('mouseenter', x, y);
        await sleep(40 + Math.random() * 60);
        dispatchMouse('mousedown', x, y, { buttons: 1 });
        await sleep(55 + Math.random() * 50);
        dispatchMouse('mouseup', x, y, { buttons: 0 });
        await sleep(5 + Math.random() * 15);
        dispatchMouse('click', x, y);
    }

    
    // __MsgChannelImpl
    class MessagePort {
        constructor() { this.onmessage = null; this._listeners = []; this._other = null; this._started = false; }
        postMessage(data) { const o = this._other; if (!o) return; setTimeout(() => {
            const ev = { data, type: 'message', target: o, origin: '', ports: [] };
            if (typeof o.onmessage === 'function') o.onmessage(ev);
            for (const fn of o._listeners) fn(ev);
        }, 0); }
        start() {} close() {}
        addEventListener(t, fn) { if (t === 'message') this._listeners.push(fn); }
        removeEventListener(t, fn) { if (t === 'message') this._listeners = this._listeners.filter(f => f !== fn); }
        dispatchEvent(ev) { if (ev.type === 'message') { if (this.onmessage) this.onmessage(ev); for (const fn of this._listeners) fn(ev); } return true; }
    }
    class MessageChannel { constructor() { this.port1 = new MessagePort(); this.port2 = new MessagePort(); this.port1._other = this.port2; this.port2._other = this.port1; } }
    sandbox.MessageChannel = MessageChannel;
    sandbox.MessagePort = MessagePort;
    delete sandbox.process;
    // Populate standard WebIDL interfaces + constructors
    const _webidlNames = ['__Noop__',
        'Location','Document','Navigator','Screen','History','Performance','Crypto','CSSStyleDeclaration','StyleSheet',
        'MediaQueryList','Plugin','PluginArray','MimeType','MimeTypeArray','DOMStringMap','DOMTokenList','DOMRect','DOMRectReadOnly',
        'DOMPoint','DOMPointReadOnly','DOMMatrix','DOMMatrixReadOnly','DOMParser','XMLSerializer','NodeFilter','NodeIterator','TreeWalker',
        'HTMLAnchorElement','HTMLAreaElement','HTMLBaseElement','HTMLBodyElement','HTMLBRElement','HTMLButtonElement','HTMLCanvasElement',
        'HTMLDataElement','HTMLDataListElement','HTMLDetailsElement','HTMLDialogElement','HTMLDivElement','HTMLDListElement','HTMLElement',
        'HTMLEmbedElement','HTMLFieldSetElement','HTMLFormElement','HTMLFrameElement','HTMLFramesetElement','HTMLHeadElement','HTMLHeadingElement',
        'HTMLHtmlElement','HTMLIFrameElement','HTMLImageElement','HTMLInputElement','HTMLInsElement','HTMLDelElement','HTMLLabelElement','HTMLLegendElement',
        'HTMLLIElement','HTMLLinkElement','HTMLMapElement','HTMLMarqueeElement','HTMLMenuElement','HTMLMetaElement','HTMLMeterElement','HTMLModElement',
        'HTMLObjectElement','HTMLOListElement','HTMLOptGroupElement','HTMLOptionElement','HTMLOutputElement','HTMLParagraphElement','HTMLParamElement',
        'HTMLPictureElement','HTMLPreElement','HTMLProgressElement','HTMLQuoteElement','HTMLScriptElement','HTMLSelectElement','HTMLSlotElement',
        'HTMLSourceElement','HTMLSpanElement','HTMLStyleElement','HTMLTableCaptionElement','HTMLTableCellElement','HTMLTableColElement',
        'HTMLTableElement','HTMLTableRowElement','HTMLTableSectionElement','HTMLTemplateElement','HTMLTextAreaElement','HTMLTimeElement',
        'HTMLTitleElement','HTMLTrackElement','HTMLUListElement','HTMLUnknownElement','HTMLVideoElement','HTMLAudioElement','HTMLMediaElement',
        'XMLHttpRequestUpload','XMLHttpRequestEventTarget','FormData','FileReader','Blob','FileList','DataTransfer','DataTransferItemList','DataTransferItem',
        'MessageEvent','MessagePort','MessageChannel','BroadcastChannel','SharedWorker','DedicatedWorkerGlobalScope','WorkerGlobalScope',
        'WorkerLocation','WorkerNavigator','ServiceWorkerContainer','ServiceWorker','ServiceWorkerRegistration','Caches','Cache',
        'Notification','PushManager','PushSubscription','Bluetooth','USB','Serial','HID','NFC','MediaStream','MediaStreamTrack','MediaRecorder',
        'RTCPeerConnection','RTCSessionDescription','RTCIceCandidate','RTCDataChannel','WebSocket','CloseEvent','EventSource','PromiseRejectionEvent',
        'Touch','TouchList','DragEvent','ClipboardEvent','Clipboard','CompositionEvent','WheelEvent','KeyboardEvent','FocusEvent','InputEvent',
        'PointerEvent','MouseEvent','UIEvent','CustomEvent','EventTarget','AbortController','AbortSignal','BroadcastChannel','ByteLengthQueuingStrategy',
        'CountQueuingStrategy','ReadableStream','WritableStream','TransformStream','CompressionStream','DecompressionStream','DecompressionStream',
        'TextEncoderStream','TextDecoderStream','SubtleCrypto','CryptoKey','KeyAlgorithm','CryptoAlgorithm','ImageBitmap','ImageData','CanvasGradient',
        'CanvasPattern','CanvasRenderingContext2D','WebGLRenderingContext','WebGL2RenderingContext','WebGLProgram','WebGLShader','WebGLBuffer',
        'WebGLFramebuffer','WebGLRenderbuffer','WebGLTexture','WebGLUniformLocation','WebGLShaderPrecisionFormat','WebGLActiveInfo','OffscreenCanvas',
        'OfflineAudioContext','AudioContext','BaseAudioContext','AudioNode','AudioDestinationNode','AnalyserNode','GainNode','OscillatorNode',
        'AudioBuffer','AudioBufferSourceNode','AudioListener','StereoPannerNode','BiquadFilterNode','ConvolverNode','DelayNode','DynamicsCompressorNode',
        'ScriptProcessorNode','WaveShaperNode','PeriodicWave','AudioParam','AudioParamMap','MediaElementAudioSourceNode','MediaStreamAudioSourceNode',
        'SpeechSynthesis','SpeechSynthesisUtterance','SpeechSynthesisVoice','Geolocation','GeolocationPosition','GeolocationPositionError','GeolocationCoordinates',
        'BatteryManager','NetworkInformation','MediaDevices','MediaDeviceInfo','Permissions','PermissionStatus','StorageManager','LockManager',
        'WakeLock','VirtualKeyboard','IdleDetector','BarcodeDetector','FaceDetector','TextDetector','EyeDropper','TaskController','TaskSignal','Scheduler',
        'PerformanceObserver','PerformanceEntry','PerformanceResourceTiming','PerformanceNavigationTiming','PerformancePaintTiming','PerformanceLongTaskTiming',
        'IntersectionObserverEntry','ResizeObserverEntry','MutationRecord','FontFace','FontFaceSet','Highlight','HighlightRegistry',
        'Animation','AnimationEffect','KeyframeEffect','DocumentTimeline','AnimationTimeline','CSSTransition','CSSAnimation',
        'Path2D','SVGSVGElement','SVGPathElement','SVGRectElement','SVGCircleElement','SVGLineElement','SVGTextElement','SVGGraphicsElement',
        'HTMLElementTagNameMap','ShadowRoot','HTMLSlotElement','CSSNamespaceRule','CSSMediaRule','CSSKeyframesRule','CSSKeyframeRule','CSSFontFaceRule',
        'CSSImportRule','CSSSupportsRule','CSSGroupingRule','CSSConditionRule','StyleSheetList','MediaList','Counter','CSSVariableReferenceValue',
        'XPathResult','XPathExpression','XPathEvaluator','XMLDocument','DocumentFragment','DocumentType','ProcessingInstruction','Comment','CDATASection',
        'ProgressEvent','LoadEvent','PageTransitionEvent','UIEvent',
    ];
    for (const n of _webidlNames) {
        if (!(n in sandbox)) {
            try { sandbox[n] = class { constructor() {} }; } catch (e) {}
        }
    }

    sandbox.Location = Object.getPrototypeOf(location).constructor; sandbox.Location.prototype = location; sandbox.Document = Object.getPrototypeOf(document).constructor || function(){}; sandbox.Navigator = navigator.constructor || function(){}; sandbox.Screen = screen.constructor || function(){};
    vm.createContext(sandbox);
    vm.runInContext(`
        window.btoa = function(s) { return globalThis.__btoa(String(s)); };
        window.atob = function(s) { return globalThis.__atob(String(s)); };
        globalThis.btoa = window.btoa; globalThis.atob = window.atob;
    `, sandbox);
    sandbox.__btoa = (str) => Buffer.from(str, 'binary').toString('base64');
    sandbox.__atob = (b64) => Buffer.from(String(b64), 'base64').toString('binary');
    return { simulateUserBehavior, sandbox, document, location, cookies, elementsById, httpReq, Element };
}

module.exports = { createCaptchaEnv };



