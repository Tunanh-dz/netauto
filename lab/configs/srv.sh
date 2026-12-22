#!/bin/sh
# srv: eth1 = VLAN 99 (cổng access eth4 của sw2). Cần route mặc định qua r2 để trả lời
# các relay ở mạng khác (192.168.10.1, 192.168.20.1, 192.168.30.1).
ip link set eth1 down
ip link set eth1 address 02:00:00:99:00:53
ip link set eth1 up
ip addr replace 192.168.99.53/24 dev eth1
ip route replace default via 192.168.99.1
mkdir -p /var/lib/misc
pkill dnsmasq 2>/dev/null; sleep 0.3
dnsmasq --conf-file=/etc/dnsmasq.conf
