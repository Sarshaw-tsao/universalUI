# 協定筆記

三層協定，兩種 CRC，不要混用。

## 1. MSP（PC -> FC，115200）

Frame: `$M< size cmd payload xor_checksum`，回覆 `$M> ...`。
握手順序：MSP_API_VERSION(1) → MSP_FC_VARIANT(2) →
MSP_FC_VERSION(3) → MSP_BOARD_INFO(4) → MSP_SET_4WAY_IF(245)。
SET_4WAY_IF 回覆 payload[0] = ESC 數量，之後鏈路改講 4-way。

Motors 分頁（Betaflight Configurator Motors tab 模式）：送 4-way
INTERFACE_EXIT(0x34，param_len=1、dummy param 0x00，完整幀
`2F 34 00 00 01 00 46 D2`；param_len 0 在 4-way 是 256 params，
送 0 會讓 FC 等參數、exit 永不執行，2026-12-26 實測 MSP cmd 1
timeout) 把 FC 切回 MSP 後，MSP_MOTOR_CONFIG(131)
讀 minthrottle/maxthrottle/mincommand（U16×3）、motor count、
motor poles、dshot telemetry/esc sensor 旗標（U8×4）；
MSP_SET_MOTOR(214) 送 8×U16 LE 馬達值（1000–2000，未用馬達
填 1000，值進 firmware 的 motor_disarmed[]，只在 disarmed 時
被 mixer 採用）；輪詢 MSP_STATUS(101，mode flags U32 在
offset 6，bit0 = armed)、MSP_MOTOR(104，U16×馬達數目前輸出)、
MSP_MOTOR_TELEMETRY(139，U8 count 後每馬達 U32 rpm、U16
invalid%×100、U8 溫度、U16 電壓×100、U16 電流×100、U16 mAh)、
MSP_ANALOG(110，U8 電壓 0.1V、U16 mAh、U16 RSSI、S16 電流
0.01A、新版再加 U16 電壓 0.01V)。安全開關未勾不送
MSP_SET_MOTOR；關閉/離開分頁/斷線前先送全 1000。

## 2. BLHeli 4-way（PC <-> FC，FC 以 19200 轉發給 ESC）

Request:  `2F cmd addr_hi addr_lo param_len params... crc_hi crc_lo`
Response: `2E cmd addr_hi addr_lo param_len params... ack crc_hi crc_lo`
param_len 0 = 256（但 write ack 的空 params 也是 0，靠 CRC 判別）。
CRC = CRC-16/XMODEM（poly 0x1021, init 0），big-endian。

主要指令：InterfaceTestAlive 0x30、ProtocolGetVersion 0x31、
InterfaceGetName 0x32、InterfaceExit 0x34、DeviceReset 0x35、
DeviceInitFlash 0x37（param = ESC index，回濃縮 4-byte deviceInfo：
`sig_lo sig_hi pin_code interface_mode`，例 STM32C5 `06 15 0f 04`
= signature 0x1506、pin 0x0F、mode 4 imARM_BLB；不是 Direct 的
9-byte `471...` 形式，2026-12-26 實測）、
DevicePageErase 0x39、DeviceRead 0x3A（param = [length]）、
DeviceWrite 0x3B（params = data）。

ACK：0x00 OK；0x0F ACK_D_GENERAL_ERROR 是 **FC 4-way 介面自己**
在 ESC 無有效回應時產生的，不是 ESC bootloader 的 byte
（2026-12-24 實測確認；bootloader 的 BAD_ACK 是 0xC1）。

FC 對 ESC 的 PROG_FLASH ACK 窗口約 40ms（Betaflight BL_WriteFlash
20×2ms）。erase+program 超窗時 FC 會 retry，ESC 端對相同資料
重寫必須立即 ACK（AM32 bootloader 已如此）；PC 端 timeout 放寬、
DeviceWrite 失敗以相同資料重試（冪等）。

## 3. ESC bootloader 單線（Direct 模式，19200，idle high）

- BootInit：12×0x00, 0x0D, "BLHeli", 0xF4, 0x7D
  → deviceInfo 9 bytes：`'4','7','1',pin_code,flash_size_code,
  0x06,0x06,protocol_version,0x30`
  例：FRDM-MCXA174 P1_6 = `34 37 31 16 15 06 06 03 30`
  （signature 0x1506 = NXP 64K layout）
