#!/usr/bin/env bash
set -euo pipefail
LAB=entlab
cd "$(dirname "$0")"
c() { echo "clab-$LAB-$1"; }

wait_frr() {
  for _ in $(seq 1 30); do
    if docker exec "$(c "$1")" vtysh -c "show version" 2>/dev/null | grep -q FRRouting; then return 0; fi
    sleep 1
  done
  echo "FRR trên $1 chưa sẵn sàng" >&2; return 1
}

for n in sw1 sw2 r1 r2; do
  echo ">> Cấu hình $n"
  docker exec -i "$(c $n)" sh < "configs/$n.sh"
done

host() {   # host <tên> <ip/mask> <gateway>
  echo ">> Cấu hình $1"
  docker exec "$(c "$1")" sh -c "ip link set eth1 up; ip addr add $2 dev eth1 2>/dev/null || true; ip route replace default via $3"
}
host h-sales 192.168.10.10/24 192.168.10.1
host h-guest 192.168.30.10/24 192.168.30.1
host h-eng   192.168.20.10/24 192.168.20.1
host h-mgmt  192.168.99.10/24 192.168.99.1

for r in r1 r2; do
  echo ">> FRR $r"
  wait_frr "$r"
  docker cp "configs/$r.vtysh" "$(c $r):/tmp/$r.vtysh"
  docker exec "$(c $r)" vtysh -f "/tmp/$r.vtysh" 2>&1 | grep -vE "vtysh.conf|frr.conf" || true
done

# Ngày 55: DHCP + DNS. Thứ tự: máy chủ trước, relay sau, máy khách cuối cùng.
echo ">> srv (dnsmasq: DHCP + DNS)"
docker exec -i "$(c srv)" sh < configs/srv.sh
for r in r1 r2; do
  echo ">> relay DHCP trên $r"
  docker exec "$(c $r)" sh -c "pkill dnsmasq 2>/dev/null; sleep 0.3; dnsmasq --conf-file=/etc/dnsmasq-relay.conf"
done

client() {   # client <tên> <mac>: đặt MAC cố định (để giữ chỗ theo MAC có nghĩa), rồi xin địa chỉ
  echo ">> $1 xin địa chỉ bằng DHCP (MAC $2)"
  docker cp configs/udhcpc.sh "$(c "$1"):/usr/local/bin/netauto-udhcpc"
  docker exec "$(c "$1")" sh -c "chmod +x /usr/local/bin/netauto-udhcpc; pkill udhcpc 2>/dev/null; \
    ip link set eth1 down; ip link set eth1 address $2; ip link set eth1 up; \
    udhcpc -i eth1 -b -t 5 -T 2 -x hostname:$1 -s /usr/local/bin/netauto-udhcpc -p /tmp/udhcpc.pid >/dev/null 2>&1"
}
client may-in       02:00:00:10:00:50
client laptop-khach 02:00:00:30:01:01
client laptop-eng   02:00:00:20:01:01
echo "Xong."
