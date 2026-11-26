---
name: oem-tool-drtu-check
description: Check fail from OEM Tool DRTU
metadata:
  avatar-domain: wifi
  avatar-display-name: OEM Tool DRTU Check
  avatar-legacy-id: OEM Tool DRTU Check
---

This skill supports OEM Tool DRTU analysis and MUST classify input log type first.

1. Determine log type before any conclusion.
- "drtuLog.txt" and "DrtuTestResults.txt" are tool log.
- "WifiDriverIHVSession.etl.XXX.log" is driver log, for example "WifiDriverIHVSession.etl.002.log".
- If input log filename does not match rules above, classify as "unknown log type" and report missing filename/log-type evidence.

2. If log type is tool log, analyze DRTU execution result.
- Extract tool stage names, pass/fail status, error code, and failure text.
- Bypass "Finished command, errorlevel = 0".    
- Keep original wording for fail reason; do not paraphrase away technical tokens.

3. If log type is driver log, check stop point.
- Start from "XVT Mode Enabled" and follow the sequence.
- Check any stop point with assert or pldr.
- Not all fail and error need to check, bypass information with "TIME_POINT_FW_HW_ERROR" and "[ERROR] [prvTfdQueueSendCommand]". 

4. Output format (strict).
- OEM Tool Type: DRTU
- Log Type: tool log / driver log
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
