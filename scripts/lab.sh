#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
TOPO=lab/topology.clab.yml
export PYTHONPATH="$PWD/src"

# Ngày 58c: dịch vụ netauto-lab chạy script này bằng root lúc khởi động máy. Khi đó phần Python
# (CSDL, file trong repo) và docker exec chạy dưới tên chủ repo, để không file nào đổi chủ sang root.
OWNER=$(stat -c %U .)
SUDO=sudo; [ "$(id -u)" = 0 ] && SUDO=""
as_owner() {
  if [ "$(id -u)" = 0 ] && [ "$OWNER" != root ]; then
    runuser -u "$OWNER" -- env HOME="$(getent passwd "$OWNER" | cut -d: -f6)" PYTHONPATH="$PYTHONPATH" "$@"
  else
    "$@"
  fi
}

# Báo cho monitor biết ta sắp dựng lại lab, để nó không báo động giả.
# Cửa sổ tự hết hạn sau 240 giây; lỗi ở đây không được cản việc dựng lab.
WID=""
window_start() {
  WID=$(as_owner python3 -m netauto.maintenance start --reason "lab.sh $1" --ttl 240 --print-id \
        2>/dev/null) || WID=""
  trap window_end EXIT
}
window_end() {
  [ -n "$WID" ] && as_owner python3 -m netauto.maintenance end "$WID" > /dev/null 2>&1 || true
}

# Ngày 55: hai image tự đóng (router có relay DHCP, máy chủ srv). Chưa có thì đóng trước khi dựng lab.
IMAGES="netauto/frr-relay:1=lab/images/frr-relay netauto/srv:1=lab/images/srv"
images() {   # images [force]
  for spec in $IMAGES; do
    name=${spec%%=*}; dir=${spec#*=}
    if [ "${1:-}" = force ] || ! docker image inspect "$name" > /dev/null 2>&1; then
      echo ">> Đóng image $name từ $dir"
      as_owner docker build -q -t "$name" "$dir" > /dev/null
    fi
  done
}

wait_docker() {   # lúc khởi động máy Docker có thể chưa sẵn sàng ngay
  for _ in $(seq 1 60); do
    docker info > /dev/null 2>&1 && return 0
    sleep 2
  done
  echo "Docker chưa sẵn sàng sau 120 giây" >&2; return 1
}

unit() {   # nội dung file dịch vụ systemd (đường dẫn tuyệt đối tới repo này)
  cat <<UNIT
[Unit]
Description=Netauto: dung lai lab containerlab sau khi khoi dong may
Requires=docker.service
After=docker.service network-online.target
Wants=network-online.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/bash $PWD/scripts/lab.sh boot
TimeoutStartSec=900

[Install]
WantedBy=multi-user.target
UNIT
}

case "${1:-}" in
  build)  images force; docker image ls --filter reference='netauto/*' ;;
  up)     images; window_start up
          $SUDO containerlab deploy -t "$TOPO"; as_owner bash lab/setup.sh ;;
  down)   window_start down
          $SUDO containerlab destroy -t "$TOPO" --cleanup ;;
  reset)  images; window_start reset
          $SUDO containerlab destroy -t "$TOPO" --cleanup
          $SUDO containerlab deploy -t "$TOPO"
          as_owner bash lab/setup.sh ;;
  boot)   wait_docker; images; window_start boot              # dịch vụ netauto-lab gọi lúc khởi động
          $SUDO containerlab destroy -t "$TOPO" --cleanup || true   # dây ảo đã mất, container cũ vô dụng
          $SUDO containerlab deploy -t "$TOPO"
          as_owner bash lab/setup.sh ;;
  config) as_owner bash lab/setup.sh ;;
  verify) bash scripts/verify.sh ;;
  unit)   unit ;;
  install-boot)
          unit | $SUDO tee /etc/systemd/system/netauto-lab.service > /dev/null
          $SUDO systemctl daemon-reload
          $SUDO systemctl enable netauto-lab.service
          echo "Đã cài netauto-lab: lab tự dựng lại mỗi lần khởi động máy."
          echo "Dựng lại ngay: sudo systemctl restart netauto-lab   Xem nhật ký: journalctl -u netauto-lab" ;;
  uninstall-boot)
          $SUDO systemctl disable netauto-lab.service || true
          $SUDO rm -f /etc/systemd/system/netauto-lab.service
          $SUDO systemctl daemon-reload ;;
  *)      echo "Dùng: bash scripts/lab.sh {build|up|down|reset|boot|config|verify|unit|install-boot|uninstall-boot}" ;;
esac