#!/usr/bin/env bash
# 飞书出站修复的落地验证（0 模型调用，纯代码）
# 背景：2026-12-09 12:26 起飞书 REST 出站全 403（边缘 WAF 封本机出口 IP + /etc/hosts 钉死过期节点）。
# 修复：systemd drop-in 20-feishu-edge-route.conf → NODE_OPTIONS=--require scripts/feishu_edge_route.cjs
#       （仅网关进程把 open.feishu.cn 指向实测可用边缘节点，探测失败自动回落系统解析）
# 本脚本在网关重启完成后跑，结果写 logs/feishu_route_verify.log

set -uo pipefail
WS="${WORKSPACE:-$HOME/.openclaw/workspace}"
LOG="$WS/logs/feishu_route_verify.log"
: > "$LOG"

log() { echo "[$(date '+%F %T')] $*" >> "$LOG"; }

log "=== 等网关重启完成 ==="
for i in $(seq 1 40); do
  st=$(systemctl --user is-active openclaw-gateway.service 2>/dev/null)
  [ "$st" = "active" ] && break
  sleep 3
done
st=$(systemctl --user is-active openclaw-gateway.service 2>/dev/null)
log "gateway state=$st pid=$(systemctl --user show openclaw-gateway.service -p MainPID --value 2>/dev/null)"
log "NODE_OPTIONS in unit: $(systemctl --user show openclaw-gateway.service -p Environment --value 2>/dev/null | tr ' ' '\n' | grep -i node_options | head -1)"

sleep 20

log "=== A. 进程内预加载路由是否生效（用同 NODE_OPTIONS 跑一次取 token） ==="
out=$(NODE_OPTIONS="--require $WS/scripts/feishu_edge_route.cjs" \
  timeout 40 node -e "
const https=require('https');
const cfg=require('/home/donald/.openclaw/openclaw.json');
const f=cfg.channels.feishu;
const body=JSON.stringify({app_id:f.appId,app_secret:f.appSecret});
const req=https.request({host:'open.feishu.cn',path:'/open-apis/auth/v3/tenant_access_token/internal',method:'POST',headers:{'Content-Type':'application/json','Content-Length':Buffer.byteLength(body)}},res=>{let d='';res.on('data',c=>d+=c);res.on('end',()=>{let c='n/a';try{c=JSON.parse(d).code}catch(e){};console.log('http='+res.statusCode+' code='+c+' ip='+req.socket.remoteAddress);});});
req.on('socket',s=>s.on('connect',()=>console.log('connected_ip='+s.remoteAddress)));
req.on('error',e=>console.log('ERR '+e.message));
req.write(body);req.end();
" 2>&1 | grep -v 'feishu-edge-route')
log "A result: $out"

log "=== B. 重启后 gateway 日志里的 403 / final reply failed ==="
cnt403=$(journalctl --user -u openclaw-gateway.service --since "-3min" --no-pager 2>/dev/null | grep -cE "tenant_access_token.*403|Forbid_code|final reply failed")
log "B count(403/final reply failed, last 3min)=${cnt403:-0}"

log "=== C. 网关是否仍建立飞书 WS 长连接 ==="
ws=$(journalctl --user -u openclaw-gateway.service --since "-3min" --no-pager 2>/dev/null | grep -icE "feishu.*(websocket|ws).*(connect|established|open)")
log "C ws_related_lines=${ws:-0}"

log "=== D. 健康节点复测（不依赖预加载，逐 IP） ==="
for ip in 98.96.242.53 98.96.213.145 59.36.213.115; do
  # 只回 code/expire，绝不把 token 响应体写进日志（铁律：凭据不进任何日志）
  r=$(curl -s -m 8 --resolve "open.feishu.cn:443:$ip" -X POST -H 'Content-Type: application/json' \
      -d "$(python3 -c "import json,os;c=json.load(open(os.path.expanduser('~/.openclaw/openclaw.json')))['channels']['feishu'];print(json.dumps({'app_id':c['appId'],'app_secret':c['appSecret']}))")" \
      https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal \
      | python3 -c "import json,sys
try:
    d=json.load(sys.stdin); print('code=%s expire=%s' % (d.get('code'), d.get('expire')))
except Exception:
    print('parse_failed')")
  log "D ip=$ip ${r}"
done

log "=== DONE ==="
