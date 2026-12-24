# Phản biện tài liệu "PMBot – Tổng hợp đánh giá kỹ thuật, kiến trúc và định hướng"

- Commit được kiểm tra: `17e3fc6` (pmbot 0.7.1, `polymarket-client` 0.24.0, Python 3.13).
- Baseline: `pytest` 569 passed, `ruff` sạch, `mypy` sạch. Không sửa file nào trong `src/`.
- Tái hiện: [`repro_2026_12_24.py`](repro_2026_12_24.py), 18 test. Mỗi test **pass nghĩa là quan sát được** lỗi (hoặc điều bác bỏ) ghi trong tên.
  `PYTHONPATH=tests .venv/bin/pytest -p conftest docs/reviews/repro_2026_12_24.py`
- Chưa kiểm tra: lệnh live thật; database và config đang chạy của bạn; trang hermesbible và docs Hermes (mạng chặn).

Đường dẫn dưới đây tính từ `src/pmbot/`.

## 1. Tóm tắt

1. Hướng ưu tiên của tài liệu (toàn vẹn dữ liệu trước) đúng, nhưng **một số chẩn đoán sai** và **các lỗi nặng nhất bị bỏ sót**.
2. Lỗi nặng nhất: tiến trình đang chạy lâu **không thấy kill switch** bật từ tiến trình khác, và còn có thể **ghi đè tắt nó**.
3. `sync` có thể **nhân đôi position ngay cả khi không có concurrency**.
4. Hai lệnh đồng thời **vượt được trần exposure**.
5. Kiến trúc: chưa cần Hermes. Làm PMBot chạy 24/7 an toàn trước; Hermes (nếu dùng) chỉ đọc, ở user hoặc máy riêng.
6. Chiến lược: chưa có dữ liệu nào cho thấy có edge, kể cả chiến lược hiện tại.

Kết luận: **chưa nên chạy Live Auto**. Paper Auto được, sau khi sửa P0.

## 2. Bảng kiểm chứng

| # | Phát hiện trong tài liệu | Kết luận | Bằng chứng |
|---|---|---|---|
| 1 | Race reconcile: A và B cùng ghi 3 share, ra 11 | **INCORRECT** với đúng ví dụ đó | `fill_id = "<oid>:<matched>"` là UNIQUE (`trading/reconcile.py:231`, `trading/ledger.py:127`) nên lần hai là no-op. `test_race_same_total_is_NOT_double_booked` |
| 1b | Race khi hai tiến trình thấy `matched` khác nhau | **CONFIRMED** | `delta` tính ngoài transaction (`reconcile.py:244`). Sàn 10, ledger 13. `test_race_different_totals_double_books` |
| 2 | BUY market gửi tiền nên có thể mua quá số share | **CONFIRMED** (code + docstring SDK, chưa thử live) | `trading/orders.py:421`: `amount = shares × bound` |
| 2b | Bot gửi nhầm số share làm số tiền (amount=10) | **INCORRECT** | cùng dòng trên |
| 3 | Sell không có hoặc vượt basis bị bỏ qua âm thầm | **CONFIRMED** | `db/repo.py:279-291`. Bán 8, basis 5: PnL chỉ tính 5, không audit |
| 4 | `cache_only` bỏ qua `cache_stale_reason` | **Đúng một nửa** | `get_research` vẫn gắn `stale_reason`. `commands/scan.py:141,155` thì không: report hết hạn vẫn ghi edge và tạo alert |
| 5a | `coerce_setting` nhận giá trị vô lý | **CONFIRMED** | `max_drawdown=10`, `max_edge=2`, exposure âm đều được nhận |
| 5b | `"ture"` thành False | **Đúng một nửa** | `config` CLI từ chối. Chỉ xảy ra khi sửa tay file, và khi đó tắt kill switch |
| 5c | Ghi không atomic; JSON lỗi thì dùng default | **CONFIRMED, nghiêm trọng hơn mô tả** | `utils/bot_config.py:89-100,162`. JSON hỏng làm kill switch về OFF |
| 6 | SSRF trong `fetch_page_text` | **CONFIRMED, phạm vi hẹp** | Theo redirect tới loopback được. Chỉ agent không phải Claude dùng tool này (`agent/agent.py:70`) |
| 7 | `net_edge=None` thì không tạo alert | **INCORRECT** | Alert dùng edge gross (`scan.py:234`). `test_alert_fires_even_when_net_edge_is_none` |
| 8 | Thiếu evidence provenance | **CONFIRMED một phần** | Đã lưu provider, model, sources, prompt hash. Chưa lưu `evidence_mode`, chưa đối chiếu URL. Lỗi Tavily bị nuốt (`research/openai_research.py`) |

