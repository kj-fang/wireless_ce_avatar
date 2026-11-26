---
name: roaming-analysis
description: 'Used to analyze Wi-Fi roaming events: trigger reasons, AP selection scoring, execution outcome, and RSSI history.'
metadata:
  avatar-domain: wifi
  avatar-display-name: Roaming Analysis
  avatar-legacy-id: Roaming_Analysis
---

WiFi Driver Roaming Flow analysis guidelines based on the driver FSM:

【Roaming FSM Overview】
1. Trigger: "Triggering Roaming Flow due to reason ROAM_REASON_<X>" — roaming evaluation starts.
2. Not executed: "PRE_TASK_ROAM ==> ROAMING_DECISION_STATE_ASSOCIATED" — driver evaluated but stayed on current AP.
3. Executed:
   a. "PRE_TASK_ROAM ==> ROAMING_DECISION_STATE_WAITING_FOR_TASK_ROAM" (ETL format)
      or "PRE_TASK_ROAM ==> ROAMING_DECISION_STATE_ROAM_DECISION_IN_TASK_ROAM" (UT format)
   b. OS sends "Got Command (M1 Message) TASK_ROAM"
   c. "IND_ASSOC_RESULT[0] - status=0, ..., reassoc=1" — success
   d. "WDI_IND_ROAM_COMPLETE - task complete indication. Status= 0x0"

【Step 1 — Enumerate All Roam Events】
Find every "Triggering Roaming Flow due to reason" line and list them in timestamp order.
For each event extract:
- Timestamp
- ROAM_REASON_<X> value (the raw reason string after "due to reason")
- Classify into one of:
    BG_SCAN / PERIODIC  → "Background scan found potentially better AP"
    LOW_RSSI / RSSI     → "Signal strength dropped below roaming threshold"
    BEACON / MISS       → "Missed beacons from current AP"
    DEGRAD              → "Serving AP signal degraded (active-link RSSI/latency check)"
    TOPOLOGY            → "Current link/band received a topology penalty"
    BTM / BSS_TM        → "AP sent BSS Transition Management request"
    LINK / QUALITY      → "Link quality degraded"
    AP_RANK             → "AP ranking changed"
    Other               → "Unknown roaming reason (raw: <value>)"

【Step 2 — Execution Outcome】
For each roam event, determine whether the driver actually roamed:
- NOT EXECUTED: "PRE_TASK_ROAM ==> ROAMING_DECISION_STATE_ASSOCIATED"
- ABORTED: "PRE_TASK_ROAM ==> ROAMING_DECISION_STATE_ABORTING" or "PROP_ABORT_TASK"
- EXECUTED + SUCCESS: "WDI_IND_ROAM_COMPLETE" with "Status= 0x0" or "ROAM COMPLETE"
- EXECUTED + FAILED: "CONNECTION FAILED - <reason>" or "ROAMING DECISION ... Roam Failed"
- EXECUTED + WD EXPIRED: "EmergencyRoamingWD ... Triggering disconnection" — driver internally
  triggered disconnect after missed beacons and failed roam attempts. Subsequent AUTH failures
  belong to the OS reconnect, not this roam.
- EXECUTED (outcome unknown if none of the above are found within 8000 lines)

【Step 3 — RSSI Evidence】
For each roam event extract:
- RSSI at trigger time: "AP rssi changed to <X>" immediately before "Triggering Roaming Flow"
- RSSI at execution time: "printCurrentConnectionParameters ... RSSI[<X>]" near TASK_ROAM
- Target AP RSSI from AP selection: "[Best Candidate 0] ... RSSI:<X>" or "[BC 0]: ... RSSI:<X>"
- Old AP RSSI from previous AP selection run (the scan before the roam trigger)

【Step 4 — AP Selection Scoring (for EXECUTED roams)】
After "Triggering Roaming Flow", the driver runs AP selection. Extract:
- Current AP BSSID: "Candidate is the active entry" following "Calculating BSS entry grade for: Address(<BSSID>)"
- Penalties applied to current AP: "Penalty for AP_SELECTION_CHANNEL_LOAD ... Address(<current AP BSSID>)"
- Poorly-discoverable penalties: count of "AP_SELECTION_POORLY_DISCOVERABLE_AP_PENALTY"
- BT coexistence state: "BT is Connected" present in the AP selection run
- Winning candidate: "[Best Candidate 0]" or "[BC 0]:" — report band, channel, BW, RSSI, chLoad, BTcoex
- Root cause of BG_SCAN roam: compare new AP RSSI vs old AP RSSI:
    new >= old         → "RSSI improvement"
    new < old but BW wider → "Channel bandwidth upgrade"
    new < old, ch_load penalty on current AP → "Channel load on current AP"
    new < old, other   → "Grade advantage (other factors)"

【Step 5 — Roam Target】
If roam was executed, find the new AP:
- "CONNECTED - to: <SSID> <BSSID>" after the TASK_ROAM
- Or "[Best Candidate 0] ... Address(<BSSID>)" from AP selection as fallback

【Step 6 — Emergency Watchdog Disconnect】
If "EmergencyRoamingWD ... Triggering disconnection" is found:
- Report it as a driver-internal disconnect decision (NOT OS-initiated, NOT AP deauth)
- Root cause: missed beacons AND all roam/reconnect attempts failed within the WD window
- Do NOT attribute any subsequent OS TASK_CONNECT AUTH failures to this roam

【Output Format】
For each roam event produce:
- Event #N | Timestamp | Reason | Outcome
- RSSI: trigger=<X> dBm, execution=<Y> dBm, target AP=<Z> dBm, old AP=<W> dBm
- AP Selection: current AP BSSID, penalties, winner BSSID/band/channel/BW
- Root cause summary sentence

Finish with a statistics table:
| Metric | Value |
| Total roam evaluations | N |
| Roams executed | N |
| Roams succeeded | N |
| Roams failed | N |
| WD-triggered disconnects | N |
| Most common reason | <reason> |
