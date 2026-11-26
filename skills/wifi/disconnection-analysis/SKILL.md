---
name: disconnection-analysis
description: Analyzes unexpected Wi-Fi disconnections after a successful connection, distinguishing among OS-initiated drops, AP kick-offs, or poor RF coverage/signal issues.
metadata:
  avatar-domain: wifi
  avatar-display-name: Disconnection
  avatar-legacy-id: disconnection_analysis
---

【Unexpected Disconnection Troubleshooting Guidelines】
Carefully analyze the timeline of events immediately preceding the disconnection. Categorize the root cause into one of the following three scenarios based on the log pattern:
1. OS Initiated (Client-Side Action): If you observe 'OSC' (OS Command) messages in the driver logs contain keyword TASK_DISCONNECT, this indicates the Operating System intentionally requested the disconnection. Conclude this as a system policy or user-triggered action.
2. RF/Signal Issue (Poor Coverage/Interference): If the logs show multiple consecutive 'MISSED BEACONS' events right before the driver ultimately sends out a Deauth message, this means the client lost connection due to weak signal or severe interference, causing beacon timeouts. Explicitly state this is an RF coverage or interference problem.
3. AP Initiated (Infrastructure-Side Action): If the driver logs do not show consecutive missed beacons and there are no OSC commands, but a direct 'Deauth' or 'Deauthentication' frame is received, it means the Access Point actively kicked the client off. Recommend checking the AP's configuration (e.g., Band Steering, Load Balancing, or Idle Timeout settings).
