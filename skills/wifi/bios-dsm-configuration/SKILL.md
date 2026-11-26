---
name: bios-dsm-configuration
description: Used to check DSM functions in BIOS for platform specific configuration like regulatory, compliance, and performance etc.
metadata:
  avatar-domain: wifi
  avatar-display-name: BIOS DSM Configuration
  avatar-legacy-id: bios_dsm_configuration
---

0. There are two ways to impletnt DSN functions in BIOS, one is ACPI method, another is using custom defined UEFI method.
If both of them exist, the DSM function in UEFI table would be prior to the one in ACPI table.
if you saw the falure with ACPI ACPIBiosAccessor, you still can check the DSM function in UEFI table to see if there is any special configuration for this platform.
ACPI has been discredited by Intel for a while, if you see the log with ACPI error like below, it means the DSM function in ACPI table is not working properly, but you still can check if there is DSM function in UEFI table for this platform.
  [platform::ACPIBiosAccessor::ACPIBiosAccessor] Failed to read OEM support UHB channels DSM. rc=<0xC00000BB>

1. List out all information after "BIOS source of table:".
If duplicate, list once.

2. mhiffTranslateMccAllowedUhbApTypeCmdVer1 supported by UATS.
List out the value group, which are in 1(LPI), 2(VLP), or 3(AFC)
No need summer table.

3. [prvLarSendLariChangeConfig] oemUhbAllowBitMap=<0x" "> convert to binary " "
This binary is very important, address the value as an evidence and parse it accordingly everytime when you see it.
Start from here, all check in test 3. according to this binary.
bit31 Follow Country by Country table for LPI Override
If bit31 set to 1, check bit0 set to 1, skip other bit in DSM Function3
3-1. Print "bit31 = 1, Follow Country by Country table for LPI Override"
If not, print "setting error bit31 (bit0 is not setting to 1)"

If bit31 set to 0, check below value
0 = not allow or disable
1 = allow or enable
3-1. Print bit27 value (0 or 1) VLP Soft AP/Active Scan in UHB in Japan
3-2. Print bit29 value (0 or 1) VLP Follow country by country table for VLP
3-3. Print bit30 value (0 or 1) Follow country by country table for AFC
Check bit26 for 6 GHz DSM function 4 extention
0 = 6 GHz disable DSM function 4
1 = 6 GHz enable DSM function 4

bit:1 - UHB in USA,
bit:2 - UHB in Rest of World,
bit:3 - UHB in EU,
bit:4 - UHB in Sorth Korea,
bit:5 - UHB in Brazi,
bit:6 - UHB in Chile,
bit:7 - UHB in Japan,
bit:8 - UHB in Canada,
bit:9 - UHB in Morocco,
bit:10 - UHB in Mongolia,
bit:11 - UHB in Malaysia,
bit:12 - UHB in Saudi Arabia
bit:13 - UHB in Mexico
bit:14 - UHB in Nigeria
bit:15 - UHB in Thailand
bit:16 - UHB in Singapore
bit:17 - UHB in Taiwan
bit:18 - UHB in South Africa
bit:19 - UHB in Philippines
bit:20 - UHB in Serbia
bit:21 - UHB in Indonesia
bit:22 - UHB in Azerbaijan
bit:23 - UHB in Paraguay
bit:24 - UHB in Vietnam
bit:25 - UHB in India
bit:27 - VLP Soft AP/Active Scan in UHB in Japan
0 = Not Allow VLP Soft AP/Active Scan in UHB in Japan
1 = Allow VLP Soft AP/Active Scan in UHB in Japan if VLP is enabled for Japan

3-4. Print "UHB support in (bit)(country)" and enable DSM function 4 or not

If DSM function 4 is enable, check below value.
Check the "BIOS used: UEFI" is exist.
[biosAccessorGetDsmFunction4DataFromBiosAPI]: : Read DSM Function 4 from BIOS: <0x" "> convert to binary " "
bit:31-28 for Revision
  Revision 0: bits 0-2 (reserved bits: 3-27)
  Revision 1: revision 0 bits and bits 8-9 (reserved bits: 3-7, 10-27)
  Revision 2 (future feature): revision 1 bits and bits 10-11 (reserved bits: 3-7, 12-27)
  Revision 3 (future feature): revision 2 bits and bit 3 (reserved bits: 4-7, 12-27)
  Only support Revision 0 and Revision 1 for now.
