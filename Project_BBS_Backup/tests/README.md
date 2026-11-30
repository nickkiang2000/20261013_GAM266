# 開發測試

此目錄是開發用回歸測試，正常啟動及下載不會執行，也不依賴它。fixtures 只放可公開的合成資料；真實文章及診斷放 private。

從專案根目錄執行全部測試：

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -t . -q
```

只測 CCNS：

```powershell
.\.venv\Scripts\python.exe -m unittest tests.test_ccns -q
```

測試按功能分類；helpers.py 為共用畫面建構工具。不要執行測試檔的舊根目錄路徑，也不需把測試工具混入主程式。預設 unittest discover 亦可從根目錄找到此套件。

人工匯入測試位於 tests/test_manual_archive.py；逐頁原貌、進版畫面及 CCNS 全板盤點測試位於 tests/test_screen_backup.py。

v2.29.1 的版本優先序／私人診斷／日期及關閉行為測試位於 test_archive_maintenance.py；全板資料同步與獨立控制位於 test_board_sync.py。

`test_sync_recovery.py`：空標題、截短標題、AID 快取、人工續傳結案與年份註記。
`test_board_entrance.py`：PTT／PTT2 靜態進版顏色與分頁、完整畫面核對及安全返回。只使用合成資料。

`test_board_entrance.py` 亦驗證日期／價格列表共用辨識、分段同步回應不得提早接受，以及資訊框在游標上方或下方的辨識。

`test_digest.py`：精華區數字路徑、跨頁盤點、權限、0 行首屏、雙讀正文、續傳、中斷、來源版本與一般文章隔離。只使用合成終端，不登入實站。

`test_terminal_state.py`：跨操作局部更新、中文／色碼分段、游標與配色保留、實際清畫面、SDK 重設解析器時的持續狀態、登入被動追蹤與精華區局部更新下載／續傳。公開測試只用合成資料，真實回應重播留在 private。
