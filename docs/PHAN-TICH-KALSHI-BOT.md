# Phân tích chuyên sâu: OctagonAI/kalshi-trading-bot-cli và bản port sang Polymarket

## 1. Repo gốc là gì?

`kalshi-trading-bot-cli` (OctagonAI, v2.3.x, ~45 nghìn dòng TypeScript, chạy trên Bun) là một **CLI giao dịch thị trường dự đoán (prediction market) có AI**, dành cho sàn **Kalshi** (sàn được CFTC quản lý tại Mỹ). Mục tiêu: tìm **edge** — chênh lệch giữa xác suất "thật" do mô hình ước lượng và giá thị trường — rồi định cỡ lệnh và đặt lệnh có kiểm soát rủi ro.

### Luồng lõi

```
Thị trường Kalshi ──► Octagon Research API ──► xác suất mô hình (model prob)
        │                                              │
        └──── order book (bid/ask) ──────────► edge = model prob − giá thị trường
                                                       │
                                   half-Kelly trên giá ask thực thi được
                                                       │
                     5 cổng rủi ro: kelly · liquidity · correlation · concentration · drawdown
                                                       │
              circuit breaker + mandate/kill switch tại "chokepoint" đặt lệnh (orders-v2)
                                                       │
                                     Kalshi REST (ký RSA) ──► SQLite ledger
```

### Thành phần chính

| Mảng | Nội dung |
|---|---|
| Nghiên cứu | Gọi **Octagon** (API trả phí) để lấy xác suất, drivers, catalysts, nguồn; cache trong SQLite, tốn "credits" |
| Edge | `edge = modelProb − marketProb`, phân loại độ tin cậy, lưu `edge_history` |
| Định cỡ | Kelly nhị phân `f* = edge/(1−p)` (YES) và `|edge|/p` (NO), nhân 0.5 (half-Kelly), trần % bankroll, haircut khi thanh khoản mỏng |
| Rủi ro | 5 cổng kiểm tra trước khi thực thi + circuit breaker (lỗ trong ngày / drawdown từ `risk_snapshots`) + **mandate** (trần số hợp đồng, notional, lỗ ngày) + **kill switch**, áp ở đúng một chỗ đặt lệnh |
| Đánh giá | Backtest (Brier score, skill so với thị trường, Wilson CI, ROI cược phẳng), calibration, "reflection lessons", hypotheses |
| Vận hành | Paper trading, daemon quét định kỳ, cảnh báo, WhatsApp gateway, themes/clusters/baskets/correlate (dựa trên Octagon) |
| Giao diện | TUI toàn màn hình (pi-tui), agent hội thoại đa provider (LangChain: OpenAI mặc định gpt-5.4, Anthropic, Google, xAI, OpenRouter, Ollama) với các tool `kalshi_search`, `kalshi_trade`, `portfolio`, `edge_query`, `risk_status`, `scan`, `octagon_report`, `web_search`, `web_fetch` |
| Tự động hoá | Mọi lệnh có `--json` với envelope `{ok, command, data, timestamp}` để script/agent khác gọi |
| Telemetry | Bật mặc định |

## 2. Đánh giá, nhận định

**Điểm mạnh**

- **Kỷ luật rủi ro tốt hơn mặt bằng bot mã nguồn mở**: định cỡ trên giá *thực thi được* (ask), không phải mid; 5 cổng độc lập; mandate và kill switch nằm ở *chokepoint* duy nhất nên agent AI không thể "lách".
- **Vòng phản hồi có đo lường**: backtest bằng Brier/skill so với thị trường và calibration theo danh mục — thứ quyết định bot có thật sự có edge hay không.
- **Thiết kế cho tự động hoá**: `--json` nhất quán, mã lỗi rõ ràng.
- Paper trading dùng chung đường đi với live → test chiến lược an toàn.

**Điểm yếu / rủi ro**

