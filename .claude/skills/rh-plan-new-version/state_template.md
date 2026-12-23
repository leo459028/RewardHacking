# vX.Y.Z 執行狀態（STATE）

> 主代理的進度檔，git 忽略、不上傳。規則在 `docs/dev_workflow.md` §9；本版的工作包與時程在 `docs/plan/vX_Y_Zplan.md` 第 10 節。
> 恢復時（`續跑 vX.Y.Z`）：先讀本檔，再對照 `git status`、`git log --oneline -5`、`git branch --show-current`、`git worktree list`；不一致以 git 為準並更正本檔。
> 更新時機：每次派工、收到報告、套用差異、工作包通過、提交之後。

## 現況
- 狀態：**尚未開工**（等使用者批准計畫並送出開工訊息）
- 分支／HEAD：`vX.Y.Z` @ `<commit>`
- 目前階段／時段：—
- 執行方式：並行／串行降級（原因：—）
- 主代理（owner）：—（開工或接手時填 session 與時間）
- 心跳：—（最後更新時間；預計靜默到）
- 最後一個提交：—

## 開工授權（使用者原文，開工時抄入；之後不得自行擴大）
> —

- 授權的 Git 操作：本機子提交點／階段 commit／發布 commit／修正 commit；全部階段、必要審查與本機發布關卡通過後 push、建立 PR、修正 CI 再 push。
- 提前 push：無。
- 不在授權內：合併、Release／tag、force push、rebase／squash／reset、刪除分支、變更 GitHub 或權限設定、計畫範圍以外的工作。

## 能力實測（開工第 0 步）
| 項目 | 預期 | 實測 |
| --- | --- | --- |
| worktree 路徑與分支名 | `.claude/worktrees/…` | |
| 起始 commit／能否切到指定 SHA | 可切到簡報的基準 SHA | |
| `core.hooksPath`、編輯後 lint hook | 沿用 | |
| 能否寫到工作區以外 | 不能 | |
| 指定測試檔可跑 | 可以 | |

## 工作包
狀態：`pending`／`briefed`／`dispatched`／`returned`／`applied`／`verified`／`reviewed`／`accepted`／`fix-1`／`fix-2`／`parked`

| 工作包 | 狀態 | 基準 SHA | 子代理 ID | 工作區 | 差異檔（SHA-256） | 主代理重跑結果 | 審查結論 |
| --- | --- | --- | --- | --- | --- | --- | --- |

## 檔案鎖
| 檔案 | 工作包 | 自 |
| --- | --- | --- |

## 階段驗收紀錄
| 階段／子提交點 | commit | Stage 1 | 全量 | 其他（Postgres、審查、E2E） | 驗收條目 → 測試 |
| --- | --- | --- | --- | --- | --- |

## 發布與交付
| 步驟 | 結果 |
| --- | --- |
| `/code-review high`（中途／PR 前） | |
| Stage 2（`release_gate.py` 摘要） | |
| 全新 venv 全量、資安與個資檢查 | |
| push、PR 連結 | |
| CI（必要檢查）與修正回合 | |
| 最終交付報告 | |

## 待使用者處理
- —

## 實測數字（用來修正之後的估計）
| 工作包 | 實作耗時 | 修正回合 | 子代理 token |
| --- | --- | --- | --- |
