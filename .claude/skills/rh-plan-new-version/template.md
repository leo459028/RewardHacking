# RewardHacking `vX.Y.Z` 版本開發與功能規劃書 (`vX_Y_Zplan.md`)

- **專案名稱**：RewardHacking — Autonomous Agent Guardrail & Governance Control Plane
- **當前基線版本**：`vA.B.C`（`main` @ `<commit>`；Alembic Head：`<head>`；測試基線：`<N> passed`；瀏覽器 E2E `<M>` 個主要視圖）
- **目標規劃版本**：`vX.Y.Z`
- **系列定位**：（引用 `docs/roadmap.md` 的系列定位，一句話）
- **本版定位**：（一句話）
- **文件規範依據**：`AGENTS.md` 第 0–6 節；2.3 評估不變量。
- **分支**：從 `main` @ `<commit>` 建立本地分支 `vX.Y.Z`。

---

## 1. 為什麼這樣規劃？

### 1.1 背景（使用者討論結論，YYYY-MM-DD）
1. （使用者已確認的決定，逐條列出）

### 1.2 原始碼盤點出的具體缺口（已核實）

| 缺口 | 問題 | 證據（`file:line`） | 影響 |
| :--- | :--- | :--- | :--- |
| Gap 1 | | | |

### 1.3 版本邊界
- **`vX.Y.Z`（本版本）**：
  1.
- **不在本版範圍**：
  -

### 1.4 設計決議（實作時以本節為準）

「連動」欄列出這個決議會改變的既有決議、Known Boundaries、驗收條件或既有測試；沒有就寫「無」。

| 編號 | 主題 | 決議 | 連動 |
| :--- | :--- | :--- | :--- |
| D1 | | | |

### 1.5 安全預設檢查表

只在本版觸及設定、權限、映像或並行時逐題回答；否則整節寫「不適用：<原因>」。

1. **零設定行為**：什麼都不設、從映像直接跑，新功能是開還是關？會不會不需認證就能用？
2. **誰能呼叫**：每個新端點、Dashboard 動作、CLI 的角色與 tenant 範圍；強制點在哪個服務函式？Dashboard 與 API 是否一致？
3. **記錄了誰**：每個寫入記錄的 actor；API 認證關閉時記成什麼？
4. **正式環境判斷**：有沒有用 `Settings.is_production_like` 以外的方式判斷環境？
5. **修正之後還留下什麼**：如果這個功能被濫用，升級或修正後殘留的狀態（金鑰、資料、設定）如何找出？
6. **祕密與檔案**：有沒有新的祕密、金鑰檔、本機路徑會進映像、log、測試報告或 git？
7. **文件宣稱**：新增或改變的預設值寫在哪些文件，有沒有測試對照（`tests/test_v164_doc_facts.py`）？
8. **並行**：有沒有「最多一筆」「不可重複」的宣稱？Postgres 怎麼驗證（`@pytest.mark.postgres`）？

---

## 2. 功能目標與驗收標準

### 功能一：
- （可驗證的具體行為；含錯誤情況與單向安全不變量）

---

## 3. UI / Dashboard 驗證指引
1. （路徑、輸入、預期畫面）
- E2E Scenario：（`scripts/browser_manual_test.py` 新增內容；不得破壞 live 資料）

---

## 4. 實作設計與受影響模組

| 模組 | 變更 |
| :--- | :--- |
| | |

---

## 5. 驗證測試套件與指令

### 5.1 新增測試檔 `tests/test_vXYZ_<feature>.py`（規劃約 N 個）
-

### 5.2 指令
```bash
python scripts/phase_check.py tests/test_vXYZ_<feature>.py
python scripts/release_gate.py --out <scratchpad>/release_gate.md
```

---

## 6. 實作後需同步更新的文件
README、`docs/OVERVIEW.md`、`docs/roadmap.md`、`docs/manual_test.md`、`docs/testing_guide.md`、`docs/test_report.md`，以及受影響的 `docs/*.md`、`AGENTS.md`（Quick Map、Alembic head）。

---

## 7. 需記錄至 `docs/test_report.md` 的測試數據
- Stage 2 實際輸出（`release_gate.py` 摘要）、全量 pytest 通過數、Docker `alembic current`、E2E 視圖數與 live ID。

---

## 8. 已知邊界（需寫入文件）
-

---

## 9. 實作進度紀錄（Implementation Progress Log）

> 依 `AGENTS.md` 第 1 節第 7 項維護。接手時先讀本節，再執行 `git status`、`git diff`；工作區乾淨且本表已記錄 HEAD 的 Stage 1 通過時，不必重跑 Stage 1。
> Commit：每階段 Stage 1 通過並更新本表後 `wip(vX.Y.Z): P<n> ...`（`python scripts/phase_check.py ... --commit`）；Stage 2 全數通過並寫入 test report 後 `feat(vX.Y.Z): ...`。不 push。
> 分支：`vX.Y.Z`（本地，從 `main` @ `<commit>` 建立）。
> 階段數依 `AGENTS.md` §3 與 `docs/testing_guide.md` § Release Sizing：一個階段＝一個 session、一個主題、可獨立測試，約 1,000–1,800 行（含測試）；一版是一個能整體審查的主題，約 4–8 個階段，最多一個最高風險改動；超過 8 個要在本節說明為什麼不拆；超過 5 個要在 P2 結束開 draft PR、每階段 push（需使用者授權）、中途與最後各做一次 `/code-review high`。

| 階段 | 內容 | 狀態 | 變更檔案 | Stage 1 結果 | 備註／下一步 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| P1 | | 未開始 | | | |
