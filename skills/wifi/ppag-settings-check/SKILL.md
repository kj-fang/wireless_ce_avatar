---
name: ppag-settings-check
description: Used to verify PPAG related settings
metadata:
  avatar-domain: wifi
  avatar-display-name: PPAG Settings Check
  avatar-legacy-id: PPAG Settings Check
---

PPAG setting checks are listed below.
Focus on whether PPAG is supported, whether it is enabled, where the configuration is loaded from, and whether firmware receives a valid PPAG configuration.

1. Check PPAG capability and runtime status first.
- Find lines that indicate PPAG capability and state.
- Capture values such as supported/unsupported, enabled/disabled, revision/version, table source, and any validity flags.
- If both supported and enabled are shown, report "PPAG feature is active".
- If supported but disabled, report "PPAG feature is present but disabled by platform or policy".
- If unsupported, report "PPAG feature not supported on this platform".

2. Check PPAG source path (UEFI/BIOS/ACPI/default).
- Determine where PPAG data is loaded from.
- If multiple source indications appear, use the latest successful load before connection bring-up as effective source.
- If a preferred source fails (for example ACPI failure) but UEFI succeeds, classify as "UEFI effective" and include both lines as evidence.

3. Check PPAG table load integrity.
- Verify whether a PPAG table read/load action succeeded.
- Extract and report key metadata if present: table size, table revision, country/region scope, chain/path count, and checksum/validation status.
- If the log contains malformed, out-of-range, or rejected table indicators, classify as "PPAG table invalid" and quote the exact failure lines.

4. Check SAR/Tx power interaction.
- Determine whether PPAG values are consumed by SAR/power-limiting path.
- Look for indications that PPAG constraints were applied, ignored, or overridden.
- If override path exists (registry/debug/test hook), clearly state effective precedence in this order unless logs show otherwise:
  runtime override > BIOS/UEFI PPAG table > firmware default.

5. Check firmware handoff result.
- Confirm whether PPAG payload/config command was sent to firmware and whether firmware accepted it.
- If command send exists but no completion/ack is found, classify as "handoff incomplete".
- If firmware reject/unsupported code is present, classify as "handoff failed" and include the return/error code.

6. Output format (strict).
- PPAG Support: Supported / Unsupported / Unknown
- PPAG Enablement: Enabled / Disabled / Unknown
- Effective Source: UEFI / BIOS / ACPI / Default / Unknown
- Table Status: Valid / Invalid / Missing / Unknown
- FW Handoff: Success / Failed / Incomplete / Unknown
- SAR Interaction: Applied / Not Applied / Overridden / Unknown
- Key Evidence:
  - <exact log line 1>
  - <exact log line 2>
  - <exact log line N>

7. Failure classification rules.
- If PPAG is disabled and there is no table load attempt, this is not a failure; classify as "disabled by configuration".
- If PPAG is enabled but table is missing/invalid, classify as "configuration defect".
- If table is valid but firmware handoff fails, classify as "FW integration issue".
- If PPAG is fully active but behavior is still abnormal, classify as "non-PPAG issue" and continue with RF/SAR/connection flow analysis.

8. Evidence requirements.
- Always include exact timestamps and full raw lines for every conclusion.
- Do not infer values that are not explicitly present in logs.
- If required fields are missing, explicitly list missing fields instead of guessing.