- SET_ADDRESS：`FF 00 addr_hi addr_lo crc` → ACK 0x30
  magic：0x20 EEPROM、0x21 file name、0x22 continue、0x23 devinfo
- READ：`03 len crc` → `data crc_lo crc_hi 0x30`（len 0 = 256）
- SET_BUFFER：`FE 00 hi len crc`（無 ACK；hi=1 表示 256）
  之後送 payload+CRC → ACK，再 PROG_FLASH `01 00 crc` → ACK
- ERASE_FLASH：`02 00 crc` → ACK
- RUN：`00 00 00 00` 啟動 app
- CRC = bootloader CRC16（reflected poly 0xA001, init 0），
  little-endian。與 4-way 的 XMODEM CRC 不同。

devinfo struct（magic 0x23 讀取）：magic1 0x5925E3DA、
magic2 0x4EB863D9（LE u32）、deviceInfo 9B、length、address_shift、
firmware_start/filename_start/eeprom_start/tune_start（LE u16，
已 shift 的 protocol address）。

64K 原生 layout：app 0x4000、file name 0xDFE0、EEPROM 0xE000。

FRDM-MCXA153（signature 0x1806，pin 0x12/PB2，2026-12-30 加入，
未上板驗證）：128K layout，app 0x4000、file name 0x1BFE0、
EEPROM 0x1C000、address_shift 2（protocol address = real >> 2）。
devinfo 讀不到時依 signature 用此 layout，不退回 64K。寫入
128-byte 分段，protocol address 每段 +32；HEX 的 real address
載入時 >>2 轉 protocol address。

## Settings / tune (EEPROM block, 192 bytes)

Mirrors official am32-configurator `src/eeprom.ts` + firmware
`EEprom_t`: bytes 0-4 header (boot byte, layout revision,
bootloader revision, firmware main/sub), 5-14 v3/v4 fields
(max ramp, minimum duty, stick calibration, absolute cutoff,
current PID, active brake, brake-on-zero-throttle, demag),
17-47 classic fields (direction, 3D, sine, complementary/variable
PWM, stuck/stall, timing, PWM freq, startup power, KV, poles,
brake, beep, telemetry, servo thresholds, voltage cutoff,
RC car, hall, sine range/power, brake strengths, temp/current
limits, protocol, auto advance), 48-175 startup tune (128 B),
176-191 CAN block (passed through untouched).

Save writes the whole block at the devinfo EEPROM address and
verifies by readback, excluding byte 2 (some bootloaders overwrite
BOOT_LOADER_REVISION on EEPROM write). Only user-changed fields
are overwritten in the read-back buffer, so header/reserved/CAN
bytes survive.

Tune format (Bluejay, via bluejay-rtttl-parse): header
[bpm hi, bpm lo, default octave, default duration], then
(Temp4, Temp3) pairs; Temp3 = round(1e6/(freq*24.72) - 399.3/24.72),
Temp4 = pulse count; Temp3=0 is a pause of Temp4 ms. Cleared
tune = 128 x 0xFF (default beeps).


## Ed25519 signed app trailer (bootloader 12b08c0a)

128-byte trailer appended to the app bin, little-endian:
magic "AP32", u16 format_version=1, u16 hw_id (0xA153 =
FRDM-MCXA153), u32 fw_version, u32 image_len (app without
trailer), 32B sha256(app), 64B Ed25519 signature over the
first 48 bytes, 16B reserved (byte 0 = key_id). The A153
bootloader (signature 0x1806, BL_ED25519_VERIFY=1 default)
scans the app area for the trailer before jump and refuses to
jump on missing/invalid signature, staying in the bootloader
for reflash. universalUI verifies before flashing
(src/universal_ui/ed25519.py, verify-only; signing is offline
via tools/sign_app.py, private key never in the configurator)
and warns on unsigned/invalid images; CLI flash refuses unless
--allow-unsigned. Embedded public key is the current DEV key;
override with --pubkey-header/--pubkey-hex after key rotation.
