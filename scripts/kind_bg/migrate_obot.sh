#!/usr/bin/env bash
# migrate_obot.sh [FROM_CONTEXT] [TO_CONTEXT] -- move the single-instance Obot stack
# (obot + obot-mcp) between kind clusters as part of the blue/green upgrade.
#
# Takes a fresh backup (manifests, secrets, host database `obot`, PVC) in a new
# karaoke-backups/obot-move-<UTC> directory, scales the source down first to avoid
# two tunnels with the same token, points obot.karaoke.internal at the target
# node, restarts the host tunnel, and verifies health + MCP.
set -euo pipefail

FROM="${1:?from context}"
TO="${2:?to context}"
REPO=/home/tina/karaoke
BACKUP="/home/tina/karaoke-backups/obot-move-$(date -u +%Y%m%dT%H%M%SZ)"
DNS_CONF=/etc/dnsmasq.d/karaoke-tls.conf   # source: agent-fleet tofu/host/templates/dnsmasq/karaoke-tls.conf.tftpl
TUNNEL_ENV="$HOME/.config/obot/tunnel.env"

node_ip() {   # address on the shared `kind` bridge; it changes when a cluster is recreated, so ask docker
  docker inspect "${1#kind-}-control-plane" -f '{{.NetworkSettings.Networks.kind.IPAddress}}' || { echo "unknown context $1" >&2; exit 2; }
}
TO_IP="$(node_ip "$TO")"
net_ip() { docker inspect "${1#kind-}-control-plane" -f '{{(index .NetworkSettings.Networks "karaoke-net").IPAddress}}'; }
FROM_NET="$(net_ip "$FROM")"; TO_NET="$(net_ip "$TO")"
set_dns() {   # the name must move before the tunnel restarts, or the tunnel dials the stopped side
  sudo sed -i "s|^address=/obot.karaoke.internal/.*|address=/obot.karaoke.internal/$1|" "$DNS_CONF"
  sudo dnsmasq --test && sudo systemctl restart dnsmasq
  for _ in $(seq 10); do [ "$(dig +short obot.karaoke.internal @127.0.0.1)" = "$1" ] && return 0; sleep 1; done
  echo "obot.karaoke.internal does not resolve to $1" >&2; return 1
}
OUT="$(mktemp -d /home/tina/karaoke-backups/.obot-migrate.XXXXXX)"
DONE=0; TUNNEL_UPDATED=0

cleanup() {
  rm -rf "$OUT"
  if [ "$DONE" != 1 ]; then
    if [ "$TUNNEL_UPDATED" = 0 ]; then
      echo "[obot] failed before tunnel switch; restoring $FROM Obot deployments" >&2
      kubectl --context "$TO" -n obot scale deploy/obot-obot --replicas=0 >/dev/null 2>&1 || true
      set_dns "$FROM_NET" || true
      kubectl --context "$FROM" -n obot scale deploy/obot-obot --replicas=1 >/dev/null 2>&1 || true
      kubectl --context "$FROM" -n obot-mcp scale deploy/sms1obot-mcp-server --replicas=1 >/dev/null 2>&1 || true
    else
      echo "[obot] failed AFTER tunnel switch: source left scaled down, tunnel points at $TO" >&2
    fi
  fi
}
trap cleanup EXIT

say() { echo "[obot-migrate $FROM->$TO] $*"; }

say "preflight: source Obot running, target empty, tunnel env present"
kubectl --context "$FROM" -n obot get deploy/obot-obot >/dev/null
kubectl --context "$FROM" -n obot-mcp get deploy/sms1obot-mcp-server >/dev/null
if [ "$(kubectl --context "$TO" -n obot get deploy/obot-obot -o jsonpath='{.spec.replicas}' 2>/dev/null || echo 0)" != 0 ]; then
  echo "Obot is already running on the target; abort" >&2; exit 2
fi
[ -f "$TUNNEL_ENV" ] || { echo "missing $TUNNEL_ENV" >&2; exit 2; }
grep -q '^address=/obot.karaoke.internal/' "$DNS_CONF" || { echo "no obot line in $DNS_CONF" >&2; exit 2; }
kubectl --context "$TO" -n karaoke exec deploy/postgres -- pg_isready -q -h 172.18.0.1 -p 5432 \
  || { echo "$TO cannot reach Obot's database on 172.18.0.1:5432" >&2; exit 2; }

say "backing up manifests, secrets and the obot database to $BACKUP"
install -d -m 700 "$BACKUP" "$BACKUP/pvc" "$BACKUP/postgres"
bash "$REPO/scripts/kind_bg/inventory.sh" "$FROM" "$BACKUP" >/dev/null
# shellcheck disable=SC2024  # the operator, not postgres, must own the file
( umask 077; sudo -n -u postgres pg_dump -Fc obot > "$BACKUP/postgres/obot.dump" )
[ "$(pg_restore -l "$BACKUP/postgres/obot.dump" | grep -c 'TABLE DATA')" -gt 0 ] || { echo "database dump has no table data" >&2; exit 1; }

say "backing up PVC from source"
kubectl --context "$FROM" -n obot exec deploy/obot-obot -- tar -C /data -czf - . > "$BACKUP/pvc/obot-pvc.tgz"
[ -s "$BACKUP/pvc/obot-pvc.tgz" ] || { echo "empty PVC backup" >&2; exit 1; }

