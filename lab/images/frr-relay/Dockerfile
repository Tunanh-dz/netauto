# Router của lab = FRR + dnsmasq (chỉ dùng chế độ relay DHCP, không làm DNS).
# Image FRR gốc không có chương trình relay (Ngày 54 đã kiểm tra), nên đóng thêm một lớp.
# Đóng: bash scripts/lab.sh build
FROM quay.io/frrouting/frr:10.4.5
RUN apk add --no-cache dnsmasq