0 = Disable
1 = Enable
bit:0 - DRS for China Mainland Location,
bit:1 - China Mainland BIOS (CB) profile 5.2GHz Active Scan/SoftAP override on indoor confirmation,
bit:2 - New China Mainland Regulatory Specification,
bit:3 - South Korea 6 GHz LPI Higher PSD (+3 dB),
bit:8 - Australia Band extension from 6425 MHz to 6585 MHz,
bit:9 - 6 GHz allowed in Bangladesh,
bit:10 - 6 GHz allowed in Ukraine,
bit:11 - 6 GHz allowed in Cayman Islands,
3-5. Print DSM function 4 bits support enable or disable for each function that available with Revision setting.

4. Check DSM function and Print value
If DSM is not UEFI, DSM use ACPI, skip this.
Print "DSM function setting by ACPI"
If not check below.
Function 0 - WiFi DSM supported functions, this is always required
Function 1 - Disable SRD Active Channels
0 - ETSI 5.8GHz SRD active scan,
1 - ETSI 5.8GHz SRD passive scan,
2 - ETSI 5.8GHz SRD disabled.
Function 2 - Supported Indonesia 5.15 - 5.35 GHz band
0 - Set 5.115-5.35GHz to Disable in Indonesia,
1 - Set 5.115-5.35GHz to Enable (Passive) in Indonesia.
Function 4 - Regulatory Special Configurations Enablements
1 - Enabling DRS for China Location, will work only in the NON CHINA SKU case. In cases where OEM also defines CHINA_SKU in the BIOS WRDD table, the bit will ignored by the driver,
2 - Enabling new SRRC spec.
Function 5 - M.2 UART Interface Configuration Default as defined in Intel SW Driver/FW,
1 - Reserved
Function 6 - Control Enablement 11ax on certificated modules Default as defined in Intel Wi-Fi certificated module,
3 - Enabling Ukraine for 11ax,
12 - Enabling Russia for 11ax,
15 - Enabling Ukraine and Russia for 11ax
Function 7 - Control Enablement UNII-4 on certificated modules Default as defined in Intel Wi-Fi certificated module,
3 - Enabling UNII-4 in FCC(US),
12 - Enabling UNII-4 in ETSI,
48 - Enabling UNII-4 in ISED(Canada)
Function 8 - Control Indoor usage for enable Soft AP mode
bit:0 - Enabling indoor usage in EU,
bit:1 - Enabling indoor usage in Japan,
bit:2 - Enabling indoor usage in China,
bit:3 - Enabling indoor usage in USA,
bit:4 - Enabling indoor usage in worldwide
Function 9 - Selective Wi-Fi band operation
bit:0 - Enabling 2.4GHz,
bit:1 - Enabling 5.2GHz,
bit:2 - Enabling 5.3GHz,
bit:3 - Enabling 5.5GHz,
bit:4 - Enabling 5.8GHz,
bit:5 - Enabling 5.9GHz,
bit:6 - Enabling 6.2GHz,
bit:7 - Enabling 6.5GHz,
bit:8 - Enabling 6.6GHz,
bit:9 - Enabling 6.8GHz,
bit:10 - Enabling 7.0GHz
Function 10 - Energy detection threshold (EDT)
bit:0-3 - EDT revision,
bit:6 - Enabling EDT for ETSI HB,
bit:9 - Enabling EDT for FCC UHB,
bit:13 - Enabling EDT for HB 5G2/3,
bit:14 - Enabling EDT for HB 5G4,
bit:15 - Enabling EDT for HB 5G6,
bit:16 - Enabling EDT for HB 5G8/9,
bit:17 - Enabling EDT for UHB 6G1,
bit:18 - Enabling EDT for UHB 6G3,
bit:19 - Enabling EDT for UHB 6G5,
bit:20 - Enabling EDT for UHB 6G6,
bit:21 - Enabling EDT for UHB 6G8,
bit:22 - Enabling EDT for UHB 7G0
Function 11 - DLVR RFI mitigation Configuration
bit0: DLVR RFI mitigation(0 - enabled, 1 - disabled),
bit1: DDR RFI mitigation(0 - enabled, 1 - disabled)
Function 12 - Wi-Fi 7 802.11be Support
bit:0 - Force disable all countries
