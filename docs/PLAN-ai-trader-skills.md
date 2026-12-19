# Kế hoạch v3: áp dụng ai-trader-skills vào pmbot (0 → B → A → C)

## Context

Bạn đã cho tôi đọc 20 skill trong `~/projects/poly-trader/archive/ai-trader-skills`. Đối chiếu với pmbot, có 3 chỗ còn thiếu:

- **B.** Research chỉ cho ra một con số. Không có khoảng xác suất, không đối chiếu nhiều phương pháp, không có điều kiện vô hiệu hoá luận điểm.
- **A.** Kelly luôn cố định 0.5.
- **C.** Không có logic thoát lệnh.

Hai vòng review đã tìm ra thêm một lỗi kế toán có thật, xem phần 0. v3 gộp những điểm tôi đã kiểm tra lại trong code.

Ràng buộc:
- Không đổi `execute_order()`.
- Không đổi schema SQLite: trường mới nằm trong `raw_json`.
- Báo cáo cache cũ vẫn đọc được.
- Mỗi phần một commit.

Lưu kế hoạch vào `docs/PLAN-ai-trader-skills.md`, commit cùng phần 0.

---

## 0. Sửa lỗi P&L tính hai lần

Commit: `fix(accounting): count partial-sell P&L once in realized_pnl_today`

**Lỗi** (đã kiểm tra trong `db/repo.py`):
- `apply_sell_fill()` cộng P&L của lần bán vào `positions.realized_pnl`, và lệnh bán đó cũng được ghi `trades.realized_pnl`.
- `settle_position()` lấy P&L lúc settle cộng với `realized_pnl` đã có.
- `realized_pnl_today()` cộng cả bảng `trades` lẫn các position đã settle.

Vì vậy P&L của lần bán một phần bị đếm hai lần. Hàm này lại là đầu vào của daily loss limit trong `risk/mandate.py`.

**Cách sửa** (không đổi schema): `realized_pnl_today()` cộng
- `trades.realized_pnl` của các lệnh bán trong ngày;
- với position settle trong ngày, **chỉ phần P&L lúc settle**: `shares × (outcome − avg_price)`, tính từ `shares`, `settled_outcome` và `avg_price` còn lưu trong row.

`positions.realized_pnl` vẫn là tổng của cả vòng đời vị thế, dùng cho portfolio và calibration. Trước khi sửa, tôi sẽ kiểm tra `settled_positions()`, `calibration` và `portfolio` để chắc chúng chỉ đọc tổng đó.

**Regression test:** bán một phần +$10, settle phần còn lại +$75 → `realized_pnl_today` phải là $85 (code hiện tại cho ra $95), và mandate dùng đúng con số $85.

---

## B. Research có cấu trúc

Commit: `feat(research): add structured forecasting range and invalidation`

**B1. `research/types.py`**
- `MethodEstimate`:
  - `method`: Literal `base_rate` / `decomposition` / `evidence`;
  - `probability`: float 0–1;
  - `note`: str. Prompt yêu cầu note nêu prior hoặc reference class, bằng chứng đã dùng, lý do điều chỉnh và giới hạn.
- Thêm vào `ResearchOutput`:
  - `probability_low` / `probability_high`: `float | None`;
  - `method_estimates` và `invalidation`: `Field(default_factory=list)`.
- Validator:
  - **method trùng → output không hợp lệ**, xử lý như lỗi research hiện nay;
  - `low ≤ p ≤ high`.
- `RESEARCH_JSON_SCHEMA`:
  - mọi property nằm trong `required`;
  - `low` / `high` có kiểu `["number","null"]`;
  - `additionalProperties: false`;
  - `method` là `enum`;
  - không dùng `minItems: 3` (Anthropic không hỗ trợ). Việc đủ 3 method được kiểm tra trong code.
- Helper `method_status(r)`:
  - `ok` với spread nếu có đủ 3 method;
  - `insufficient` nếu có ít hơn 3.

  **Thiếu method không bao giờ được hiểu là các phương pháp đồng thuận.**