- **Phụ thuộc nặng vào Octagon** (trả phí, đóng). Không có Octagon thì "edge" gần như không có nguồn. Octagon hiện **chưa hỗ trợ Polymarket** ("coming soon" — [skills.sh/octagonai](https://skills.sh/octagonai/skills/prediction-markets-analysis), [G2](https://ai.g2.com/marketplace/tools/octagon)).
- **"Edge cơ học"**: nếu xác suất của nhà cung cấp nghiên cứu bị neo theo giá thị trường, edge chỉ là nhiễu quanh giá. Repo phải phát hiện chuyện này *sau khi* đã có kết quả.
- **Bề mặt quá lớn** (TUI, gateway, daemon, baskets…) → khó kiểm toán, nhiều chỗ có thể sai, khó bảo trì cho cá nhân.
- **Telemetry bật mặc định** — không phù hợp với công cụ cầm khoá ví/tài khoản.
- Như mọi bot dựa trên LLM: xác suất của LLM chưa chắc đã được hiệu chỉnh tốt; phải tin vào số liệu calibration, không phải vào lời giải thích hay.

**Kết luận**: kiến trúc quản trị rủi ro đáng học; phần "trí tuệ" (nguồn xác suất) là điểm yếu nhất và là thứ cần thay khi port.

## 3. Polymarket hiện nay (kiểm tra tại github.com/Polymarket, 12/2026)

| Repo | Trạng thái |
|---|---|
| `clob-client` (TS v1), `py-clob-client`, `rs-clob-client`, `ctf-exchange` | **Archived** |
| `clob-client-v2` | **Deprecated** → chuyển sang `ts-sdk` |
| **`ts-sdk`** → package **`@polymarket/client`** (0.24.x, Node ≥ 24 / Bun) | **SDK hợp nhất hiện hành**: Gamma (thị trường/sự kiện), CLOB (order book, giá, lệnh), Data API (vị thế) |
| `polymarket-cli` (Rust), `agent-skills`, `real-time-data-client` | Công cụ/tham khảo chính thức |

Điểm mới của **Protocol V2** mà code phải xử lý: collateral **pUSD** (6 chữ số thập phân), position ID V2 song song với token ID CTF V1 (`assetId` nhận cả hai), **Deposit Wallet** là mặc định (ngoài EOA / Poly Proxy / Poly Safe), thị trường **neg-risk** (nhiều kết cục loại trừ nhau trong một event), `createPublicClient()` / `createSecureClient({ signer })`, lệnh limit/market (FAK/FOK), trả về `ok:false` thay vì throw khi bị sàn từ chối.

## 4. Ánh xạ Kalshi → Polymarket trong bản port

| Khái niệm Kalshi | Polymarket (bản này) |
|---|---|
| ticker / event ticker | market slug, URL polymarket.com, condition ID, market ID; event slug |
| contract YES/NO giá cent | outcome token YES/NO, giá 0–1 USD (pUSD) |
| NO ask = 100 − YES bid | NO ask ≈ 1 − YES bid (sàn khớp lệnh bù trừ) |
| Ký RSA từng request | Ví EVM ký lệnh qua `@polymarket/client` (+ API credentials L2 tuỳ chọn) |
| Số dư USD | `fetchBalanceAllowance(COLLATERAL)` (pUSD) + giá trị vị thế từ Data API |
| Category (series) | category/tags của Gamma; thêm quy tắc **neg-risk**: tối đa một "chân" cho mỗi event loại trừ |
| Octagon probability | `ResearchProvider`: Claude + web search phía server, hoặc model tương thích OpenAI + Tavily |
| Octagon credits | `research.daily_limit` + cache TTL (≤24h → 1h, ≤7 ngày → 6h, còn lại 24h) |
| Giá thị trường hiển thị | midpoint, hoặc giá khớp cuối nếu spread > $0.10 (đúng quy tắc của polymarket.com) |
| Kết quả settle | thị trường `closed` và giá outcome về 1/0 |

## 5. Những quyết định thiết kế khác biệt

1. **Không cho mô hình thấy giá** khi nghiên cứu → tránh edge cơ học ngay từ đầu (thay vì phát hiện sau). Kèm **evidence grade A–D**; grade D bị đánh dấu "edge yếu", không bắn cảnh báo và không đề xuất đặt lệnh.
2. **Một chokepoint đặt lệnh** (`src/trading/orders.ts`): kiểm tra tick size, min size, trạng thái thị trường, slippage, circuit breaker, mandate → paper hoặc live → ledger + audit. Agent chat chỉ đặt lệnh được qua đây **và** sau khi người dùng xác nhận từng lệnh.
3. **Dùng fill thật** từ `makingAmount/takingAmount` khi lệnh khớp để ghi giá trung bình và số lượng chính xác.
4. **Thu gọn phạm vi**: bỏ TUI pi-tui (thay bằng REPL readline), bỏ WhatsApp gateway, themes/baskets/clusters (phụ thuộc Octagon), bỏ telemetry.
5. **Agent Claude** dùng vòng lặp Messages API tự viết (không dùng Managed Agents) vì tool cần khoá ví cục bộ và bước duyệt của con người; bật **server-side fallbacks** cho các lượt bị bộ lọc an toàn từ chối.

## 6. Rủi ro & lưu ý pháp lý

- Polymarket **chặn theo khu vực địa lý** với một số quốc gia; người dùng tự chịu trách nhiệm tuân thủ.
- Dùng **ví riêng, số tiền nhỏ**; khoá riêng chỉ nằm trong `~/.polymarket-bot/.env` (quyền 0600).
- Luôn chạy paper trading và xem `calibration`/`backtest` trước khi tin vào edge.
