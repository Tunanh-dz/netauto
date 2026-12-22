#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
TOPO=lab/topology.clab.yml
export PYTHONPATH="$PWD/src"

# Báo cho monitor biết ta sắp dựng lại lab, để nó không báo động giả.
# Cửa sổ tự hết hạn sau 240 giây; lỗi ở đây không được cản việc dựng lab.
WID=""
window_start() {
  WID=$(python3 -m netauto.maintenance start --reason "lab.sh $1" --ttl 240 --print-id \
        2>/dev/null) || WID=""
  trap window_end EXIT
}
window_end() {
  [ -n "$WID" ] && python3 -m netauto.maintenance end "$WID" > /dev/null 2>&1 || true
}

# Ngày 55: hai image tự đóng (router có relay DHCP, máy chủ srv). Chưa có thì đóng trước khi dựng lab.
IMAGES="netauto/frr-relay:1=lab/images/frr-relay netauto/srv:1=lab/images/srv"
images() {   # images [force]
  for spec in $IMAGES; do
    name=${spec%%=*}; dir=${spec#*=}
    if [ "${1:-}" = force ] || ! docker image inspect "$name" > /dev/null 2>&1; then
      echo ">> Đóng image $name từ $dir"
      docker build -q -t "$name" "$dir" > /dev/null
    fi
  done
}

case "${1:-}" in
  build)  images force; docker image ls --filter reference='netauto/*' ;;
  up)     images; window_start up
          sudo containerlab deploy -t "$TOPO"; bash lab/setup.sh ;;
  down)   window_start down
          sudo containerlab destroy -t "$TOPO" --cleanup ;;
  reset)  images; window_start reset
          sudo containerlab destroy -t "$TOPO" --cleanup
          sudo containerlab deploy -t "$TOPO"
          bash lab/setup.sh ;;
  config) bash lab/setup.sh ;;
  verify) bash scripts/verify.sh ;;
  *)      echo "Dùng: bash scripts/lab.sh {build|up|down|reset|config|verify}" ;;
esac