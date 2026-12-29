# NetAuto

Hệ thống tự động triển khai cấu hình, giám sát và khắc phục một số lỗi cho mạng LAN doanh nghiệp mô phỏng, có giao diện web.

Mạng mô phỏng chạy bằng Containerlab trên một máy Linux: 2 router FRR (OSPF), 2 switch (VLAN), 4 máy trạm, 1 máy chủ DHCP/DNS, 3 máy nhận địa chỉ qua DHCP. Mọi cấu hình lấy từ một tệp: `intent/network.yml`.

## 1. Yêu cầu

- Ubuntu 24.04, Python 3.12, Git, Docker (chạy được không cần `sudo`), [Containerlab](https://containerlab.dev/install/).
- Khoảng 10 GB ổ đĩa trống. Cần Internet ở lần dựng đầu để tải ảnh container.
- Mã nguồn phải nằm ở `~/netauto`, vì các tệp dịch vụ dùng đường dẫn này.

```bash
sudo modprobe 8021q && echo 8021q | sudo tee /etc/modules-load.d/8021q.conf
git clone https://github.com/Tunanh-dz/netauto.git ~/netauto
cd ~/netauto
pip install --user --break-system-packages -r requirements.txt
export PYTHONPATH=src
```

## 2. Dựng lab

```bash
bash scripts/lab.sh up        # tải ảnh, dựng 12 máy, cấu hình ban đầu
bash scripts/lab.sh verify    # phải ra: KẾT QUẢ: TẤT CẢ ĐẠT
bash scripts/lab.sh install-boot   # tùy chọn: tự dựng lại lab mỗi lần bật máy
```

Dây mạng ảo mất khi tắt máy, nên không cài `install-boot` thì phải chạy `bash scripts/lab.sh reset` sau mỗi lần bật máy.

## 3. Tạo tài khoản và chạy dịch vụ

```bash
python3 -m netauto.users add admin --role admin     # hỏi mật khẩu, không hiện trên màn hình

mkdir -p ~/.config/systemd/user
cp scripts/netauto-{monitor,remediation,web}.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now netauto-monitor netauto-remediation netauto-web
systemctl --user is-active netauto-monitor netauto-remediation netauto-web
```

Ba vai trò: `viewer` chỉ xem, `operator` vận hành, `admin` quản trị.

| Dịch vụ | Việc |
|---|---|
| `netauto-monitor` | Quét thiết bị và ping các luồng, ghi sự cố |
| `netauto-remediation` | Tự sửa các lỗi trong danh sách cho phép |
| `netauto-web` | Giao diện web |

Xem nhật ký: `journalctl --user -u netauto-monitor -n 50`.

## 4. Mở web

Mở <http://127.0.0.1:8000> trên chính máy này. Muốn xem từ thiết bị khác trong mạng LAN thì bật HTTPS: `python3 -m netauto.lan enable`, rồi khởi động lại `netauto-web`.

## 5. Phần tùy chọn

- **Trợ lý soạn nháp:** cần khóa Gemini trong `~/.config/netauto/gemini.env` (dòng `GEMINI_API_KEY=...`, quyền tệp 600), hoặc Ollama với `ollama pull llama3.2:3b`. Không có thì vẫn nhập tay được.
- **Random Forest:** mô hình và bộ mẫu nằm trong `data/`, không có trong kho mã này. Thiếu mô hình thì luật và chính sách vẫn tự sửa, chỉ không có ý kiến thứ hai. Có tệp `data/rca_dataset.json` thì huấn luyện được bằng `python3 -m netauto.rca_live --train` (lệnh này ghi đè mô hình đang dùng). Mô hình chỉ dùng được khi mạng giống lúc thu mẫu.
- **Thông báo điện thoại:** chép `scripts/notify.env.example` thành `notify.env`, xem hướng dẫn trong tệp.

Không đưa `notify.env`, `gemini.env` hay thư mục `data/` lên Git: chúng chứa khóa và tài khoản.

## 6. Khôi phục

Thử lần lượt từ trên xuống, dừng khi mạng đã ổn.

| Tình huống | Cách làm |
|---|---|
| Cấu hình lệch intent | `python3 -m netauto.apply` để xem, thêm `--yes` để sửa. Có mục thừa thì xem kỹ rồi thêm `--prune` |
| DHCP hoặc DNS lỗi | `python3 -m netauto.services` để xem, `python3 -m netauto.services --push --yes` để sửa |
| Thiết bị không truy cập được, hoặc kế hoạch bị CHẶN | `bash scripts/lab.sh reset`, rồi `bash scripts/lab.sh verify` |
| Thêm hoặc xóa phòng bị dở | Áp dụng lại như dòng đầu, sau đó xóa phòng trên web |
| Bộ tự sửa ngừng vì lỗi ba lần | Tìm nguyên nhân, rồi `python3 -m netauto.remediation --reset-breaker` |
| Quên mật khẩu | `python3 -m netauto.users passwd TÊN` |
| Dịch vụ không chạy | `systemctl --user restart TÊN-DỊCH-VỤ`, xem nhật ký |

Trước khi đổi intent hoặc nâng cấp, sao lưu cơ sở dữ liệu (lệnh an toàn cả khi hệ thống đang chạy):

```bash
python3 -c "import sqlite3; sqlite3.connect('data/netauto.db').backup(sqlite3.connect('/đường/dẫn/netauto-sao-luu.db'))"
```

Khôi phục: dừng ba dịch vụ, chép tệp sao lưu về `data/netauto.db`, rồi chạy lại dịch vụ. Bản sao có tài khoản, không chia sẻ.

## 7. Kiểm thử

```bash
python3 -W ignore -m unittest discover -s tests
```

Một số bài cần lab đang chạy.

## Giới hạn

- Chỉ chạy trên mạng mô phỏng, chưa thử trên thiết bị thật.
- Giám sát không tự báo cấu hình **thừa** trên router; dùng trang Cấu hình thiết bị để đối chiếu.
- Tự sửa bằng cách áp lại intent, nên không sửa được lỗi phần cứng hoặc intent viết sai.
- Một thiết bị không truy cập được sẽ chặn mọi thay đổi cho tới khi nó hoạt động lại.
