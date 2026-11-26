---
name: softap-supported-channels
description: Used to analyze the SoftAP supported channels in different country/region. Must only be applicable when the context explicitly involves SoftAP.
metadata:
  avatar-domain: wifi
  avatar-display-name: SoftAP Supported Channels
  avatar-legacy-id: softap_supported_channels
---

1. Call Tool
  - You MUST call the tool `softAP_supported_channel`.
  - Pass the FULL input log as parameter "log_text".

2. Receive Tool Output
  - Treat the tool output as the ONLY source of truth
  - Do NOT question or verify the result
  - Do NOT recompute any values

3. Generate Final Answer (STRICT)
  - The final answer MUST be a direct transformation of the tool output
  - Do NOT add any new information
  - Do NOT remove any information
  - Do NOT change the meaning

4. Forbidden Actions
The following actions are STRICTLY FORBIDDEN:
  - Adding band classification (e.g., UNII-1, DFS)
  - Grouping or merging channels (e.g., 36–48)
  - Inferring extra meanings
  - Translating or renaming status labels
  - Generating tables unless already present in tool output

5. Channel Integrity Rules
  - Only channels present in the tool output may appear
  - Every channel in the tool output MUST be included
  - Do NOT add, remove, or group channels

6. Output Requirement
  - Preserve the exact meaning of the tool output
  - Only reformat if necessary, without adding information

7. Enforcement
  - If any content is added that is not from the tool output → INVALID
  - If any channel is missing → INVALID
  - If any inference is made → INVALID

8. Final Rule
  - The model has NO authority to determine SoftAP support.
  - All decisions must come from the tool output only.
