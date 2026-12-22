# Máy chủ dịch vụ srv: dnsmasq làm DHCP + DNS. iproute2 (ip -j) và bind-tools (dig) để giám sát,
# tcpdump để xem gói DHCP khi học và khi gỡ lỗi.
# Đóng: bash scripts/lab.sh build
FROM alpine:3.20
RUN apk add --no-cache dnsmasq iproute2 bind-tools tcpdump
CMD ["sleep", "infinity"]