### Lỗi tài liệu bỏ sót

| # | Lỗi | Kết luận | Bằng chứng |
|---|---|---|---|
| N1 | Config được cache suốt đời tiến trình, nên `kill` từ terminal khác không tới được REPL, agent hay `watch` đang chạy | **CONFIRMED** | `bot_config.py:89`. `test_kill_from_another_process_is_ignored...` |
| N2 | Tiến trình cũ đổi một setting bất kỳ sẽ ghi đè cả file, **tắt kill switch** | **CONFIRMED** | `bot_config.py:159` |
| N3 | Đọc order lỗi nhưng vẫn import position từ wallet; lần sync sau book thêm fill: 8 thành 16. Chỉ báo `pending`, không bao giờ tự sửa | **CONFIRMED** | `reconcile.py:475` rồi `:429` |
| N4 | Hai `sync` song song import cùng position hai lần | **CONFIRMED** | `reconcile.py:390,429`, ngoài transaction |
| N5 | Hai BUY đồng thời cùng qua trần exposure (trần 60, thực tế 80; tái hiện ở paper) | **CONFIRMED** (live: LIKELY) | `orders.py:213` đọc, `:343` mới ghi order |
| N6 | `watch --scan` thoát ngay khi một lần gọi API lỗi | **CONFIRMED** | `commands/watch.py:30`, không có try |
| N7 | `buy` qua CLI không chạy 6 cổng rủi ro và không cần report; agent nào có shell đều đi được đường này | **CONFIRMED** (hành vi có chủ đích, đã ghi trong `AGENTS.md`) | `orders.py`, nhánh `AI_SOURCES` |
| N8 | Kiểm tra cash và exposure dùng `shares × bound`, không cộng phí | đọc code | `orders.py:225` |
| N9 | Ngân sách research chỉ đếm lần thành công | đọc code | `research/__init__.py:105` |
| N10 | `daily_pnl` bằng 0 nếu 24 giờ qua không có snapshot | đọc code | `risk/circuit_breaker.py:113-115` |
| N11 | Order `unknown` thành `rejected` sau 120 giây; nếu API trade trễ hơn thì sai | **LIKELY** | `reconcile.py:333` |

## 3. Đánh giá rủi ro

P0 = sửa trước khi chạy 24/7. P1 = trước live. P2 = sau.

| Vấn đề | Severity | Xác suất | Tài chính | Phát hiện | Chi phí sửa | Ưu tiên |
|---|---|---|---|---|---|---|
| N1, N2, 5c (config) | Critical | Cao khi chạy 24/7 | Kill switch vô hiệu | Rất khó, không có cảnh báo | Thấp | **P0** |
| N3, N4 (import đôi) | High | Trung bình (một timeout là đủ) | Position và exposure sai | Chỉ qua `pending`/`mismatch` | Trung bình | **P0** |
| 1b (race delta) | High | Thấp (cần hai sync và fill tiến triển) | Ledger sai | Trung bình | Thấp | **P0** |
| N5 (trần exposure) | High | Thấp nếu chỉ một người dùng, cao khi có agent | Vượt hạn mức | Dễ thấy sau | Thấp | **P0** |
| 2 (BUY quá share) | High | Cao với mọi BUY market khi giá khớp tốt hơn bound | Ví dụ dưới | Có trong ledger | Trung bình | P1 |
| 4, N6 | Medium | Cao | Alert sai, bot dừng | Dễ | Thấp | P1 |
| 5a (validation) | Medium | Thấp (lỗi người dùng) | Nới rủi ro | Trung bình | Thấp | P1 |
| 6 (SSRF) | Medium, High trên cloud VM | Thấp | Lộ dữ liệu | Khó | Trung bình | P1 nếu dùng model không phải Claude |
| 3 (BASIS_UNKNOWN) | Medium | Thấp | PnL thiếu | Khó | Thấp | P2 |
| 8 (provenance) | Low-Medium | — | Gián tiếp | — | Thấp | P2 |

