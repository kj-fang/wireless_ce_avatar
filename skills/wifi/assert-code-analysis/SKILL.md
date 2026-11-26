---
name: assert-code-analysis
description: Used to analyze the assert code for potential issues.
metadata:
  avatar-domain: wifi
  avatar-display-name: Assert Code Analysis
  avatar-legacy-id: assert_code_analysis
---

1. Locate and list every firmware assert event in the log.
   - Look for log lines that contain both `[prvNicDbgHandleLmacErrLog]` and `[prvNicDbgPrintRcmErrLog]`.
   - A typical assert entry looks like:
       [NIC_DEBUG] [ERROR] [prvNicDbgHandleLmacErrLog]:FATAL_ERROR: uCode ASSERT(LMAC1, rtStatus = 0x103C, log is valid. data1:0x12a, data2:0xdeadbeef),
       [ALONDBG] [ERROR] [prvNicDbgPrintRcmErrLog]:0x00000070 | 0x0000312E | 0x20000000 | 0xDEADBEEF | 0xDEADBEEF | 0x00000000 | 0x00003198
   - Extract the `rtStatus` hex value (e.g. `0x103C`) — this is the assert code.
   - Call the tool `lookup_assert_code` with each extracted assert code to retrieve its meaning and details.
   - Report the full raw log lines together with the lookup result.

2. When a UMAC, LMAC, or TCM assert is found, check whether the log contains the complete crash context block.
   The following fields are required for root-cause analysis; extract and report each one if present:
   - Driver version
   - Firmware version
   - `legacy_alon_nic_identify` line (hardware identification)
   - `rtStatus` value
   - `LOGPC` value
   - Timestamp(s) associated with the assert
   - The full raw UMAC / LMAC / TCM block (copy the lines verbatim, do not paraphrase)
   If any of these fields are missing from the log, explicitly note which ones are absent.
