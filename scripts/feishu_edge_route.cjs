// feishu_edge_route.cjs — 飞书出站域名级路由（薄壳，零逻辑）
//
// **真源已并入 STA-100 Harness**：$HARNESS_HOME/ops/feishu_edge_route.cjs
// （git 化、有验证脚本、随 harness 分发）
//
// 本文件保留原路径，仅因为 systemd drop-in 的
//   NODE_OPTIONS=--require .../scripts/feishu_edge_route.cjs
// 指向这里；**不承载任何逻辑**，避免出现两份实现（禁平行台账 / 禁双份事实源）。
'use strict';
const fs = require('fs');
const os = require('os');
const path = require('path');

const HARNESS_HOME = process.env.HARNESS_HOME ||
  path.join(os.homedir(), '.local', 'share', 'sta100-harness');
const TARGET = path.join(HARNESS_HOME, 'ops', 'feishu_edge_route.cjs');

if (!fs.existsSync(TARGET)) {
  console.error('[feishu_edge_route] 找不到 STA-100 Harness 真源：' + TARGET);
  process.exit(3);
}
require(TARGET);