*Vì sao thiếu method chỉ là `insufficient`, không làm research thất bại:* mỗi lần research tốn tiền. Bắt chạy lại vì model chỉ trả 2 method là lãng phí. A sẽ tự giảm Kelly cho trường hợp này, nên vẫn an toàn.

**B2. `research/parse.py`** (chạy trước khi validate)
- Đổi phần trăm sang 0–1 cho `low`, `high` và từng method.
- Giá trị > 100, giá trị kiểu bool hoặc không phải số → output không hợp lệ.
- Chỉ kẹp `probability_yes` vào 0.01–0.99. Range và các method giữ trong 0–1.
- `low > high` → đổi chỗ.
- Chỉ có một đầu → đặt cả hai thành None. Không tự suy ra đầu còn lại.
- Range không chứa `p` → nới ra.
- Mỗi lần sửa ghi một dòng vào `normalization_notes`; dòng này hiện thành warning trong `analyze`.
- `_row_to_report()` đọc các trường mới; thiếu thì dùng mặc định.

**B3. `research/prompt.py`**
- 3 phương pháp:
  - base rate là prior;
  - decomposition để kiểm tra chéo; không mặc định các điều kiện độc lập;
  - evidence để cập nhật.
- Chỉ dùng log-odds khi có likelihood ratio có căn cứ. Không bịa ra tỉ lệ đó, không cộng phần trăm, không đếm một bằng chứng hai lần.
- Gọi là "plausible range", không gọi là confidence interval.
- Rà các thiên lệch.
- `invalidation`: 1–3 điều kiện cụ thể, quan sát được.
- Giữ nguyên quy tắc "không được biết giá thị trường".

**B4. `analyze` + agent `_analyze`**
- Dòng `Model 16% (range 10–24%)`.
- Section `Estimates by method` và `Would change my mind`.
- Warning khi các method lệch nhau quá ngưỡng (`Methods disagree`), khi thiếu method (`Insufficient method estimates`), và các dòng normalization note.
- JSON trả về đủ các trường mới.

## A. Kelly theo độ tin cậy

Commit: `feat(risk): adapt Kelly multiplier to research uncertainty`

**A1. `risk/kelly.py`**
- `KellyResult` thêm `multiplier` (hệ số **thực tế đã dùng**) và `multiplier_reasons`. Hai trường này đặt cuối dataclass, có giá trị mặc định, và có giá trị cả khi sizing bị skip.
- Output hiển thị đủ chuỗi tính: raw Kelly → multiplier → liquidity haircut → adjusted fraction.
- Hàm `kelly_multiplier_for(report, odds_mentions)`. Hệ số là `min(base, uncertain)` khi có bất kỳ lý do nào sau đây:

| Lý do |
|---|
| `low confidence` |
| `evidence C` / `evidence D` |
| `possible market-price anchoring` |
| `range 30pp wide` (> `research.max_range_width`) |
| `probability range unavailable` (báo cáo cũ, hoặc chỉ có một đầu) |
| `methods disagree` |
| `insufficient method estimates` |

Báo cáo cũ sẽ dùng quarter-Kelly cho tới khi được research lại. Đây là chủ ý.

**A2. Conservative edge: chỉ cảnh báo.**
- `p_cons` = `low` nếu mua YES, `1 − high` nếu mua NO.
- Nếu `p_cons − ask < min_edge`, hiện warning "Edge does not hold at the low end of the range".
- Không chặn lệnh, không thay point estimate trong Kelly. Chỉ bàn tới hard gate khi đã đo được tỉ lệ range bao đúng kết quả (xem Ngoài phạm vi).

**A3. `research/anchoring.py`: sửa thật.**
- Tên nền tảng đứng một mình (Polymarket, Kalshi, Betfair, …) **không** còn là tín hiệu neo giá.
- Chỉ gắn cờ khi tên nền tảng hoặc các từ odds/market đi kèm tín hiệu giá: `%`, `¢`, "odds", "priced", "implied", "trading at", hoặc số ở dạng odds.
- Chỉ dò trong text, **bỏ qua URL**.
- Các cụm "implied probability", "betting odds", "moneyline" vẫn bị gắn cờ trực tiếp.
- Nhãn: `possible market-price anchoring`.
- Test false positive: "Polymarket Documentation — docs.polymarket.com", "resolves via Polymarket rules", "Kalshi CEO said".
- Test true positive: "Kalshi has this at 18%", "trading at 62¢ on Polymarket".

