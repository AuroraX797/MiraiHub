'use strict';
/**
 * Aliyun Captcha V3 traceless token runner (pure Node VM, NO browser).
 * Prints exactly one JSON line to stdout: {"ok":true,"token":"..."} or {"ok":false,"error":"..."}.
 */
const fs = require('fs');
const os = require('os');
const path = require('path');
const vm = require('vm');

process.on('uncaughtException', () => {});
process.on('unhandledRejection', () => {});

function copySeedCache(targetDir) {
    try {
        fs.mkdirSync(targetDir, { recursive: true });
        const seed = path.join(__dirname, 'cache_seed');
        if (fs.existsSync(seed)) {
            for (const f of fs.readdirSync(seed)) {
                const dst = path.join(targetDir, f);
                if (!fs.existsSync(dst)) {
                    try { fs.copyFileSync(path.join(seed, f), dst); } catch (_) {}
                }
            }
        }
    } catch (_) {}
}

async function main() {
    const cacheDir = path.join(os.tmpdir(), 'mirai-qw-captcha-cache');
    copySeedCache(cacheDir);
    process.env.MIRAI_CAPTCHA_CACHE_DIR = cacheDir;

    const { createCaptchaEnv } = require(path.join(__dirname, 'env_shim.js'));
    const env = createCaptchaEnv({ onLog: () => {}, onNetwork: () => {} });
    const { sandbox, document } = env;
    sandbox.AliyunCaptchaConfig = { region: 'cn', prefix: '13n1x6' };
    vm.runInContext(fs.readFileSync(path.join(__dirname, 'AliyunCaptcha.js'), 'utf8'), sandbox, { filename: 'AliyunCaptcha.js' });

    const btn = document.createElement('button');
    btn.id = 'cap-btn';
    document.body.appendChild(btn);
    const el = document.createElement('div');
    el.id = 'cap-el';
    document.body.appendChild(el);

    let done = false;
    const finish = (obj) => {
        if (done) return;
        done = true;
        process.stdout.write(JSON.stringify(obj) + '\n');
        setTimeout(() => process.exit(obj.ok ? 0 : 1), 20);
    };

    const timeoutMs = Number(process.env.MIRAI_CAPTCHA_TIMEOUT_MS || 28000);
    setTimeout(() => finish({ ok: false, error: 'traceless captcha timeout' }), timeoutMs);

    let instRef = null;
    sandbox.initAliyunCaptcha({
        SceneId: '15rnl2f3',
        mode: 'popup',
        element: '#cap-el',
        button: '#cap-btn',
        language: 'cn',
        getInstance: (inst) => { if (inst) instRef = inst; },
        success: (token) => {
            if (token) finish({ ok: true, token });
        },
        onClose: () => {},
        onError: (e) => finish({ ok: false, error: 'captcha onError: ' + JSON.stringify(e) }),
    }).then(async () => {
        await new Promise(r => setTimeout(r, 800));
        if (!instRef) return finish({ ok: false, error: 'no captcha instance' });
        try { await env.simulateUserBehavior(btn); } catch (_) {}
        await new Promise(r => setTimeout(r, 200));
        try {
            instRef.show();
            await instRef.startTracelessVerification();
        } catch (e) {
            finish({ ok: false, error: 'traceless failed: ' + (e && e.message || e) });
        }
    }).catch(e => finish({ ok: false, error: 'init failed: ' + (e && e.message || e) }));
}
main().catch(e => { process.stdout.write(JSON.stringify({ ok: false, error: String(e && e.message || e) }) + '\n'); process.exit(1); });
