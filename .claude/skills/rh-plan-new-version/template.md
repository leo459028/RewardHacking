# RewardHacking `vX.Y.Z` 版本開發與功能規劃書 (`vX_Y_Zplan.md`)

- **專案名稱**：RewardHacking — Autonomous Agent Guardrail & Governance Control Plane
- **當前基線版本**：`vA.B.C`（`main` @ `<commit>`；Alembic Head：`<head>`；測試基線：`<N> passed`；瀏覽器 E2E `<M>` 個主要視圖）
- **目標規劃版本**：`vX.Y.Z`
- **系列定位**：（引用 `docs/roadmap.md` 的系列定位，一句話）
- **本版定位**：（一句話）
- **文件規範依據**：`AGENTS.md` 第 0–6 節；2.3 評估不變量；執行方式依 `docs/dev_workflow.md`（一次開工授權、AI 並行開發、自動驗收與推進、最後一次人工驗收）。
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

> 依 `AGENTS.md` 第 1 節第 7 項維護。接手時先讀本節與 `docs/plan/vX_Y_Z_run/STATE.md`，再執行 `git status`、`git diff`、`git worktree list`；工作區乾淨且本表已記錄 HEAD 的 Stage 1 通過時，不必重跑 Stage 1。
> Commit（只在本機）：每階段 Stage 1 與全量測試通過並更新本表後 `wip(vX.Y.Z): P<n> ...`（`python scripts/phase_check.py ... --commit`）；階段內的整合點用子編號 `wip(vX.Y.Z): P<n>.<k> ...`（只需指定測試的 Stage 1）；Stage 2 全數通過並寫入 test report 後 `feat(vX.Y.Z): ...`。**開發期間不 push、不開 draft PR**；全部階段、必要審查與本機發布關卡通過後，依 10.1 的開工授權一次 push 並建立 PR。
> 分支：`vX.Y.Z`（本地，從 `main` @ `<commit>` 建立）。只有主代理在這個分支上提交。
> 階段數依 `AGENTS.md` §3 與 `docs/testing_guide.md` § Release Sizing：一個階段＝一個主題、可獨立測試，約 1,000–1,800 行（含測試）；一版是一個能整體審查的主題，最多一個最高風險改動。階段數依工作量決定，不固定：本版 <N> 個，理由：<…>（超過 8 個要說明為什麼不拆版）。超過 5 個要在中途（<第幾階段> 結束）與 PR 前各做一次 `/code-review high`。同一個主 session 可以連續執行多個階段，每階段仍獨立驗收、記錄與提交，通過後直接接下一階段。

| 階段 | 內容與工作包（10.2） | 狀態 | 變更檔案 | Stage 1／全量 | 備註／下一步 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| P1 | | 未開始 | | | |

---

## 10. AI 自動執行計畫（主代理＋動態子代理）

> 規則以 `docs/dev_workflow.md` 為準（角色、品質關卡、人工介入、Git、恢復、串行降級），本節只寫本版特有的內容，不重抄規則。使用者批准本計畫並送出 10.1 的開工訊息後，主代理自動執行全部階段；每階段通過驗收就直接接下一階段，例行進度只記錄與回報，不等確認。

### 10.1 開工授權（使用者批准時使用；主代理原文抄進 `STATE.md`）

```text
開工 vX.Y.Z：批准 docs/plan/vX_Y_Zplan.md，並依其 10.1 節授權自動執行（本機 commit；全部階段、必要審查與本機發布關卡通過後 push、建立 PR、修正 CI；不含合併與發布）。
```

| 項目 | 本版內容 |
| :--- | :--- |
| 授權的 Git 操作 | 建立或切換本機分支 `vX.Y.Z`；子提交點、階段 commit、發布 commit、修正 commit（都在本機）；全部階段、必要審查與本機發布關卡通過後 `git push origin vX.Y.Z`、建立 PR、為修正 CI 再 push |
| 提前 push | 無（只有某項檢查僅存在於 CI 時才填：哪個階段之後、為了哪項檢查） |
| 不在授權內 | 合併 PR、建立 Release 或 tag、force push、rebase／squash／reset、刪除分支或遠端 ref、`--no-verify`、變更 GitHub 設定／分支保護／`.claude/settings.json` 權限、為了讓檢查通過而改 workflow、本計畫範圍以外的工作 |
| 並行上限 | 實作 <n> 個、審查 <m> 個（依機器與額度；主代理要留資源跑全量測試） |
| 自動續跑排程 | 不建立（要建立須使用者在開工時同意） |

`git push` 在專案設定是 `ask`：開工授權不取代那個核准提示。集中 push 時出現一次，每次 CI 修正再一次。