**A4. Settings** (`config set` kiểm tra giá trị nằm trong (0, 1]):
- `risk.kelly_multiplier_uncertain` 0.25;
- `research.max_range_width` 0.20;
- `research.max_method_spread` 0.25.

Đây là các ngưỡng heuristic, cấu hình được.

**Giới hạn ghi vào README:** Kelly thích ứng chỉ áp vào cỡ lệnh **khuyến nghị** của `analyze`. `buy` gọi trực tiếp và `place_order` của agent vẫn đặt được lệnh lớn hơn.

## C. Lệnh `review`

Commit: `feat(review): add open-position thesis and exit review`

```text
pmbot review [--paper|--live] [--refresh] [--json]
```

**C1. Lấy dữ liệu**, làm một lần cho mỗi market.
- Luồng: gom vị thế mở theo `market_id` → lấy mỗi market **một lần** → lấy sổ lệnh của mỗi token đang giữ một lần → research mỗi market tối đa một lần → đánh giá từng vị thế.
- Hàm `fetch_markets_by_ids(ids, *, closed: bool | None)` trong `polymarket/public.py`:
  - `None` thì **bỏ hẳn** tham số `closed` khỏi request;
  - giữ chia batch 50;
  - trả về `(markets, missing_ids, error)`; không nuốt exception thành list rỗng.
- Cập nhật 3 chỗ gọi:
  - `settle` gọi với `closed=True`;
  - `review` gọi với `None`;
  - `commands/misc.py`, chỗ backtest đang dùng `_fetch_many` cho market chưa resolve, gọi với `None`. Điều này sửa luôn lỗi backtest không thấy market còn mở.
- ID không phải số: kiểm tra lại SDK. Nếu SDK không nhận thì đưa vào `missing_ids` (dẫn tới `UNKNOWN`), không âm thầm bỏ.

**C2. Thanh lý** (`trading/liquidation.py`, hàm thuần). Đọc sổ của **đúng token đang giữ** qua `asset_id`; bid NO lấy từ sổ của token NO.

`LiquidationEstimate` gồm:
- `requested_shares`, `liquidatable_shares`, `unliquidated_shares`;
- `gross_proceeds`, `gross_vwap`, `best_bid`;
- `net_proceeds = None`, `net_vwap = None`, vì pmbot chưa có mô hình phí. Output ghi "gross, before fees".

Quy tắc:
- VWAP chỉ tính trên phần thật sự khớp được. Không lấy nó nhân với toàn bộ số share.
- Đây là ảnh chụp tại một thời điểm, có ghi `book_at`.

**C3. Bảng luật** trong hàm thuần `review_position(...)`.

Định nghĩa:
- `q` = xác suất model cho phía đang giữ.
- Khoảng cho phía giữ: YES là `[low, high]`, NO là `[1 − high, 1 − low]`.
- `hold_edge = q − gross_vwap`.
- `hold_edge_low = q_low − gross_vwap`.

| # | Điều kiện | Action |
|---|---|---|
| 1 | lỗi hoặc timeout API, hoặc không tìm thấy market | `UNKNOWN` (kèm lỗi) |
| 2 | `resolved_yes()` là True/False | `SETTLE` |
| 3 | closed nhưng chưa có kết quả | `WAIT RESOLUTION` |
| 4 | chưa có report | `RESEARCH` |
| 5 | report có `stale_reason` | `REFRESH` |
| 6 | không có bid hoặc không lấy được sổ | `NO EXIT LIQUIDITY` |
| 7 | `hold_edge < −review.exit_edge_buffer` | `EXIT` |
| 8 | `hold_edge < review.min_hold_edge` | `REASSESS` (edge mỏng; không gọi là take profit) |
| 9 | `hold_edge ≥ min` nhưng `hold_edge_low < 0` | `HOLD ⚠ uncertain` |
| 10 | còn < `review.ending_soon_hours` đến *expected* end | `WATCH` |
| 11 | còn lại | `HOLD` |