say "sanitizing captured manifests for $TO ($TO_IP)"
"$REPO/.venv/bin/python" "$REPO/scripts/kind_bg/obot_manifest.py" \
  --backup "$BACKUP" --out "$OUT" --ip "$TO_IP"

for ns in obot obot-mcp; do
  # with its labels: obot-mcp enforces the restricted pod security level
  kubectl --context "$FROM" get ns "$ns" -o json \
    | jq '{apiVersion, kind, metadata: {name: .metadata.name, labels: .metadata.labels}}' \
    | kubectl --context "$TO" apply -f - >/dev/null 2>&1
done
kubectl --context "$TO" -n obot get secret obot-config >/dev/null   # comes from External Secrets
say "dry run on $TO before anything stops"
for f in "$OUT"/secrets/obot.yaml "$OUT"/secrets/obot-mcp.yaml "$OUT"/k8s/obot/*.yaml "$OUT"/k8s/obot-mcp/*.yaml; do
  kubectl --context "$TO" apply --dry-run=server -f "$f" >/dev/null
done

say "scaling source down (single tunnel token)"
kubectl --context "$FROM" -n obot scale deploy/obot-obot --replicas=0 >/dev/null
kubectl --context "$FROM" -n obot-mcp scale deploy/sms1obot-mcp-server --replicas=0 >/dev/null

say "applying secrets, RBAC, services, PVC and deployments on target"
for f in "$OUT"/secrets/obot.yaml "$OUT"/secrets/obot-mcp.yaml; do
  kubectl --context "$TO" apply -f "$f" >/dev/null
done
for f in "$OUT"/k8s/obot/*.yaml "$OUT"/k8s/obot-mcp/*.yaml; do
  kubectl --context "$TO" apply -f "$f" >/dev/null
done

kubectl --context "$FROM" get clusterrole/obot-obot-agent-clusterrole clusterrolebinding/obot-obot-agent-clusterrolebinding -o yaml \
  | yq -y 'del(.items[].metadata.uid, .items[].metadata.resourceVersion, .items[].metadata.creationTimestamp)' \
  | kubectl --context "$TO" apply -f - >/dev/null

cat > "$OUT/restore-pod.yaml" <<'YAML'
apiVersion: v1
kind: Pod
metadata:
  name: obot-restore
  namespace: obot
spec:
  restartPolicy: Never
  containers:
    - name: restore
      image: postgres:18-alpine
      command: ["sleep", "3600"]
      volumeMounts:
        - name: data
          mountPath: /data
  volumes:
    - name: data
      persistentVolumeClaim:
        claimName: obot-pvc
YAML

say "restoring PVC data on target"
kubectl --context "$TO" apply -f "$OUT/restore-pod.yaml" >/dev/null
kubectl --context "$TO" -n obot wait --for=condition=Ready pod/obot-restore --timeout=120s >/dev/null
kubectl --context "$TO" -n obot wait --for=jsonpath='{.status.phase}'=Bound pvc/obot-pvc --timeout=240s >/dev/null
kubectl --context "$TO" -n obot cp "$BACKUP/pvc/obot-pvc.tgz" obot-restore:/tmp/obot-pvc.tgz
kubectl --context "$TO" -n obot exec obot-restore -- sh -c 'tar -C /data -xzf /tmp/obot-pvc.tgz && rm /tmp/obot-pvc.tgz'
kubectl --context "$TO" -n obot delete pod/obot-restore --wait=true >/dev/null

say "scaling target up"
kubectl --context "$TO" -n obot scale deploy/obot-obot --replicas=1 >/dev/null
kubectl --context "$TO" -n obot-mcp scale deploy/sms1obot-mcp-server --replicas=1 >/dev/null
kubectl --context "$TO" -n obot rollout status deploy/obot-obot --timeout=240s >/dev/null
kubectl --context "$TO" -n obot-mcp rollout status deploy/sms1obot-mcp-server --timeout=240s >/dev/null
# A node port can open a few seconds after the pod is Ready.
curl -fsS --retry 30 --retry-delay 2 --retry-all-errors "http://$TO_IP:30080/api/healthz" >/dev/null 2>&1 \
  || { echo "Obot does not answer on $TO_IP:30080" >&2; exit 1; }
curl -fsS --retry 5 --retry-delay 2 --retry-all-errors "http://$TO_NET:30080/api/healthz" >/dev/null

say "pointing obot.karaoke.internal at $TO_NET (make the same change in the agent-fleet tofu template)"
set_dns "$TO_NET"

say "restarting the host tunnel"
python3 - "$TUNNEL_ENV" "$TO_IP" <<'PY'
import os, stat, sys
path, ip = sys.argv[1], sys.argv[2]
lines = open(path, encoding='utf-8').read().splitlines()
out = [f'OBOT_BASE_URL=http://obot.karaoke.internal:30080' if l.startswith('OBOT_BASE_URL=') else l for l in lines]
tmp = path + '.tmp'
with open(tmp, 'w', encoding='utf-8') as fh:
    fh.write('\n'.join(out) + '\n')
os.chmod(tmp, stat.S_IMODE(os.stat(path).st_mode))
os.replace(tmp, path)
PY
TUNNEL_UPDATED=1
systemctl --user restart karaoke-obot-tunnel.service
sleep 3
systemctl --user is-active karaoke-obot-tunnel.service >/dev/null

say "verifying MCP through the moved tunnel"
python3 "$REPO/scripts/kind_bg/mcp_probe.py"

DONE=1
say "done. Obot now runs on $TO; source scale-down is left in place until it retires."