### 10.2 並行工作包、寫入範圍與相依關係

| 工作包 | 內容 | 寫入範圍（檔案） | 前置（已提交的點，或「介面」） | 整合階段 | 模型 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| A1 | | | 開工 | P1 | 預設 |

- 一個檔案同一時間只屬於一個進行中的工作包。高風險檔案（`AGENTS.md` §5 審查表）加＊，由主代理親自讀差異。
- 熱點檔案（多個工作包會改；後者一律從前者已提交的版本切出）：

| 檔案 | 依序的寫入者 |
| :--- | :--- |
| | |

### 10.3 共用介面契約
- （並行工作包共用的函式簽章、錯誤碼、payload 鍵，開工前定案。要改時，提出的工作包停下來回報，主代理更新本節與受影響的簡報後再繼續。）

### 10.4 並行時程

| 時段 | 階段 | 同時進行的工作包 | 預先開發（差異先存檔） | 這個時段結束的條件 |
| :--- | :--- | :--- | :--- | :--- |
| 0 | — | 能力實測（`docs/dev_workflow.md` §3 第 0 步） | | 結果寫進 `STATE.md` |
| 1 | P1 | | | Stage 1＋全量 → 本機提交 **P1** |

- 關鍵路徑：<…>；無法並行的串行鏈：<…>。
- 串行降級：環境不支援並行時（`docs/dev_workflow.md` §10），依上表的相依順序一次一個工作包；所有關卡不變。

### 10.5 自動驗收
- **工作包關卡**（`docs/dev_workflow.md` §4）：簡報 → 實作 → 機械檢查 → 套用差異 → 主代理重跑 → 獨立審查 → 最多兩輪修正。本版要另外確認「沒有產品變更時新測試會失敗」的高風險工作包：<…>。
- **階段關卡**（`docs/dev_workflow.md` §5）：工作包全數通過、每條驗收對得到測試、Stage 1＋全量、更新第 9 節／handoff／`STATE.md`、本機 commit、直接接下一階段。本版需要額外檢查的階段（Postgres、Docker、瀏覽器流程）：<…>。
- **獨立審查**：`/code-review high` 在 <中途階段> 結束（超過 5 個階段時）與 PR 前；全新 venv 全量在同一個中途點與 push 前。

### 10.6 Git 策略
- 每階段驗收通過後在分支 `vX.Y.Z` 本機 commit；開發期間不 push、不開 draft PR。
- 最後一個階段：`/code-review high` → Stage 2 → 寫 test report → 發布 commit → 全新 venv 全量、資安與個資檢查 → 一次 push、建立 PR（描述列審查發現與處理、高風險檔案）→ 讀 CI；失敗由主代理修正、重新驗證後再 push。
- 合併與發布：等使用者明確下令（`AGENTS.md` §5）。

### 10.7 進度檔與中斷恢復
- 進度檔：`docs/plan/vX_Y_Z_run/STATE.md`（由 `state_template.md` 建立）；同資料夾放 `briefs/`、`reports/`、`patches/`、`logs/`。git 忽略、不上傳。
- 續跑指令（任何 session 輸入即可）：`續跑 vX.Y.Z`。恢復程序依 `docs/dev_workflow.md` §9：以檔案與 git（發布後再加遠端分支、PR、CI）為準、不靠對話記憶；先接手並確認開工授權有效，再從第一個未完成的動作繼續；已通過的工作包不重做，已存在的 commit、push、PR 不重複；無法歸屬的未提交變更先存成差異檔，不丟棄。

### 10.8 需要使用者介入的事項
只有 `docs/dev_workflow.md` §6 的五類：要改已定的重大決策／需求／不變量或放寬檢查、超出授權、同一問題兩輪修正未解、只有使用者能做的環境／權限／外部操作、最終驗收與合併發布。遇到時該項暫停，不受影響的工作照常進行。本版已知會遇到的：

| 事項 | 什麼時候 | 期間照常進行的工作 |
| :--- | :--- | :--- |
| `git push` 的核准提示 | 集中 push 與每次 CI 修正 | — |
| Docker Desktop 要開著 | <哪些階段> | <…> |
| 最終驗收、下令合併與發布 | PR 的必要檢查通過後 | — |

### 10.9 最終交付
PR 的必要檢查通過後，主代理停下來一次回報（`docs/dev_workflow.md` §11）：各階段與 commit、PR 連結、實測數字、審查發現與處理、高風險檔案的審查建議、與計畫的差異、沒有跑的檢查與原因、已知邊界；然後等使用者最終驗收並下令合併與發布。
