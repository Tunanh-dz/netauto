#!/usr/bin/env bash
# Ngày 65: khởi động giám sát, nhưng chờ lab dựng xong trước đã.
#
# Vì sao: lúc bật máy, dịch vụ giám sát (mức người dùng) chạy ngay, còn netauto-lab (mức hệ thống) mất chừng
# 30 giây mới dựng lại xong mạng. Giám sát nhìn vào lab còn trống nên mở khoảng 30 sự cố giả rồi tự đóng.
# Đo trên 5 lần bật máy (23-26/12/2026): lần nào sự cố cũng mở trước cửa sổ bảo trì của lab.sh 5-6 giây.
#
# Chỉ chờ, không giấu lỗi: quá giới hạn thì giám sát vẫn chạy và báo đúng những gì nó thấy.
# Lab dựng xong thì cửa sổ bảo trì của lab.sh còn 45 giây ân hạn, đủ để OSPF và DHCP ổn định.
set -u
LAB=netauto-lab.service
LIMIT_S=${NETAUTO_WAIT_LIMIT_S:-300}     # chờ tối đa
BOOT_S=${NETAUTO_BOOT_S:-180}            # sau ngần này giây từ lúc bật máy mà lab vẫn chưa bắt đầu thì thôi chờ
UPTIME=${NETAUTO_UPTIME_FILE:-/proc/uptime}

lab_pending() {      # 0 = lab đang dựng hoặc sắp dựng, nên chờ
  local state; state=$(systemctl is-active "$LAB" 2>/dev/null)
  case "$state" in
    activating) return 0 ;;                                   # đang dựng
    inactive) ;;                                              # chưa bắt đầu, hoặc không dùng: xét tiếp
    *) return 1 ;;                                            # active = xong; failed = hỏng, phải để giám sát báo
  esac
  [ "$(systemctl is-enabled "$LAB" 2>/dev/null)" = enabled ] || return 1
  [ "$(cut -d. -f1 "$UPTIME")" -lt "$BOOT_S" ]
}

waited=0
while [ "$waited" -lt "$LIMIT_S" ] && lab_pending; do
  [ "$waited" = 0 ] && echo "Lab đang dựng: giám sát chờ (tối đa $LIMIT_S giây)."
  sleep 1; waited=$((waited + 1))
done
[ "$waited" -gt 0 ] && echo "Đã chờ $waited giây, bắt đầu giám sát."
exec "${NETAUTO_PYTHON:-/usr/bin/python3}" -m netauto.cli monitor --interval 5
