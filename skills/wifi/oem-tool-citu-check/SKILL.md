---
name: oem-tool-citu-check
description: Check fail from OEM Tool CITU
metadata:
  avatar-domain: wifi
  avatar-display-name: OEM Tool CITU Check
  avatar-legacy-id: OEM Tool CITU Check
---

This skill supports OEM Tool CITU analysis and MUST classify input log type first.

1. Determine log type before any conclusion.
- "Core_Log_XXXX.log" is tool log, for example "Core_Log_09-08-2026-22-39-02.log".
- "CITU_Log_XXXX.log" is tool log, for example "CITU_Log_26-08-2026-11-46-06.log".  
- "WifiDriverIHVSession.etl.XXX.log" is driver log, for example "WifiDriverIHVSession.etl.002.log".
- "StepMarginalTest_XXXX.csv" is result file, for example "StepMarginalTest_08_09_2026_10_39_14.csv".
- Reserved detection space for result file is enabled by result_file::* keywords and can be expanded later.
- Check the "StepMarginalTest_XXXX.csv" exist, if not, add missing information in the Output format.
- If input log filename does not match rules above, classify as "unknown log type" and report missing filename/log-type evidence.

2. If log type is tool log, analyze CITU execution result.
- Extract tool stage names, pass/fail status, error code, and failure text.
- Bypass "Error bits:".    
- Keep original wording for fail reason; do not paraphrase away technical tokens.

3. If log type is driver log, check stop point.
- Start from "XVT Mode Enabled" and follow the sequence.
- Check any stop point with assert or pldr.
- Not all fail and error need to check, bypass information with "TIME_POINT_FW_HW_ERROR" and "[ERROR] [prvTfdQueueSendCommand]". 

4. Output format (strict).
- OEM Tool Type: CITU
- Log Type: tool log / driver log / result file
- Tool Verdict: PASS / FAIL / UNKNOWN
- Driver Verdict: HEALTHY / DEFECT / UNKNOWN
- Failure Stage: <stage name or N/A>
- Root Cause Class: tool issue / config defect / fw integration issue / mismatch / unknown
- Key Evidence:
  - <exact log line 1>
  - <exact log line 2>
  - <exact log line N>

5. Evidence rules.
- Always include exact raw lines with timestamps where available.
- Do not infer missing error codes.
- If evidence is insufficient, explicitly state which field is missing.