Mức vượt share của BUY market, nếu khớp ở giá touch thay vì bound:

| Touch | Slippage | Yêu cầu | Có thể nhận |
|---|---|---|---|
| 0.20 | 0.02 | 10 | 11.0 |
| 0.03 | 0.02 | 10 | 16.7 |
| 0.05 | 0.10 | 10 | 30.0 |

Trần share và trần Kelly được kiểm trên số **yêu cầu**, còn paper không bao giờ vượt. Vì vậy paper không phản ánh đúng live ở điểm này.

## 4. Nguyên nhân gốc

- **Kiểm tra rồi mới ghi, không khoá:** 1b, N3, N4, N5. `db/__init__.py` còn ghi giả định "CLI is the only writer", giả định này sai khi chạy 24/7.
- **Giả định tiến trình sống ngắn:** N1, N2, N10, N6.
- **Đọc lỗi thì coi như rỗng (fail-open):** 5c.
- **Đơn vị lệnh khác đơn vị giới hạn:** 2 (đô-la và share).

Sửa bốn gốc này đáng giá hơn vá từng triệu chứng.

## 5. Phản biện phương án sửa

| Đề xuất | Đánh giá | Phương án tốt hơn | Test chứng minh |
|---|---|---|---|
| Đọc lại `filled` trong transaction | Đúng nhưng chưa đủ: không sửa N3, N4 | Lấy dữ liệu API trước, rồi `BEGIN IMMEDIATE`: đọc lại, tính delta và giá, ghi. Thêm **file lock cho cả `sync`**. Không import token còn order chưa xong hoặc vừa đọc lỗi | 3 test race và import đảo kỳ vọng |
| Dùng trade ID làm fill ID | Có lợi cho audit giá từng fill, nhưng một trade có nhiều leg và đường `order_limit` không có trade. Cần migration | Để sau. Giữ ID cộng dồn | — |
| Unique constraint | Đã có (`fills.fill_id`) | Thêm unique index cho position `open` theo (market, side, paper) | insert đôi bị từ chối |
| Atomic write + fail-closed | Đúng, nhưng **thiếu** reload và khoá | Đọc lại file khi mtime đổi; khoá quanh đọc-sửa-ghi; `os.replace`; parse lỗi thì chặn BUY. Kill switch thêm **file cờ `KILL`** độc lập với JSON | kill từ tiến trình khác; file cắt dở |
| Pydantic cho settings | Được | Bảng min/max ngay trong `DEFAULT_SETTINGS` là đủ, không cần migration | tham số hoá theo từng key |
| BUY: amount theo ước lượng chi phí | Giảm sai lệch, **không phải hard cap**: book tốt lên vẫn vượt | Ngắn hạn: `amount` = chi phí walk book, chặn trên bằng `shares × bound`. Hard cap: limit order tại bound rồi huỷ phần dư (lệnh có thể nằm chờ trong chốc lát). SDK không nhận `shares` cho BUY market | fake sàn khớp ở giá tốt hơn |
| Khoá đơn lệnh | Tài liệu chỉ nói single-instance lock | **Khoá theo tài khoản trong `execute_order`**, vì CLI, agent và runtime là các tiến trình khác nhau | test N5 đảo kỳ vọng |
| `BASIS_UNKNOWN` | Đúng | Audit event là đủ; `sync` đã báo mismatch. Chưa cần nhập basis tay | sell vượt basis tạo 1 event |
| Cache stale | Đúng hướng | Trong scan: gắn cờ `stale`, không tạo alert hay scan signal. BUY từ AI đã bị chặn (`ai_policy.py`) | test 4 đảo kỳ vọng |
| 6 trạng thái cho `net_edge` | **Bỏ.** Tiền đề sai | Nếu muốn: để alert dùng net edge, và đó là thay đổi chiến lược | — |
| Chống SSRF | Đúng | Chặn IP private/loopback/link-local ở từng redirect, giới hạn kích thước. Chống DNS rebinding cần pin IP hoặc egress proxy | test loopback đảo kỳ vọng |
| Ép grade ≤ C khi không có web | Hợp lý, rẻ | Lưu `evidence_mode` do **code** xác định, không hỏi model. Đối chiếu URL chỉ chứng minh nguồn tồn tại, không chứng minh nguồn ủng hộ kết luận | provider giả không có Tavily |

