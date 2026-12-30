# Aeroprobing Inc. — 本地化 ESC Configurator（Windows，離線）

不用連網、不用瀏覽器的 Aeroprobing Inc. ESC 設定/刷機程式初版。
相容 AM32 ESC，功能對齊 AM32 configurator 核心流程，協定依 2026-12-24 FRDM-MCXA174
bootloader 實測研究（19200 passthrough、BootInit、deviceInfo、
SET_ADDRESS/READ/PROG、CRC16、FC 40ms ACK 窗口）。

介面採日落霓虹風格：日落漸層 header
（棕櫚剪影、太陽）、深紫面板、霓虹粉/青/橙點綴、大寫斜體
選單分頁（SETTINGS / TUNE / MOTORS / LOG）。純樣式，原創繪製，
無遊戲素材；功能與操作不變。

## 功能（初版 v0.1）

- **FC passthrough 連線**：USB 連 Betaflight/iNav FC，MSP 握手
  （API/variant/version/board）→ `MSP_SET_4WAY_IF` → 4-way 協定
- **支援板卡辨識**：NUCLEO-C562RE (MB2213B)、FRDM-MCXA174、
  FRDM-MCXA153（signature 0x1806、128K、EEPROM 0x1C000、
  address_shift 2；board panel 顯示型號/硬體，尚無內嵌照片，
  顯示 placeholder，可點 panel 自選照片）。A153 未上板驗證
- **ESC 搜尋/Read**：`cmd_DeviceInitFlash` 選 ESC 1–8（顯示編號，4-way channel 為 0-based，ESC 1 = channel 0；Read 會自動掃描全部 channel），讀
  deviceInfo（signature/pin code/protocol version）、devinfo
  struct（magic 0x23，firmware/filename/eeprom 位址）、file name
- **刷 firmware**：本地 `.hex`（Intel HEX）/`.bin`，sparse segment
  燒錄（app 與 0xDFE0 的 32-byte file-name record 分段寫、gap
  不寫；2026-12-26 STM32C5 app.hex 合併成連續映像會被誤拒
  「firmware ends 0xE000, past file-name/EEPROM area」），區域
  安全檢查（拒寫 bootloader 區與 EEPROM/settings 區、拒絕跨越
  file-name 區的連續映像）、進度條、寫後 readback verify
- **ESC 參數調整（Settings 分頁）**：對齊官方 AM32 configurator
  全部欄位（Essentials/Motor/Extended/Limits/Current control/
  Sinusoidal Startup/Brake/Servo，含 Reversed、3D mode、Protocol、
  timing、KV/poles、PWM type/frequency、demag、ramp、電流 PID、
  電壓/溫度/電流限制、煞車、servo 門檻等），依 EEPROM layout
  版本與 firmware 版本 gating（v3/v4、2.19/2.22 新欄位）。
  Read 後自動載入；Save settings 先列出變更確認，只寫有改的
  欄位（header/reserved/CAN block 原樣保留），寫後 readback
  verify（byte 2 bootloader revision 除外，STM32C5 bootloader
  會覆寫）。Load defaults 只把預設值載入編輯器，不直接寫入。
  有小數的欄位以真實值精確呈現，不截斷不補零：Timing advance
  顯示實際度數（raw 27 = 15.9375°，不是官方 slider 的整數）、
  Low voltage threshold 顯示 V/cell（3.05）、Ramp rate 16.1、
  Minimum duty cycle / Absolute voltage cutoff / Active brake
  power 0.5 步進；手打的值離開欄位時吸附到 ESC 能存的最近值
- **Startup tune（Tune 分頁）**：RTTTL 文字編輯 128-byte 開機
  音樂（Bluejay 格式，與官方 configurator 同轉換），含 preset
  與 Clear（空 = 預設 beeps）；太長會報錯不靜默截斷
- **Settings 備份/還原**：EEPROM 區 raw 192 bytes
  （settings+tune+CAN）備份成 `.bin` 與還原（舊 256-byte 備份
  只寫前 192 bytes）
