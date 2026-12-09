/**
 * feishu_edge_route.cjs — 飞书域名级路由覆盖（Node 预加载）
 *
 * 背景（2026-12-09 实测）：
 *   - /etc/hosts 把 open.feishu.cn 钉死 6 个过期边缘 IP（4 个不可达 + 1 个被飞书边缘 WAF 403）。
 *   - 本机无免密 sudo，改不了 /etc/hosts。
 *   - 真实 DNS 返回的边缘 IP（98.96.242.53 / 98.96.213.145）用同一 appId/appSecret 实测 HTTP 200 code=0 正常。
 *   - 因此只对本进程做「域名 → 可用边缘 IP」覆盖，其余域名与解析行为完全不变。
 *
 * 生效方式：NODE_OPTIONS=--require <本文件>（systemd user drop-in，仅影响网关进程）
 * 覆盖前会做一次 TCP 可达性探测，探测失败则回落到系统解析，保证不把链路改坏。
 */
'use strict';

const dns = require('dns');
const net = require('net');

// 域名 → 候选边缘 IP（按优先级）。来源：2026-12-09 真实 DNS 实测可用节点。
const ROUTES = {
  'open.feishu.cn': ['98.96.242.53', '98.96.213.145', '59.36.213.115'],
  'open.larksuite.com': ['184.28.81.241', '184.28.81.244', '184.28.81.226'],
};

const PROBE_TIMEOUT_MS = 1500;
const CACHE_TTL_MS = 10 * 60 * 1000;
const cache = new Map(); // hostname -> { ip, ts }

const log = (...args) => {
  try {
    process.stderr.write('[feishu-edge-route] ' + args.join(' ') + '\n');
  } catch (_) {}
};

function probe(ip, port) {
  return new Promise((resolve) => {
    const socket = net.connect({ host: ip, port, timeout: PROBE_TIMEOUT_MS });
    const done = (ok) => {
      try { socket.destroy(); } catch (_) {}
      resolve(ok);
    };
    socket.once('connect', () => done(true));
    socket.once('timeout', () => done(false));
    socket.once('error', () => done(false));
  });
}

async function pickIp(hostname) {
  const cached = cache.get(hostname);
  if (cached && Date.now() - cached.ts < CACHE_TTL_MS) return cached.ip;
  const candidates = ROUTES[hostname] || [];
  for (const ip of candidates) {
    /* eslint-disable no-await-in-loop */
    const ok = await probe(ip, 443);
    if (ok) {
      cache.set(hostname, { ip, ts: Date.now() });
      log(`route ${hostname} -> ${ip} (probe ok)`);
      return ip;
    }
  }
  cache.set(hostname, { ip: null, ts: Date.now() });
  log(`route ${hostname} -> system resolver (no candidate reachable)`);
  return null;
}

const originalLookup = dns.lookup.bind(dns);

dns.lookup = function patchedLookup(hostname, options, callback) {
  let opts = options;
  let cb = callback;
  if (typeof opts === 'function') {
    cb = opts;
    opts = {};
  }
  opts = opts || {};
  const key = String(hostname || '').toLowerCase();
  const routes = ROUTES[key];
  if (!routes) return originalLookup(hostname, options, callback);

  pickIp(key)
    .then((ip) => {
      if (!ip) {
        originalLookup(hostname, opts, cb);
        return;
      }
      const family = 4;
      if (opts.all) {
        cb(null, [{ address: ip, family }]);
      } else {
        cb(null, ip, family);
      }
    })
    .catch(() => originalLookup(hostname, opts, cb));
  return undefined;
};

// promises 版本同步覆盖（部分 SDK 直连 dns.promises）
if (dns.promises && typeof dns.promises.lookup === 'function') {
  const originalPromiseLookup = dns.promises.lookup.bind(dns.promises);
  dns.promises.lookup = async function patchedPromiseLookup(hostname, options) {
    const key = String(hostname || '').toLowerCase();
    if (!ROUTES[key]) return originalPromiseLookup(hostname, options);
    const ip = await pickIp(key);
    if (!ip) return originalPromiseLookup(hostname, options);
    if (options && options.all) return [{ address: ip, family: 4 }];
    return ip;
  };
}

log('loaded: ' + Object.keys(ROUTES).join(', '));