Lý do của EXIT và REASSESS nêu cả point estimate và range. Luật 9 bỏ qua khi không có range; luật 10 bỏ qua khi không có end date.

*Không có action `CHECK THESIS` và `REDUCE`:*
- Mọi report mới đều có `invalidation`. Nếu đó là một luật, nó sẽ che mất EXIT ở mọi dòng. Vì vậy `invalidation` chỉ là checklist in dưới bảng.
- `hold_edge` tính trên mỗi share nên đồng đều cho cả vị thế. Bán một phần chỉ có lý do khi sổ lệnh không đủ sâu, và trường hợp đó đã hiện qua "fills 120/500".

**C4. Output**

Cột của bảng: Market · Side · Shares · Entry · Best bid · VWAP (fills x/y) · Est. P&L · Model (range) · Action · Why.

- **Est. P&L** = `gross_proceeds − liquidatable_shares × avg_price`, chỉ tính trên phần khớp được. Phần không khớp được ghi riêng.
- **`suggested_command`** (EXIT / REASSESS) là lệnh **market có slippage**, không lấy VWAP làm giá limit:
  `pmbot sell <slug> <liquidatable_shares> <side> --paper|--live --slippage 0.02`
  - luôn ghi rõ chế độ;
  - `execute_order()` sẽ đọc lại sổ lệnh khi thực thi;
  - output ghi rõ "suggestion only, fill not guaranteed".
- **Kill switch đang bật:** dòng gợi ý ghi "blocked: kill switch is on (`pmbot mandate` to release)".
- `Check thesis:` in danh sách `invalidation` để người dùng tự kiểm tra; không tự phát hiện.
- Footer:
  - "Positions from pmbot's local ledger only";
  - với live, thêm "partial fills may not be reflected".
- **review không bao giờ gọi `execute_order()`.**

**C5. `--refresh`.** Gọi `get_research(cache_only=not refresh, market_prob=…)` và **không** truyền `refresh=True`. Như vậy chỉ report thiếu hoặc cũ bị research lại; report còn mới vẫn lấy từ cache.
- In trước "N to refresh, M left today".
- Hết budget → các dòng còn lại vẫn là `REFRESH` và kèm thông báo.

**C6. Đăng ký lệnh**
- `parse_args.py`: thêm `review` vào `COMMANDS`. Không có flag mới.
- `help.py`: thêm `HELP["review"]` (usage, summary, bảng action) và đưa vào nhóm "Account & risk".
- `dispatch.py`: gọi `handle_review(a, db, paper)`.
- `agent/tools.py`: tool `review_positions`:
  - input rỗng, chỉ đọc, chỉ dùng cache, không có đường nào dẫn tới `execute_order`;
  - kết quả trả về kèm các giới hạn dữ liệu: nguồn là ledger, report cũ hay mới, `book_at`, số share khớp được, có range hay không.
- System prompt của agent:
  - research hoặc refresh cần người dùng đồng ý vì tốn phí;
  - mọi lệnh bán cần được duyệt riêng;
  - không được nói đã kiểm tra toàn bộ ví.
- Settings mới:
  - `review.min_hold_edge` 0.02;
  - `review.exit_edge_buffer` 0.01;
  - `review.ending_soon_hours` 24.

---

## Skill và tài liệu

- **`SKILL.md`**:
  - Phase 3 đọc range, các method, invalidation, multiplier và lý do, conservative edge.
  - Red flag: methods disagree hoặc insufficient, possible anchoring.
  - Phase 6 dùng `review --paper --json`.
  - Với EXIT / REASSESS: trình bày `suggested_command`, rồi đi qua safety checklist như một lệnh bán.