- **Direct 直連模式**：USB-UART 轉接器接 ESC 訊號線，19200，
  直接講 bootloader 協定（BootInit/SET_ADDRESS/READ/SET_BUFFER/
  payload/PROG_FLASH），不經 FC
- **Motors 分頁（FC 馬達輸出測試）**：參考 Betaflight Configurator
  Motors tab。FC 連線後在 Motors 分頁按「Switch FC to motor mode
  (MSP)」，程式送 4-way `INTERFACE_EXIT` 把 FC 切回 MSP，讀
  `MSP_MOTOR_CONFIG` 決定馬達數；勾選安全開關（拆槳確認）後才
  啟用 Master 與各馬達滑桿（1000–2000），以 `MSP_SET_MOTOR`
  持續送值，並輪詢 `MSP_MOTOR` 輸出、`MSP_MOTOR_TELEMETRY`
  （RPM/錯誤率/溫度/電壓/電流）、`MSP_STATUS`（armed 狀態）、
  `MSP_ANALOG`（電池電壓/電流）。安全機制：未勾安全開關滑桿
  鎖定；取消勾選、離開 Motors 分頁、按 STOP、Disconnect/關窗
  都先送全 1000 停止；FC 一旦 armed 立即強制關閉安全開關。
  馬達模式下 ESC Read/Save/Flash 不可用，按「Back to ESC
  passthrough」切回 4-way（ESC 若已離開 bootloader 視窗需
  斷電重上電再 Read）

## 技術取捨

- **Python + tkinter + pyserial**：tkinter 是 Python 標準函式庫，
  Windows 免裝 GUI 框架；唯一相依 pyserial。Electron 體積大且
  需 Node 工具鏈，PySide6 相依重，初版不採用。
- 打包成單一 `.exe` 用 PyInstaller（見 `build_windows.bat`），
  之後測試機不用裝 Python。

## 使用方式（Windows）

```bat
py -m pip install -r requirements.txt
set PYTHONPATH=src
py -m universal_ui gui
```

CLI：

```bat
py -m universal_ui ports
py -m universal_ui read  --port COM5 --mode fc --esc 0
py -m universal_ui flash --port COM5 --mode fc --esc 0 firmware.hex
py -m universal_ui read  --port COM6 --mode direct
py -m universal_ui settings --port COM5 --mode fc --esc 0
py -m universal_ui backup  --port COM5 --mode fc --esc 0 esc0-settings.bin
py -m universal_ui restore --port COM5 --mode fc --esc 0 esc0-settings.bin
py -m universal_ui verify-firmware --signature 0x1806 app_signed.bin
```

Ed25519 簽章 app（bootloader 12b08c0a 同步，2026-12-31）：
FRDM-MCXA153（signature 0x1806）bootloader 預設驗證 app 尾端
128B AP32 trailer（hw_id 0xA153、fw_version、sha256、Ed25519
簽章），未簽章/簽章錯誤不跳轉、停在 bootloader。universalUI
只做 trailer 辨識與 verify（GUI Flash 對話框與 CLI 都會顯示
signed/unsigned/invalid，未簽章警告 app 不會啟動；CLI flash
預設拒絕，需 `--allow-unsigned` 才刷）。簽章在離線端用
bootloader repo 的 `tools/sign_app.py`，私鑰不進本工具。
內嵌公鑰目前是 DEV key，量產換 key 後用
`--pubkey-header bl_pubkey.h` 或 `--pubkey-hex` 指定。

打包 exe：

```bat
build_windows.bat
:: 產出 dist\AeroprobingInc.exe
```

## 安全提醒

- 刷機前拆槳；ESC 供電方式依板子需求（FC passthrough 通常需
  電池供電給 ESC）。
- Motors 分頁是真的會轉馬達：拆槳、FC disarmed、電池供電才
  勾安全開關。舊版 Betaflight 在 USB 直接拔掉時可能保留最後
  的 motor test 值，結束測試請先取消安全開關或按 STOP 再
  Disconnect，不要直接拔線。
- 刷機有確認對話框與區域檢查，但初版**未經 FC/ESC 硬體實測**
  （只有模擬 FC+ESC 的單元測試），第一次請用可犧牲的板子驗證，
  並先備份 settings。

