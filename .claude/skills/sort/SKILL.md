---
name: sort
description: 把已索引的素材依地點與類型（口白／B-roll／空景…）分組，並標出疑似廢片，寫成紀錄檔 bins.json 與 bins.md；不搬移、不改名任何素材。/index 之後、/outline 之前使用；之後新增素材再跑一次只處理新的；使用者想改分類、救回或丟掉某支素材、換分組方式時也用這個。
argument-hint: "[episode] [raw_footage 的子資料夾]"
---

# /sort

把素材分進素材箱（bin），讓 `/outline` 和 `/cut` 面對的是「嵐山竹林有 3 支口白、8 支 B-roll」，而不是一張平面的檔案清單。

**只記錄，不搬移。** `raw_footage/` 裡的檔案不動、不改名。結果是兩份檔案：

- `EP/work/bins.json`：紀錄本體。只用 `scripts/bins.py` 改，不要手改。
- `EP/work/bins.md`：給人和主對話讀的版本，之後取代 `footage_map.md`。

一個 bin 是一個**虛擬子資料夾**，預設是 `<地點>/<類型>`。bin 這一層可以改（改名、合併、把素材移到別的 bin、兩層對調）；bin 底下的素材一律用原本的路徑和檔名。

episode 取 `$0`；沒給就用 `video_editor/` 裡最近修改的那一個，並向使用者確認。`$0` 不是 episode 名稱時，把它當成子資料夾。以下 `EP` 代表 `video_editor/<episode>`。主對話在這裡**不要**打開摘要、縮圖或 digest，只看腳本印出來的行和 subagent 的回報。

## 0. 前置

`EP/work/index/` 不存在，或有素材還沒有 `summary.md` → 先 `/index`。

## 1. 準備這一批

```bash
python3 scripts/bins.py digest EP                  # 全部還沒分類的
python3 scripts/bins.py digest EP --only day2      # 只處理 raw_footage/day2/ 底下的
```

它登記新索引的素材、讀拍攝時間與 GPS，寫出 `EP/work/sort/digest.md`（依拍攝時間，一批最多 60 支）。印出「沒有待分類的素材」就跳到第 3 步。

使用者要整個重分時加 `--redo`：清掉 Claude 分的，使用者自己指定過的保留。

## 2. 分類（subagent）

啟動一個 `footage-sorter` subagent。給它：`EP` 路徑、digest 路徑、proposal 的路徑（`EP/work/sort/proposal.json`）、`taste/_me/preferences.md` 全文。它回報後套用：

```bash
python3 scripts/bins.py apply EP EP/work/sort/proposal.json
```

有錯誤訊息（漏了素材、類型不在詞彙內、同一個地點兩種寫法）就把訊息交還給 subagent 修，不要自己改 proposal。

印出的「還有 N 支未分類」不是 0 就回到第 1 步。**一批接一批做，不要平行**：下一批的 digest 會帶上前面已經定下的地點名稱，名稱才會一致。

## 3. 給使用者看

```bash
python3 scripts/bins.py show EP
```

把輸出整理給使用者：

- 各地點的支數、長度、類型分布
- **疑似廢片的完整清單與原因**。這些預設不會進大綱和粗剪，一定要讓使用者看過。
- 「沒把握」的素材
- `bins.md` 的路徑

請使用者確認廢片清單和地點名稱。不用逐支確認其他素材。

## 4. 修正

把使用者的話翻成指令。**每一次都用 `--why` 帶上使用者的原話**，這是 `/learn` 的原料：

| 使用者說 | 指令 |
|---|---|
| A003 不是廢片，留著 | `set EP A003 --keep --why "…"` |
| A020 太晃，丟掉 | `set EP A020 --reject "太晃" --why "…"` |
| A004 是在渡月橋拍的 | `set EP A004 --location 渡月橋` |
| GoPro 那幾支都算空景 | `set EP "GX01*" --type 空景` |
| 「竹林」改叫「嵐山竹林」 | `rename EP 竹林 嵐山竹林` |
| 參道和本堂合成清水寺 | `rename EP 清水寺・參道 清水寺`，再 `rename EP 清水寺・本堂 清水寺` |
| 我想先看類型、再看地點 | `layout EP type/location` |

表中省略了開頭的 `python3 scripts/bins.py`。你自己發現的錯（不是使用者說的）用 `--by claude`。每個指令都會重寫 `bins.md`，並把變動記進 `EP/work/sort/sort_edits.jsonl`。

類型只有：口白、B-roll、空景、縮時、空拍、環境音。

使用者自己整理了 `raw_footage/` 的子資料夾也沒關係：紀錄認的是檔名，下一次執行任何 `bins.py` 指令會印出「路徑更新」並保留原本的分類。檔名改了才會被當成新素材（要重新 `/index`）。

單次的修正不是規則。使用者說「以後這種都不要丟」時，照 `/learn` 的流程處理。

## 5. 收尾

- `EP/STATE.md` 的階段改為「已分類」，記下地點數、可用支數、廢片支數
- 下一步：`/outline`

之後 `/index` 加了新素材，再跑一次 `/sort` 只會處理新的。