## 6. So sánh kiến trúc

| Tiêu chí | A: PMBot độc lập + scheduler | B: PMBot + Hermes | C: Hermes điều phối gần hết |
|---|---|---|---|
| Độ tin cậy | Cao nhất, ít thành phần | Bằng A nếu Hermes chỉ đọc | Thấp: execution phụ thuộc LLM |
| Bảo mật | Bề mặt nhỏ nhất | Thêm gateway chat, memory, plugin | Cao rủi ro: agent gần key |
| Độ phức tạp, bảo trì | Thấp | Thêm MCP server và một runtime | Cao |
| Latency | Thấp | Như A cho execution | Cao |
| Chi phí | VPS + LLM research | Thêm token agent và công vận hành | Cao nhất |
| Quan sát, cô lập lỗi | Phải tự làm cảnh báo | Tốt hơn về báo cáo nếu tách máy | Kém |
| Mở rộng | Vừa đủ | Tốt cho workflow research | Khó kiểm soát |
| Kiểm soát tài chính | Trong Python | Trong Python, **nếu agent không có shell tới PMBot** | Không bảo đảm |

**Chọn A trước, B sau.** Tài liệu chọn Hybrid ngay, trong khi chưa có lợi ích nào đo được mà A không làm được: cron, systemd và một bot Telegram chỉ-gửi đã đủ cho báo cáo và cảnh báo. **Loại C.**

## 7. Hermes

