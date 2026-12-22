#!/bin/sh
# Script udhcpc gọi sau mỗi sự kiện DHCP ($1 = deconfig | bound | renew | leasefail | nak).
# Biến do udhcpc đặt: $interface $ip $mask (số bit) $router $dns $domain $lease.
# Tự viết thay cho default.script để biết chắc nó làm gì: đặt địa chỉ, thay route mặc định
# (đè route của cổng quản lý eth0, giống các host tĩnh), ghi resolv.conf, và ghi nhật ký.
log() { echo "$(date +%FT%T) $*" >> /tmp/dhcp.log; }
case "$1" in
  deconfig)
    ip -4 addr flush dev "$interface"
    ip link set "$interface" up
    log "deconfig $interface" ;;
  bound|renew)
    ip addr replace "$ip/${mask:-24}" dev "$interface"
    [ -n "$router" ] && ip route replace default via "${router%% *}" dev "$interface"
    { [ -n "$domain" ] && echo "search $domain"; for d in $dns; do echo "nameserver $d"; done; } > /etc/resolv.conf
    log "$1 $ip/$mask router=$router dns=$dns domain=$domain lease=${lease}s" ;;
  leasefail|nak)
    log "$1: chưa xin được địa chỉ" ;;
esac
exit 0