## 未驗證 / TODO

- [ ] 真實 Betaflight FC + AM32 ESC 硬體實測（read/flash/settings）
- [ ] Direct 模式 USB-UART 電氣相容（idle high、推挽/開漏）
- [ ] ESC 參數 Save / tune 寫入硬體實測（Read/Save 已通）
- [ ] Motors 分頁硬體實測（MSP_SET_MOTOR 轉速、RPM 顯示）
- [ ] 多 ESC 一次 Read All、firmware 版本顯示
- [ ] PyInstaller exe 在乾淨 Windows 實測

## 測試

```bat
py -m unittest discover -s tests -v
```

協定細節見 `docs/PROTOCOL.md`。

## 連線疑難排解

- `MSP cmd 1: no reply (timeout)` 後接 `could not open port ... PermissionError`：
  舊版在握手失敗時沒有關閉 COM port，程式自己佔住 port，之後每次
  Connect 都被自己擋下。已修正：open/handshake 失敗一律關閉 port
  並重置按鈕，可直接重新 Connect，不必重開程式。
- MSP 首次無回覆時會自動重試，並在重試間送 4-way `INTERFACE_EXIT`，
  把先前 configurator session 留在 passthrough 的 FC 拉回 MSP 模式。
- 若仍 timeout：確認 COM port 是 FC（不是 ST-LINK VCP 等其他裝置）、
  FC 有供電、Betaflight/AM32 configurator 與 serial monitor 已關閉；
  仍不行就 FC 斷電重連再 Connect。
- `cmd_DeviceInitFlash` 回 `ACK_D_GENERAL_ERROR (0x0F)`：FC 沒收到
  ESC 的 deviceInfo。常見原因：ESC 編號選錯（官方 configurator 顯示
  ESC 1 = channel 0，本程式已改 1-based 顯示並在 Read 時掃描全部
  channel）、ESC 沒供電（需電池）、訊號線沒接到馬達輸出、或 ESC
  已離開 bootloader 視窗（例如 STM32C5 bootloader 開機 3 秒後自動
  跳 app）。Read 不送 `cmd_InterfaceSetMode`，與官方 configurator
  序列一致、由 Betaflight autodetect（舊版先 pin imARM_BLB 的做法
  已移除，2026-12-26 實測官方不送此幀且搜得到同一塊板）；選定
  ESC 沒回答時會在該 channel 上密集變間隔持續探測 30 秒（舊版固定
  250ms 間隔＋約 40ms probe ≈290ms，與 STM32C5 bootloader 約 302ms
  idle 主迴圈近同週期、burst 相位鎖死，2026-12-26 實測等待期間斷電
  重上電仍全 ACK_D 40–45ms；新版每次等 FC 完整 ACK_D 回覆才送下一次，
  不會在 FC 佇列積壓，3 秒視窗內約 30 次 burst 且相位持續掃動），log 出現
  `>>> power-cycle the ESC now` 時把 ESC 斷電重上電即可被抓到，
  不必搶在 3 秒內按 Read；等待期間不逐次印 log（舊版每 0.13 秒
  一行把提示洗掉），只每 5 秒重印提示與剩餘秒數。探測耗時以 ms
  顯示：Betaflight Connect 探測約 30ms，約 30ms 的 ACK_D 代表 FC
  有探測、ESC 沒回；<10ms 才是 FC 未探測就拒絕。其他 channel 在
  等待結束後才掃描。
- 全 channel `no response` 但官方 configurator 搜得到（2026-12-26
  STM32C5 開發板實測）：已對齊官方序列——MSP 切換 passthrough 後
  等 2 秒才送第一個 4-way 幀、InitFlash 每 channel 2 秒 timeout
  ×2 次（間隔 250ms）、重試前不清 buffer（遲到的 FC 回覆在下一次
  嘗試窗口被接受，stale address 回覆丟棄）、GUI 操作序列化
  （Connect 自動 Read 進行中按 Read 不再並行掃描互搶回覆）。