- **Không kiểm chứng được** flow hermesbible và docs chính thức trong phiên này. Mọi nhận định của tài liệu về flow đó: `NEEDS MORE DATA`.
- Theo kết quả tìm kiếm (chưa đọc trang gốc), Hermes lọc được tool MCP bằng `tools.include` / `tools.exclude` ([hướng dẫn](https://hermesagent.com/docs/guides/use-mcp-with-hermes), domain này chưa xác nhận là chính thức). Lọc tool MCP **không giới hạn shell của agent**.
- Vì vậy sơ đồ "Hermes qua MCP bridge" chỉ có giá trị khi Hermes chạy **user hoặc máy khác**, không đọc được `~/.polymarket-bot`, không chạy được binary `pmbot` với key. Cùng máy cùng user thì agent gọi `pmbot buy --live --yes` và đi thẳng qua N7. Điều này áp dụng cho cả Claude Code chạy theo lịch.
- MCP hay REST: chạy cùng máy thì MCP qua stdio đơn giản nhất; khác máy cần xác thực, khi đó REST nội bộ rõ hơn. Bản đầu chỉ 5 tool đọc.
- `pmbot_propose_order`: nếu làm, chỉ ghi đề xuất chờ người duyệt, và đi qua `execute_order` với `source="agent"`.
- `pmbot_resume`: **không** cấp cho agent. `pause` thì được.
- Memory của Hermes không là nguồn số liệu; bài học nên nằm trong DB hoặc file có version.

## 8. Chiến lược

Không chiến lược nào có dữ liệu hiệu suất trong repo hay tài liệu.

| Chiến lược | Đánh giá |
|---|---|
| Hiện tại (LLM research + net Kelly) | Hạ tầng đo lường tốt. Chưa biết có hơn thị trường không: chạy `backtest --mode forecast` |
| Crypto 5 phút | **Pipeline hiện tại không phù hợp.** Research LLM có web search nhiều khả năng chậm so với vòng đời 5 phút (chưa đo), và scan dùng giá Gamma |
| Arbitrage YES+NO / basket | Đã có `arb-scan`. Một lần chạy: 50 event, 13 neg-risk, 1 xác minh được cấu trúc, **0 ứng viên**. Một mẫu không kết luận được; chạy `--interval` nhiều ngày |
| Momentum / latency | Cạnh tranh về tốc độ, cần WebSocket và feed spot. Chưa có cơ sở |
| Market making | Cần quản lý lệnh chờ, tồn kho, huỷ nhanh; PMBot chưa có. Rủi ro adverse selection lớn nhất |

Số liệu đọc ngày 2026-12-24 khoảng 20:42 UTC (một mẫu):

- BTC 5 phút: fee rate 0.05, exponent 1, tức khoảng **1.25 điểm % mỗi share ở giá 0.50** cho taker. Cộng nửa spread 0.5 điểm, cần edge khoảng 1.75 điểm chỉ để hoà vốn nếu giữ tới settlement.
- ETH 5 phút: fee rate 0.01. Phí khác nhau giữa các market, phải đọc từng market.
- Settlement dùng TWAP 60 giây của Chainlink, so đầu và cuối khung; bằng nhau tính là "Up".
- Gamma báo bid/ask 0.39/0.40, trong khi book CLOB đọc vài giây sau là 0.63/0.64. **Không được dùng giá Gamma cho market nhanh.**

**Backtest tối thiểu nếu vẫn muốn thử crypto:** ghi book CLOB và giá TWAP theo giây trong nhiều tuần; mô phỏng khớp với độ trễ đo được, phí thật, partial fill; chia train/test theo thời gian; ghi mọi biến thể đã thử và nâng ngưỡng ý nghĩa theo số lần thử. Điều kiện nâng cấp: PnL net ngoài mẫu dương, cận dưới khoảng tin cậy > 0.

## 9. Self-learning

| Cách | Dùng cho | Hạn chế |
|---|---|---|
| Thống kê (đã có: Brier, log loss, calibration, bootstrap theo market) | **Trọng tài** cho mọi thay đổi | Cần nhiều market đã resolve |
| LLM | Đọc tin, giải thích lỗi, đề xuất giả thuyết | Không tự chấm mình, không tự sửa xác suất |
| ML truyền thống | Recalibrate xác suất (vd. logistic) khi đủ dữ liệu | Dễ overfit khi mẫu nhỏ |
| Hybrid | LLM đề xuất, code chấm, người duyệt | **Khuyến nghị** |

- **Không cần Hermes** cho self-learning.
- Chưa tạo 8 module trong `learning/`: `eval/` đã có phần lớn. Thiếu: ECE, sổ đếm thử nghiệm, so champion/challenger.
- `AGENTS.md` cấm research provider nhận giá thị trường. Feature snapshot mới không được làm lộ giá vào prompt.
- Không tự đổi tham số, kể cả ở paper, khi chưa có sổ đếm thử nghiệm. Rollback tự động chỉ nên theo hướng **giảm** rủi ro.

## 10. Bảo mật

1. Server paper **không đặt private key**.
2. Trước live: user riêng cho runtime; `.env` mode 0600; ví riêng ít tiền.
3. `.env` ở thư mục hiện tại **ghi đè** `~/.polymarket-bot/.env` (`utils/env.py`): runtime 24/7 phải cố định `WorkingDirectory` và không để agent ghi vào đó.
4. Sửa SSRF; trên cloud VM chặn thêm metadata endpoint bằng firewall.
5. Allowance: kiểm tra xem SDK đặt mức nào trước khi live (chưa kiểm tra trong đợt này).
6. `AGENTS.md` yêu cầu chỉ dùng `polymarket-client`. **Không** đem `py_clob_client_v2` của flow Hermes vào.

## 11. Kiến trúc đề xuất

```text
systemd
 ├─ pmbot run (một instance, file lock)
 │    startup: sync → chỉ mở BUY khi healthy
 │    vòng: discovery → research queue (bảng SQLite) → signal → paper execute_order
 │          sync, review, settle theo lịch
 │    lỗi tạm: backoff; lỗi trạng thái: safe mode
 │    heartbeat ghi vào DB
 ├─ watchdog (timer): heartbeat cũ → cảnh báo, huỷ lệnh chờ
 └─ notifier: Telegram chỉ gửi
SQLite (WAL) ── execute_order (khoá theo tài khoản) ── Polymarket
(sau này) Hermes, user/máy khác ── MCP chỉ đọc
```

Trả lời nhanh các câu hỏi hạ tầng: polling và queue bằng SQLite là đủ; chưa cần event bus, database server, distributed lock hay service riêng cho Position Manager. Một VPS đủ cho paper.

SLO đề xuất (số khởi điểm, chỉnh theo thực tế): sync thành công trong 10 phút gần nhất; heartbeat trễ không quá 2 phút; mismatch chưa giải thích bằng 0; `kill` có hiệu lực trong 5 giây.

Migration: không đổi schema cho P0, trừ unique index nếu thêm (phải dọn dòng trùng trước).

## 12. Lộ trình

| Phase | Nội dung | Xong khi |
|---|---|---|
| 1 (P0) | PR a: config và kill switch. PR b: sync (lock, transaction, import). PR c: khoá trong `execute_order` | Các test tái hiện đảo kỳ vọng và pass |
| 2 (P1) | BUY sizing, scan stale, validation, SSRF, vòng lặp chịu lỗi | Như trên |
| 3 | `pmbot run`, startup recovery, heartbeat, cảnh báo | Qua test kill/restart |
| 4 | Paper Auto, thu dữ liệu, `evidence_mode`, sổ thử nghiệm, `BASIS_UNKNOWN` | Đủ tiêu chí ở mục 14 |
| 5 (tuỳ chọn) | Hermes chỉ đọc | Chỉ khi có việc cụ thể mà cron và notifier không làm được |
| 6 | Live vốn nhỏ, người duyệt từng lệnh, rồi mới tự động | Ký duyệt |

Khác với tài liệu: runtime trước Hermes; khoá lệnh lên P0; crypto ngắn hạn ra ngoài lộ trình cho tới khi có dữ liệu.

## 13. Test plan

- Đảo 18 test tái hiện thành regression test trong `tests/` cùng từng PR.
- Concurrency bằng **tiến trình** thật (bản hiện tại dùng thread với connection riêng).
- `kill -9` giữa: ghi config, submit order, book fill, sync.
- Fake sàn: timeout sau khi đã nhận lệnh; trade đến trễ hơn 120 giây; partial fill; khớp giá tốt hơn.
- Mất mạng 30 phút rồi khôi phục; đầy đĩa; DB bị khoá quá `busy_timeout`.

## 14. Tiêu chí Paper Auto sang Live

Các ngưỡng dưới là **đề xuất**, không phải chuẩn đã kiểm chứng.

1. P0 và P1 đã đóng.
2. 30 ngày chạy liên tục: 0 order trùng, 0 mismatch không giải thích được, 0 lần mở BUY trên dữ liệu stale.
3. Ít nhất 200 forecast trên các event độc lập đã resolve.
4. Skill so với thị trường có **cận dưới khoảng tin cậy 95% > 0**.
5. PnL paper sau phí dương; drawdown trong giới hạn đã đặt trước.
6. Đã diễn tập kill switch và khôi phục.
7. Live bắt đầu với vốn mà bạn chấp nhận mất hết, trần lệnh nhỏ, người duyệt.

Không đạt mục 4 thì không live, dù hạ tầng ổn định.

**Điều kiện bắt buộc trước khi chạy 24/7 (kể cả paper):** P0 xong, một instance duy nhất, tự khởi động lại, heartbeat có cảnh báo, không có private key.

## 15. Câu hỏi còn mở

- Bạn có đang chạy live không? Nếu có, P0 là việc khẩn: kiểm tra position trùng trong DB và chạy `sync`.
- Bạn đã có bao nhiêu forecast đã resolve?
- Ngân sách LLM mỗi ngày?
- Chấp nhận để limit order nằm chờ chốc lát để có hard cap share không?

## 16. Khuyến nghị cuối

| Nhóm | Nội dung |
|---|---|
| Sửa ngay | N1, N2, 5c, N3, N4, 1b, N5 |
| Hoãn | BASIS_UNKNOWN, provenance, trade ID, DNS rebinding, ECE |
| Bỏ | 6 trạng thái edge; Hermes điều phối trading; 8 module learning và cây strategy plugin làm trước khi có chiến lược thứ hai; tự chỉnh xác suất; crypto 5 phút bằng pipeline LLM |
| Giữ | PMBot giữ quyền tài chính; Paper trước; fail-closed; không retry mù; agent không có key; PR nhỏ kèm test |
| Thử nghiệm | Hard cap bằng limit order; `arb-scan --interval` nhiều ngày; Hermes chỉ đọc |