- **`references/forecasting.md`** (mới): 3 phương pháp, log-odds có điều kiện, các thiên lệch, cách phản biện ước lượng của người dùng, và những phần không lấy từ skill gốc.
- Cookbook, workflow, README, GUIDE, AGENTS cập nhật trong commit của từng phần.
- **Mục "Known limitations"** trong AGENTS.md và README:
  1. `buy`/`sell` trực tiếp và `place_order` của agent không chạy qua 6 risk gate.
  2. Kill switch chặn cả lệnh SELL.
  3. Circuit breaker đọc snapshot có thể đã cũ.
  4. Vị thế ngoài ledger không được tính trong concentration check.
  5. Kelly thích ứng chỉ là khuyến nghị.
  6. **Khớp một phần trên live:** `orders.py` chỉ cập nhật ledger khi `status == "matched"`, nên lệnh khớp một phần có thể không được ghi.

  Kết luận ghi rõ: chưa dùng khuyến nghị thoát lệnh của review trên live cho tới khi điểm 6 được sửa. Mỗi điểm sẽ là một commit riêng sau C.

## Test

**0:** regression bán một phần → settle → `realized_pnl_today` → mandate.

**B:**
- parse các trường mới;
- đổi phần trăm sang 0–1;
- giá trị > 100, kiểu bool → không hợp lệ;
- giữ endpoint 0 và 1;
- đổi chỗ low/high; chỉ có một đầu → None; nới range;
- method trùng → không hợp lệ; thiếu method → `insufficient`; chỉ một method → không có spread;
- đọc được cache cũ; round-trip qua SQLite;
- schema đạt yêu cầu strict của cả Anthropic và OpenAI;
- OpenAI-compatible ở JSON mode vẫn parse được;
- prompt không chứa giá thị trường.

**A:**
- từng lý do riêng lẻ và nhiều lý do cùng lúc;
- báo cáo cũ không có range;
- thiếu method;
- base < 0.25;
- conservative edge âm chỉ sinh warning;
- config không hợp lệ;
- multiplier có giá trị cả khi skip;
- số share giảm đúng tỉ lệ;
- anchoring: cả false positive lẫn true positive.

**C:**
- market mở, closed chưa có kết quả, không tìm thấy, lỗi hoặc timeout API, lỗi sổ lệnh;
- bid YES và bid NO lấy từ sổ của chính token đó;
- VWAP; sổ không đủ độ sâu (không nhân VWAP lên toàn bộ); VWAP khác giá limit;
- cùng market giữ cả YES và NO; cùng market ở cả paper và live;
- research chỉ một lần mỗi market;
- report cũ không hiện như mới;
- hết budget refresh;
- không có range; không có end date;
- kill switch đang bật;
- gợi ý giữ đúng `--paper`/`--live`, dùng `--slippage`, không có giá limit;
- monkeypatch `execute_order` để test fail nếu bị gọi;
- parser: `review`, `review --paper --json`, `review --refresh`.

## Kiểm chứng

1. Sau mỗi commit: `.venv/bin/pytest -q`, `ruff check src tests`, `mypy src`.
2. Chạy thử paper trong `PM_BOT_HOME` tạm: `buy --paper --yes`, `review`, `review --json`, `help review`. Kiểm tra không có lệnh live nào trong `trades`.
3. Gọi Haiku 5.5 thật đúng **một** lần (vài cent) để thử schema mới. OpenAI chỉ kiểm bằng test, vì chưa có key.
4. Commit và push.

## Ngoài phạm vi (follow-up sau C)

- Sửa partial fill.
- Kill switch: tách `halt_new_exposure` và `emergency_freeze`; cho phép lệnh bán giảm rủi ro.
- Áp policy ngay tại `execute_order`.
- Đồng bộ portfolio trước khi kiểm tra rủi ro.
- Shadow evaluation: Brier score và log loss của range, tỉ lệ range bao đúng kết quả (thêm vào `calibration`), so half-Kelly với Kelly thích ứng. Chỉ sau đó mới bàn tới hard gate.
- Mô hình phí, guardrails cho agent, giảm cỡ lệnh theo drawdown, arbitrage, cải tiến backtest.
