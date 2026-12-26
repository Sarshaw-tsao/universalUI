# universalUI — 本地化 AM32 Configurator（Windows，離線）

不用連網、不用瀏覽器的 AM32 ESC 設定/刷機程式初版。功能對齊
AM32 configurator 核心流程，協定依 2026-12-24 FRDM-MCXA174
bootloader 實測研究（19200 passthrough、BootInit、deviceInfo、
SET_ADDRESS/READ/PROG、CRC16、FC 40ms ACK 窗口）。

## 功能（初版 v0.1）

- **FC passthrough 連線**：USB 連 Betaflight/iNav FC，MSP 握手
  （API/variant/version/board）→ `MSP_SET_4WAY_IF` → 4-way 協定
- **ESC 搜尋/Read**：`cmd_DeviceInitFlash` 選 ESC 0–7，讀
  deviceInfo（signature/pin code/protocol version）、devinfo
  struct（magic 0x23，firmware/filename/eeprom 位址）、file name
- **刷 firmware**：本地 `.hex`（Intel HEX）/`.bin`，區域安全檢查
  （拒寫 bootloader 區與 filename/EEPROM 區）、進度條、寫後
  readback verify
- **Settings 備份/還原**：EEPROM 區 raw 256 bytes 備份成 `.bin`
  與還原（結構化參數編輯為 TODO，見下方未驗證/待辦）
- **Direct 直連模式**：USB-UART 轉接器接 ESC 訊號線，19200，
  直接講 bootloader 協定（BootInit/SET_ADDRESS/READ/SET_BUFFER/
  payload/PROG_FLASH），不經 FC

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
py -m universal_ui backup  --port COM5 --mode fc --esc 0 esc0-settings.bin
py -m universal_ui restore --port COM5 --mode fc --esc 0 esc0-settings.bin
```

打包 exe：

```bat
build_windows.bat
:: 產出 dist\universalUI.exe
```

## 安全提醒

- 刷機前拆槳；ESC 供電方式依板子需求（FC passthrough 通常需
  電池供電給 ESC）。
- 刷機有確認對話框與區域檢查，但初版**未經 FC/ESC 硬體實測**
  （只有模擬 FC+ESC 的單元測試），第一次請用可犧牲的板子驗證，
  並先備份 settings。

## 未驗證 / TODO

- [ ] 真實 Betaflight FC + AM32 ESC 硬體實測（read/flash/settings）
- [ ] Direct 模式 USB-UART 電氣相容（idle high、推挽/開漏）
- [ ] AM32 settings 結構化編輯（方向、煞車、KV、timing 等欄位）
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
